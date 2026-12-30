"""SQLite schema and connections.

The database enforces the accounting rules itself. Entries are written as drafts
and become visible to reports only when a trigger has verified that they balance.
Posted entries, their lines, and the audit log can never be changed or deleted.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
BEGIN;
CREATE TABLE ledger_settings (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    currency    TEXT NOT NULL,
    minor_units INTEGER NOT NULL CHECK (minor_units BETWEEN 0 AND 4)
);

CREATE TABLE accounts (
    id   INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    type TEXT NOT NULL
         CHECK (type IN ('asset', 'liability', 'equity', 'income', 'expense'))
);

CREATE TABLE journal_entries (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_date        TEXT NOT NULL CHECK (entry_date IS date(entry_date)),
    description       TEXT NOT NULL CHECK (length(trim(description)) > 0),
    reference         TEXT UNIQUE,
    kind              TEXT NOT NULL
                      CHECK (kind IN ('standard', 'reversal', 'recategorization')),
    reverses_entry_id INTEGER UNIQUE REFERENCES journal_entries(id),
    corrects_line_id  INTEGER REFERENCES journal_lines(id),
    status            TEXT NOT NULL DEFAULT 'draft'
                      CHECK (status IN ('draft', 'posted')),
    CHECK ((kind = 'reversal') = (reverses_entry_id IS NOT NULL)),
    CHECK ((kind = 'recategorization') = (corrects_line_id IS NOT NULL))
);
CREATE INDEX journal_entries_date ON journal_entries(entry_date);
CREATE INDEX journal_entries_corrects ON journal_entries(corrects_line_id);

CREATE TABLE journal_lines (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id     INTEGER NOT NULL REFERENCES journal_entries(id),
    account_id   INTEGER NOT NULL REFERENCES accounts(id),
    debit_minor  INTEGER NOT NULL,
    credit_minor INTEGER NOT NULL,
    memo         TEXT NOT NULL DEFAULT '',
    CHECK (typeof(debit_minor) = 'integer' AND typeof(credit_minor) = 'integer'),
    CHECK (debit_minor >= 0 AND credit_minor >= 0),
    CHECK ((debit_minor > 0) <> (credit_minor > 0))
);
CREATE INDEX journal_lines_entry ON journal_lines(entry_id);
CREATE INDEX journal_lines_account ON journal_lines(account_id);

CREATE TABLE reconciliations (
    line_id        INTEGER PRIMARY KEY REFERENCES journal_lines(id),
    statement_date TEXT NOT NULL CHECK (statement_date IS date(statement_date))
);

CREATE TABLE audit_log (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at    TEXT NOT NULL,
    actor          TEXT NOT NULL CHECK (length(trim(actor)) > 0),
    action         TEXT NOT NULL,
    reason         TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    arguments_json TEXT NOT NULL,
    outcome        TEXT NOT NULL
                   CHECK (outcome IN ('committed', 'previewed', 'rejected')),
    entry_id       INTEGER REFERENCES journal_entries(id),
    error          TEXT
);

CREATE VIEW posted_lines AS
    SELECT l.id, l.entry_id, l.account_id, l.debit_minor, l.credit_minor, l.memo,
           e.entry_date, e.description, a.code, a.name, a.type,
           r.statement_date
    FROM journal_lines AS l
    JOIN journal_entries AS e ON e.id = l.entry_id AND e.status = 'posted'
    JOIN accounts AS a ON a.id = l.account_id
    LEFT JOIN reconciliations AS r ON r.line_id = l.id;

CREATE TRIGGER entries_start_as_draft
BEFORE INSERT ON journal_entries WHEN NEW.status <> 'draft'
BEGIN SELECT RAISE(ABORT, 'entries must be created as drafts'); END;

CREATE TRIGGER entries_must_balance
BEFORE UPDATE ON journal_entries
WHEN OLD.status = 'draft' AND NEW.status = 'posted'
BEGIN
    SELECT RAISE(ABORT, 'entry needs at least two lines')
    WHERE (SELECT count(*) FROM journal_lines WHERE entry_id = OLD.id) < 2;
    SELECT RAISE(ABORT, 'entry does not balance')
    WHERE (SELECT sum(debit_minor) - sum(credit_minor)
           FROM journal_lines WHERE entry_id = OLD.id) <> 0;
END;

CREATE TRIGGER posted_entries_are_immutable
BEFORE UPDATE ON journal_entries WHEN OLD.status = 'posted'
BEGIN SELECT RAISE(ABORT, 'posted entries cannot be changed'); END;

CREATE TRIGGER posted_entries_are_permanent
BEFORE DELETE ON journal_entries WHEN OLD.status = 'posted'
BEGIN SELECT RAISE(ABORT, 'posted entries cannot be deleted'); END;

CREATE TRIGGER lines_only_on_drafts
BEFORE INSERT ON journal_lines
WHEN (SELECT status FROM journal_entries WHERE id = NEW.entry_id) = 'posted'
BEGIN SELECT RAISE(ABORT, 'posted entries cannot gain lines'); END;

CREATE TRIGGER lines_are_immutable
BEFORE UPDATE ON journal_lines
BEGIN SELECT RAISE(ABORT, 'journal lines cannot be changed'); END;

CREATE TRIGGER posted_lines_are_permanent
BEFORE DELETE ON journal_lines
WHEN (SELECT status FROM journal_entries WHERE id = OLD.entry_id) = 'posted'
BEGIN SELECT RAISE(ABORT, 'posted lines cannot be deleted'); END;

CREATE TRIGGER account_identity_is_fixed
BEFORE UPDATE OF id, code, type ON accounts
BEGIN SELECT RAISE(ABORT, 'account codes and types cannot be changed'); END;

CREATE TRIGGER settings_are_fixed
BEFORE UPDATE ON ledger_settings
BEGIN SELECT RAISE(ABORT, 'ledger settings cannot be changed'); END;

CREATE TRIGGER audit_log_is_append_only
BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'the audit log cannot be changed'); END;

CREATE TRIGGER audit_log_is_permanent
BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'the audit log cannot be deleted'); END;

PRAGMA user_version = 1;
COMMIT;
"""


class DatabaseFileError(Exception):
    """The ledger file is missing, already exists, or is not a ledger."""


def create_database(path: Path, currency: str, minor_units: int = 2) -> None:
    """Create a new, empty ledger file. Existing files are never touched."""
    if re.fullmatch(r"[A-Z]{3}", currency) is None:
        raise DatabaseFileError("currency must be a three-letter code such as USD")
    if not 0 <= minor_units <= 4:
        raise DatabaseFileError("minor_units must be from 0 to 4")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError as exc:
        raise DatabaseFileError(f"{path} already exists") from exc
    with closing(_open(path, "rw")) as conn:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO ledger_settings (id, currency, minor_units) VALUES (1, ?, ?)",
            (currency, minor_units),
        )


@contextmanager
def connect(path: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    """Open an existing ledger. ``read_only`` is enforced by SQLite itself."""
    if not path.is_file():
        raise DatabaseFileError(f"no ledger at {path}; create one first")
    with closing(_open(path, "ro" if read_only else "rw")) as conn:
        _check_version(conn, path)
        yield conn


def _open(path: Path, mode: str) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode={mode}"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Makes the delete triggers fire for INSERT OR REPLACE as well.
    conn.execute("PRAGMA recursive_triggers = ON")
    return conn


def _check_version(conn: sqlite3.Connection, path: Path) -> None:
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        raise DatabaseFileError(f"{path} is not a readable ledger: {exc}") from exc
    if version != SCHEMA_VERSION:
        raise DatabaseFileError(f"{path} is not a version {SCHEMA_VERSION} ledger")
