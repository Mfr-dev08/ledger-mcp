"""Deterministic accounting functions.

Every amount is an integer count of minor units (cents, paisa). Every write runs
in one transaction that also records an audit entry. A dry run performs the real
write, reads the result, and rolls it back, so a preview passes exactly the same
checks as a commit.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from typing import Any, Literal, TypeVar

from ledger_mcp.money import MAX_AMOUNT_MINOR

AccountType = Literal["asset", "liability", "equity", "income", "expense"]
Side = Literal["debit", "credit"]
EntryKind = Literal["standard", "reversal", "recategorization"]

ResultT = TypeVar("ResultT")

ACCOUNT_TYPES: tuple[AccountType, ...] = (
    "asset",
    "liability",
    "equity",
    "income",
    "expense",
)
DEBIT_NORMAL = frozenset({"asset", "expense"})
RECONCILABLE = frozenset({"asset", "liability"})
MAX_TEXT = 500
MAX_LINES = 200


class LedgerError(Exception):
    """A request that breaks an accounting or validation rule."""


@dataclass(frozen=True)
class WriteContext:
    """Who triggered a write, why, and whether it is only a preview."""

    actor: str
    reason: str
    dry_run: bool = False


@dataclass(frozen=True)
class Settings:
    """Ledger-wide currency settings."""

    currency: str
    minor_units: int


@dataclass(frozen=True)
class LineInput:
    """One requested line of a new entry."""

    account_code: str
    side: Side
    amount_minor: int
    memo: str = ""


@dataclass(frozen=True)
class Account:
    """An account and its balance on its normal side."""

    code: str
    name: str
    type: AccountType
    normal_side: Side
    balance_minor: int


@dataclass(frozen=True)
class Line:
    """One stored line. ``line_id`` is ``None`` in previews."""

    line_id: int | None
    account_code: str
    account_name: str
    debit_minor: int
    credit_minor: int
    memo: str
    reconciled_on: str | None
    recategorized_by_entry_id: int | None


@dataclass(frozen=True)
class Entry:
    """One balanced journal entry. ``entry_id`` is ``None`` in previews."""

    entry_id: int | None
    entry_date: str
    description: str
    reference: str | None
    kind: EntryKind
    reverses_entry_id: int | None
    reversed_by_entry_id: int | None
    total_debits_minor: int
    total_credits_minor: int
    lines: tuple[Line, ...]


@dataclass(frozen=True)
class BalanceChange:
    """Effect of a write on one account, on its normal side."""

    account_code: str
    account_name: str
    before_minor: int
    after_minor: int


@dataclass(frozen=True)
class EntryWrite:
    """Result of posting, reversing, or recategorizing."""

    committed: bool
    entry: Entry
    balance_changes: tuple[BalanceChange, ...]
    possible_duplicate_entry_ids: tuple[int, ...]


@dataclass(frozen=True)
class AccountWrite:
    """Result of creating an account."""

    committed: bool
    account: Account


@dataclass(frozen=True)
class EntryPage:
    """Matching entries, newest first."""

    total_matches: int
    entries: tuple[Entry, ...]


@dataclass(frozen=True)
class TrialBalanceRow:
    """One account's net balance, shown on the side where it falls."""

    account_code: str
    account_name: str
    type: AccountType
    debit_minor: int
    credit_minor: int


@dataclass(frozen=True)
class TrialBalance:
    """Net balances for all accounts, with proof that they balance."""

    as_of: str | None
    rows: tuple[TrialBalanceRow, ...]
    total_debits_minor: int
    total_credits_minor: int
    variance_minor: int
    is_balanced: bool
    total_assets_minor: int
    total_liabilities_minor: int
    total_equity_minor: int
    net_income_to_date_minor: int


@dataclass(frozen=True)
class IncomeStatementRow:
    """One income or expense account's activity in a period."""

    account_code: str
    account_name: str
    amount_minor: int


@dataclass(frozen=True)
class IncomeStatement:
    """Income, expenses, and net income for an inclusive date range."""

    start_date: str
    end_date: str
    income: tuple[IncomeStatementRow, ...]
    expenses: tuple[IncomeStatementRow, ...]
    total_income_minor: int
    total_expenses_minor: int
    net_income_minor: int


@dataclass(frozen=True)
class UnreconciledLine:
    """A line not yet matched to a statement, signed on the normal side."""

    line_id: int
    entry_id: int
    entry_date: str
    description: str
    memo: str
    amount_minor: int


@dataclass(frozen=True)
class UnreconciledReport:
    """Unreconciled lines and how they explain the ledger balance."""

    account_code: str
    account_name: str
    through_date: str | None
    reconciled_balance_minor: int
    unreconciled_total_minor: int
    ledger_balance_minor: int
    total_lines: int
    lines: tuple[UnreconciledLine, ...]


@dataclass(frozen=True)
class ReconciliationResult:
    """Comparison of selected lines with a statement balance."""

    committed: bool
    account_code: str
    statement_date: str
    previously_reconciled_minor: int
    selected_total_minor: int
    reconciled_balance_minor: int
    statement_balance_minor: int
    difference_minor: int
    is_balanced: bool
    line_ids: tuple[int, ...]


@dataclass(frozen=True)
class ReconciliationUndo:
    """Lines released by undoing a reconciliation."""

    committed: bool
    account_code: str
    statement_date: str
    line_ids: tuple[int, ...]


@dataclass(frozen=True)
class AuditRecord:
    """One attempted write."""

    audit_id: int
    occurred_at: str
    actor: str
    action: str
    reason: str
    arguments: dict[str, Any]
    outcome: str
    entry_id: int | None
    error: str | None


# --- Reads ------------------------------------------------------------------


def get_settings(conn: sqlite3.Connection) -> Settings:
    """Return the ledger's currency settings."""
    row = conn.execute("SELECT currency, minor_units FROM ledger_settings").fetchone()
    return Settings(row["currency"], row["minor_units"])


def list_accounts(conn: sqlite3.Connection) -> tuple[Account, ...]:
    """Return every account with its current balance, ordered by code."""
    rows = _account_nets(conn, None)
    return tuple(_account_from_row(row) for row in rows)


def get_entry(conn: sqlite3.Connection, entry_id: int) -> Entry:
    """Return one posted entry."""
    row = conn.execute(
        "SELECT e.*, r.id AS reversed_by FROM journal_entries AS e"
        " LEFT JOIN journal_entries AS r ON r.reverses_entry_id = e.id"
        " WHERE e.id = ? AND e.status = 'posted'",
        (entry_id,),
    ).fetchone()
    if row is None:
        raise LedgerError(f"there is no entry with id {entry_id}")
    lines = _entry_lines(conn, entry_id)
    return Entry(
        entry_id=row["id"],
        entry_date=row["entry_date"],
        description=row["description"],
        reference=row["reference"],
        kind=row["kind"],
        reverses_entry_id=row["reverses_entry_id"],
        reversed_by_entry_id=row["reversed_by"],
        total_debits_minor=sum(line.debit_minor for line in lines),
        total_credits_minor=sum(line.credit_minor for line in lines),
        lines=lines,
    )


def list_entries(
    conn: sqlite3.Connection,
    *,
    account_code: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    text: str | None = None,
    limit: int = 50,
) -> EntryPage:
    """Search posted entries by account, inclusive dates, and text."""
    _check_range(start_date, end_date)
    _check_limit(limit)
    account_id = (
        None if account_code is None else _find_account(conn, account_code)["id"]
    )
    rows = conn.execute(
        """
        SELECT e.id FROM journal_entries AS e
        WHERE e.status = 'posted'
          AND (:account IS NULL OR EXISTS (
                SELECT 1 FROM journal_lines AS l
                WHERE l.entry_id = e.id AND l.account_id = :account))
          AND (:start IS NULL OR e.entry_date >= :start)
          AND (:end IS NULL OR e.entry_date <= :end)
          AND (:text IS NULL
               OR instr(lower(e.description), lower(:text)) > 0
               OR instr(lower(coalesce(e.reference, '')), lower(:text)) > 0
               OR EXISTS (
                SELECT 1 FROM journal_lines AS m
                WHERE m.entry_id = e.id AND instr(lower(m.memo), lower(:text)) > 0))
        ORDER BY e.entry_date DESC, e.id DESC
        """,
        {
            "account": account_id,
            "start": _iso(start_date),
            "end": _iso(end_date),
            "text": text or None,
        },
    ).fetchall()
    entries = tuple(get_entry(conn, row["id"]) for row in rows[:limit])
    return EntryPage(total_matches=len(rows), entries=entries)


def get_trial_balance(
    conn: sqlite3.Connection, as_of: date | None = None
) -> TrialBalance:
    """Return net balances of all posted entries dated up to ``as_of``."""
    nets = _account_nets(conn, as_of)
    rows = tuple(
        TrialBalanceRow(
            account_code=row["code"],
            account_name=row["name"],
            type=row["type"],
            debit_minor=max(row["net"], 0),
            credit_minor=max(-row["net"], 0),
        )
        for row in nets
    )
    debits = sum(row.debit_minor for row in rows)
    credits = sum(row.credit_minor for row in rows)
    totals = {kind: _type_total(nets, kind) for kind in ACCOUNT_TYPES}
    return TrialBalance(
        as_of=_iso(as_of),
        rows=rows,
        total_debits_minor=debits,
        total_credits_minor=credits,
        variance_minor=debits - credits,
        is_balanced=debits == credits,
        total_assets_minor=totals["asset"],
        total_liabilities_minor=totals["liability"],
        total_equity_minor=totals["equity"],
        net_income_to_date_minor=totals["income"] - totals["expense"],
    )


def get_income_statement(
    conn: sqlite3.Connection, start_date: date, end_date: date
) -> IncomeStatement:
    """Return income and expenses for an inclusive date range."""
    _check_range(start_date, end_date)
    rows = conn.execute(
        "SELECT code, name, type, sum(debit_minor) - sum(credit_minor) AS net"
        " FROM posted_lines"
        " WHERE type IN ('income', 'expense') AND entry_date BETWEEN ? AND ?"
        " GROUP BY account_id HAVING net <> 0 ORDER BY code",
        (start_date.isoformat(), end_date.isoformat()),
    ).fetchall()
    income = _statement_rows(rows, "income")
    expenses = _statement_rows(rows, "expense")
    total_income = sum(row.amount_minor for row in income)
    total_expenses = sum(row.amount_minor for row in expenses)
    return IncomeStatement(
        start_date=start_date.isoformat(),
        end_date=end_date.isoformat(),
        income=income,
        expenses=expenses,
        total_income_minor=total_income,
        total_expenses_minor=total_expenses,
        net_income_minor=total_income - total_expenses,
    )


def get_unreconciled_lines(
    conn: sqlite3.Connection,
    account_code: str,
    through_date: date | None = None,
    limit: int = 200,
) -> UnreconciledReport:
    """Return lines not yet matched to a statement, oldest first.

    Totals cover every matching line, even beyond ``limit``.
    """
    _check_limit(limit)
    account = _find_reconcilable(conn, account_code)
    rows = conn.execute(
        "SELECT * FROM posted_lines WHERE account_id = :account"
        " AND statement_date IS NULL"
        " AND (:through IS NULL OR entry_date <= :through) ORDER BY entry_date, id",
        {"account": account["id"], "through": _iso(through_date)},
    ).fetchall()
    lines = tuple(
        UnreconciledLine(
            line_id=row["id"],
            entry_id=row["entry_id"],
            entry_date=row["entry_date"],
            description=row["description"],
            memo=row["memo"],
            amount_minor=_natural(
                row["type"], row["debit_minor"] - row["credit_minor"]
            ),
        )
        for row in rows
    )
    reconciled = _reconciled_balance(conn, account)
    unreconciled = sum(line.amount_minor for line in lines)
    return UnreconciledReport(
        account_code=account["code"],
        account_name=account["name"],
        through_date=_iso(through_date),
        reconciled_balance_minor=reconciled,
        unreconciled_total_minor=unreconciled,
        ledger_balance_minor=reconciled + unreconciled,
        total_lines=len(lines),
        lines=lines[:limit],
    )


def get_audit_log(
    conn: sqlite3.Connection, *, entry_id: int | None = None, limit: int = 50
) -> tuple[AuditRecord, ...]:
    """Return attempted writes, newest first."""
    _check_limit(limit)
    rows = conn.execute(
        "SELECT * FROM audit_log WHERE (:entry IS NULL OR entry_id = :entry)"
        " ORDER BY id DESC LIMIT :limit",
        {"entry": entry_id, "limit": limit},
    ).fetchall()
    return tuple(
        AuditRecord(
            audit_id=row["id"],
            occurred_at=row["occurred_at"],
            actor=row["actor"],
            action=row["action"],
            reason=row["reason"],
            arguments=json.loads(row["arguments_json"]),
            outcome=row["outcome"],
            entry_id=row["entry_id"],
            error=row["error"],
        )
        for row in rows
    )


# --- Writes -----------------------------------------------------------------


def create_account(
    conn: sqlite3.Connection,
    context: WriteContext,
    *,
    code: str,
    name: str,
    account_type: AccountType,
) -> AccountWrite:
    """Add an account to the chart of accounts."""

    def operation() -> tuple[AccountWrite, None]:
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,19}", code) is None:
            raise LedgerError(
                "account codes use 1 to 20 letters, digits, dots or hyphens"
            )
        if account_type not in ACCOUNT_TYPES:
            raise LedgerError(f"account type must be one of {', '.join(ACCOUNT_TYPES)}")
        clean_name = _clean(name, "account name")
        clash = conn.execute(
            "SELECT code, name FROM accounts WHERE code = ? OR name = ?",
            (code, clean_name),
        ).fetchone()
        if clash is not None:
            raise LedgerError(f"account {clash['code']} {clash['name']} already exists")
        conn.execute(
            "INSERT INTO accounts (code, name, type) VALUES (?, ?, ?)",
            (code, clean_name, account_type),
        )
        account = _account_from_row(_find_account(conn, code))
        return AccountWrite(not context.dry_run, account), None

    arguments = {"code": code, "name": name, "account_type": account_type}
    return _run_write(conn, context, "create_account", arguments, operation)


def post_entry(
    conn: sqlite3.Connection,
    context: WriteContext,
    *,
    entry_date: date,
    description: str,
    lines: Sequence[LineInput],
    reference: str | None = None,
) -> EntryWrite:
    """Validate and post a balanced entry, or preview it with ``dry_run``."""

    def operation() -> tuple[EntryWrite, int]:
        return _post(
            conn,
            context,
            entry_date=entry_date,
            description=description,
            lines=lines,
            reference=reference,
        )

    arguments = {
        "entry_date": entry_date.isoformat(),
        "description": description,
        "reference": reference,
        "lines": [asdict(line) for line in lines],
    }
    return _run_write(conn, context, "post_entry", arguments, operation)


def reverse_entry(
    conn: sqlite3.Connection,
    context: WriteContext,
    *,
    entry_id: int,
    reversal_date: date | None = None,
) -> EntryWrite:
    """Cancel an entry by posting its mirror image. Nothing is deleted."""

    def operation() -> tuple[EntryWrite, int]:
        original = get_entry(conn, entry_id)
        _check_reversible(original)
        original_date = date.fromisoformat(original.entry_date)
        booked_on = reversal_date or max(date.today(), original_date)
        if booked_on < original_date:
            raise LedgerError(
                f"a reversal cannot be dated before the entry ({original.entry_date})"
            )
        return _post(
            conn,
            context,
            entry_date=booked_on,
            description=f"Reversal of entry {entry_id}: {original.description}"[
                :MAX_TEXT
            ],
            lines=[_mirror(line) for line in original.lines],
            kind="reversal",
            reverses_entry_id=entry_id,
        )

    arguments = {"entry_id": entry_id, "reversal_date": _iso(reversal_date)}
    return _run_write(conn, context, "reverse_entry", arguments, operation)


def recategorize_line(
    conn: sqlite3.Connection,
    context: WriteContext,
    *,
    line_id: int,
    new_account_code: str,
) -> EntryWrite:
    """Move one line's amount to another account with a correcting entry.

    The correction carries the original date, so period reports show the amount in
    the right category for the month in which it happened.
    """

    def operation() -> tuple[EntryWrite, int]:
        row = conn.execute(
            "SELECT * FROM posted_lines WHERE id = ?", (line_id,)
        ).fetchone()
        if row is None:
            raise LedgerError(f"there is no journal line with id {line_id}")
        original = get_entry(conn, row["entry_id"])
        line = next(item for item in original.lines if item.line_id == line_id)
        _check_recategorizable(original, line, new_account_code)
        moved = _mirror(line)
        side: Side = "debit" if line.debit_minor else "credit"
        return _post(
            conn,
            context,
            entry_date=date.fromisoformat(original.entry_date),
            description=f"Recategorize line {line_id}: {original.description}"[
                :MAX_TEXT
            ],
            lines=[replace(moved, account_code=new_account_code, side=side), moved],
            kind="recategorization",
            corrects_line_id=line_id,
        )

    arguments = {"line_id": line_id, "new_account_code": new_account_code}
    return _run_write(conn, context, "recategorize_line", arguments, operation)


def reconcile_lines(
    conn: sqlite3.Connection,
    context: WriteContext,
    *,
    account_code: str,
    line_ids: Sequence[int],
    statement_date: date,
    statement_balance_minor: int,
) -> ReconciliationResult:
    """Match lines to a bank or card statement.

    A preview reports any difference. A commit is refused unless the reconciled
    balance equals the statement balance exactly.
    """

    def operation() -> tuple[ReconciliationResult, None]:
        account = _find_reconcilable(conn, account_code)
        _check_statement_order(conn, account, statement_date)
        selected = _selected_total(conn, account, line_ids, statement_date)
        previous = _reconciled_balance(conn, account)
        difference = statement_balance_minor - previous - selected
        if difference and not context.dry_run:
            raise LedgerError(
                "the selected lines do not match the statement balance; "
                "run a dry run to see the difference"
            )
        conn.executemany(
            "INSERT INTO reconciliations (line_id, statement_date) VALUES (?, ?)",
            [(line_id, statement_date.isoformat()) for line_id in line_ids],
        )
        result = ReconciliationResult(
            committed=not context.dry_run,
            account_code=account["code"],
            statement_date=statement_date.isoformat(),
            previously_reconciled_minor=previous,
            selected_total_minor=selected,
            reconciled_balance_minor=previous + selected,
            statement_balance_minor=statement_balance_minor,
            difference_minor=difference,
            is_balanced=difference == 0,
            line_ids=tuple(line_ids),
        )
        return result, None

    arguments = {
        "account_code": account_code,
        "line_ids": list(line_ids),
        "statement_date": statement_date.isoformat(),
        "statement_balance_minor": statement_balance_minor,
    }
    return _run_write(conn, context, "reconcile_lines", arguments, operation)


def undo_last_reconciliation(
    conn: sqlite3.Connection, context: WriteContext, *, account_code: str
) -> ReconciliationUndo:
    """Release the lines matched to an account's most recent statement."""

    def operation() -> tuple[ReconciliationUndo, None]:
        account = _find_reconcilable(conn, account_code)
        latest = _latest_statement(conn, account)
        if latest is None:
            raise LedgerError(f"account {account['code']} has no reconciliations")
        rows = conn.execute(
            "SELECT id FROM posted_lines WHERE account_id = ? AND statement_date = ?"
            " ORDER BY id",
            (account["id"], latest),
        ).fetchall()
        line_ids = tuple(row["id"] for row in rows)
        conn.executemany(
            "DELETE FROM reconciliations WHERE line_id = ?",
            [(line_id,) for line_id in line_ids],
        )
        committed = not context.dry_run
        return ReconciliationUndo(committed, account["code"], latest, line_ids), None

    arguments = {"account_code": account_code}
    return _run_write(conn, context, "undo_last_reconciliation", arguments, operation)


# --- Write internals --------------------------------------------------------


def _run_write(
    conn: sqlite3.Connection,
    context: WriteContext,
    action: str,
    arguments: dict[str, Any],
    operation: Callable[[], tuple[ResultT, int | None]],
) -> ResultT:
    """Run ``operation`` atomically and always record what was attempted."""
    actor = _clean(context.actor, "actor")
    reason = _clean(context.reason, "reason")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("SAVEPOINT operation")
        entry_id: int | None = None
        failure: Exception | None = None
        try:
            result, entry_id = operation()
        except (LedgerError, sqlite3.IntegrityError) as exc:
            failure = exc
        if failure is not None or context.dry_run:
            conn.execute("ROLLBACK TO operation")
            entry_id = None
        conn.execute("RELEASE operation")
        outcome = (
            "rejected" if failure else "previewed" if context.dry_run else "committed"
        )
        conn.execute(
            "INSERT INTO audit_log (occurred_at, actor, action, reason,"
            " arguments_json, outcome, entry_id, error)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                datetime.now(UTC).isoformat(timespec="seconds"),
                actor,
                action,
                reason,
                json.dumps(arguments, ensure_ascii=False),
                outcome,
                entry_id,
                None if failure is None else str(failure),
            ),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if isinstance(failure, LedgerError):
        raise failure
    if failure is not None:
        raise LedgerError(f"the database rejected this change: {failure}") from failure
    return result


def _post(
    conn: sqlite3.Connection,
    context: WriteContext,
    *,
    entry_date: date,
    description: str,
    lines: Sequence[LineInput],
    reference: str | None = None,
    kind: EntryKind = "standard",
    reverses_entry_id: int | None = None,
    corrects_line_id: int | None = None,
) -> tuple[EntryWrite, int]:
    """Insert a draft, post it through the balance trigger, and describe it."""
    clean_description = _clean(description, "description")
    clean_reference = None if reference is None else _clean(reference, "reference")
    _check_reference(conn, clean_reference)
    _check_lines(lines)
    accounts = {
        line.account_code: _find_account(conn, line.account_code) for line in lines
    }
    duplicates = _possible_duplicates(conn, entry_date, lines, kind)
    cursor = conn.execute(
        "INSERT INTO journal_entries (entry_date, description, reference, kind,"
        " reverses_entry_id, corrects_line_id) VALUES (?, ?, ?, ?, ?, ?)",
        (
            entry_date.isoformat(),
            clean_description,
            clean_reference,
            kind,
            reverses_entry_id,
            corrects_line_id,
        ),
    )
    entry_id = cursor.lastrowid
    if entry_id is None:
        raise LedgerError("the database did not return an entry id")
    conn.executemany(
        "INSERT INTO journal_lines (entry_id, account_id, debit_minor, credit_minor,"
        " memo) VALUES (?, ?, ?, ?, ?)",
        [
            (
                entry_id,
                accounts[line.account_code]["id"],
                line.amount_minor if line.side == "debit" else 0,
                line.amount_minor if line.side == "credit" else 0,
                line.memo.strip(),
            )
            for line in lines
        ],
    )
    conn.execute(
        "UPDATE journal_entries SET status = 'posted' WHERE id = ?", (entry_id,)
    )
    entry = get_entry(conn, entry_id)
    result = EntryWrite(
        committed=not context.dry_run,
        entry=_without_ids(entry) if context.dry_run else entry,
        balance_changes=_balance_changes(conn, accounts.values()),
        possible_duplicate_entry_ids=duplicates,
    )
    return result, entry_id


def _balance_changes(
    conn: sqlite3.Connection, before: Iterable[sqlite3.Row]
) -> tuple[BalanceChange, ...]:
    changes = []
    for row in before:
        after = _find_account(conn, row["code"])
        changes.append(
            BalanceChange(
                account_code=row["code"],
                account_name=row["name"],
                before_minor=_natural(row["type"], row["net"]),
                after_minor=_natural(row["type"], after["net"]),
            )
        )
    return tuple(changes)


def _possible_duplicates(
    conn: sqlite3.Connection,
    entry_date: date,
    lines: Sequence[LineInput],
    kind: EntryKind,
) -> tuple[int, ...]:
    """Find active entries with the same date, accounts, and amounts."""
    if kind != "standard":
        return ()
    rows = conn.execute(
        "SELECT id FROM journal_entries AS e WHERE entry_date = ?"
        " AND kind = 'standard' AND status = 'posted' AND NOT EXISTS ("
        "SELECT 1 FROM journal_entries AS r WHERE r.reverses_entry_id = e.id)"
        " ORDER BY id",
        (entry_date.isoformat(),),
    ).fetchall()
    wanted = sorted((line.account_code, line.side, line.amount_minor) for line in lines)
    matches = []
    for row in rows:
        stored = [_as_input(line) for line in _entry_lines(conn, row["id"])]
        if wanted == sorted((s.account_code, s.side, s.amount_minor) for s in stored):
            matches.append(row["id"])
    return tuple(matches)


def _as_input(line: Line) -> LineInput:
    side: Side = "debit" if line.debit_minor else "credit"
    return LineInput(
        line.account_code, side, line.debit_minor or line.credit_minor, line.memo
    )


def _mirror(line: Line) -> LineInput:
    """Return the same amount on the opposite side."""
    same = _as_input(line)
    return replace(same, side="credit" if same.side == "debit" else "debit")


def _without_ids(entry: Entry) -> Entry:
    lines = tuple(replace(line, line_id=None) for line in entry.lines)
    return replace(entry, entry_id=None, lines=lines)


# --- Validation -------------------------------------------------------------


def _clean(text: str, label: str) -> str:
    clean = " ".join(text.split())
    if not clean:
        raise LedgerError(f"{label} must not be empty")
    if len(clean) > MAX_TEXT:
        raise LedgerError(f"{label} is longer than {MAX_TEXT} characters")
    return clean


def _check_lines(lines: Sequence[LineInput]) -> None:
    if not 2 <= len(lines) <= MAX_LINES:
        raise LedgerError(f"an entry needs from 2 to {MAX_LINES} lines")
    for number, line in enumerate(lines, 1):
        if line.side not in ("debit", "credit"):
            raise LedgerError(f"line {number}: side must be 'debit' or 'credit'")
        if type(line.amount_minor) is not int:
            raise LedgerError(
                f"line {number}: amount must be an integer of minor units"
            )
        if not 0 < line.amount_minor <= MAX_AMOUNT_MINOR:
            raise LedgerError(
                f"line {number}: amount must be positive and not too large"
            )
        if len(line.memo) > MAX_TEXT:
            raise LedgerError(
                f"line {number}: memo is longer than {MAX_TEXT} characters"
            )
    debits = sum(line.amount_minor for line in lines if line.side == "debit")
    credits = sum(line.amount_minor for line in lines if line.side == "credit")
    if debits != credits:
        larger = "debits" if debits > credits else "credits"
        raise UnbalancedEntryError(larger, abs(debits - credits))


class UnbalancedEntryError(LedgerError):
    """Debits and credits differ."""

    def __init__(self, larger_side: str, difference_minor: int) -> None:
        self.larger_side = larger_side
        self.difference_minor = difference_minor
        super().__init__(
            f"entry does not balance: {larger_side} are larger by "
            f"{difference_minor} minor units"
        )


def _check_reference(conn: sqlite3.Connection, reference: str | None) -> None:
    if reference is None:
        return
    row = conn.execute(
        "SELECT id FROM journal_entries WHERE reference = ?", (reference,)
    ).fetchone()
    if row is not None:
        raise LedgerError(
            f"reference {reference!r} is already used by entry {row['id']}"
        )


def _check_reversible(entry: Entry) -> None:
    if entry.reversed_by_entry_id is not None:
        raise LedgerError(
            f"entry {entry.entry_id} was already reversed by "
            f"entry {entry.reversed_by_entry_id}"
        )
    if entry.kind == "reversal":
        raise LedgerError("a reversal cannot be reversed; post the entry again instead")
    for line in entry.lines:
        if line.recategorized_by_entry_id is not None:
            raise LedgerError(
                f"line {line.line_id} was recategorized; first reverse "
                f"entry {line.recategorized_by_entry_id}"
            )


def _check_recategorizable(entry: Entry, line: Line, new_account_code: str) -> None:
    if entry.reversed_by_entry_id is not None or entry.kind == "reversal":
        raise LedgerError(f"entry {entry.entry_id} is part of a reversal")
    if line.recategorized_by_entry_id is not None:
        raise LedgerError(
            f"line {line.line_id} was already recategorized by "
            f"entry {line.recategorized_by_entry_id}; recategorize its line instead"
        )
    if line.reconciled_on is not None:
        raise LedgerError(f"line {line.line_id} is reconciled to a statement")
    if line.account_code == new_account_code:
        raise LedgerError(
            f"line {line.line_id} is already in account {new_account_code}"
        )


def _check_range(start: date | None, end: date | None) -> None:
    if start is not None and end is not None and start > end:
        raise LedgerError(f"start date {start} is after end date {end}")


def _check_limit(limit: int) -> None:
    if not 1 <= limit <= 500:
        raise LedgerError("limit must be from 1 to 500")


def _check_statement_order(
    conn: sqlite3.Connection, account: sqlite3.Row, statement_date: date
) -> None:
    latest = _latest_statement(conn, account)
    if latest is not None and statement_date.isoformat() < latest:
        raise LedgerError(
            f"account {account['code']} is already reconciled to {latest}; "
            "statements must be reconciled in date order"
        )


def _selected_total(
    conn: sqlite3.Connection,
    account: sqlite3.Row,
    line_ids: Sequence[int],
    statement_date: date,
) -> int:
    """Validate the selected lines and return their natural-side total."""
    if not line_ids:
        raise LedgerError("select at least one line to reconcile")
    if len(set(line_ids)) != len(line_ids):
        raise LedgerError("the same line was selected more than once")
    total = 0
    for line_id in line_ids:
        row = conn.execute(
            "SELECT * FROM posted_lines WHERE id = ?", (line_id,)
        ).fetchone()
        if row is None or row["account_id"] != account["id"]:
            raise LedgerError(f"line {line_id} is not in account {account['code']}")
        if row["statement_date"] is not None:
            raise LedgerError(f"line {line_id} is already reconciled")
        if row["entry_date"] > statement_date.isoformat():
            raise LedgerError(f"line {line_id} is dated after the statement")
        total += _natural(row["type"], row["debit_minor"] - row["credit_minor"])
    return total


# --- Queries and conversions ------------------------------------------------


def _iso(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def _natural(account_type: str, debit_net: int) -> int:
    """Express debits minus credits on the account's normal side."""
    return debit_net if account_type in DEBIT_NORMAL else -debit_net


def _account_nets(conn: sqlite3.Connection, as_of: date | None) -> list[sqlite3.Row]:
    """Return every account with ``net`` = debits minus credits."""
    return conn.execute(
        """
        SELECT a.id, a.code, a.name, a.type,
               coalesce(sum(p.debit_minor - p.credit_minor), 0) AS net
        FROM accounts AS a
        LEFT JOIN posted_lines AS p
               ON p.account_id = a.id AND (:as_of IS NULL OR p.entry_date <= :as_of)
        GROUP BY a.id ORDER BY a.code
        """,
        {"as_of": _iso(as_of)},
    ).fetchall()


def _find_account(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        "SELECT a.id, a.code, a.name, a.type,"
        " (SELECT coalesce(sum(debit_minor - credit_minor), 0) FROM posted_lines"
        "  WHERE account_id = a.id) AS net"
        " FROM accounts AS a WHERE a.code = ?",
        (code,),
    ).fetchone()
    if row is None:
        raise LedgerError(
            f"there is no account with code {code!r}; use list_accounts to see valid codes"
        )
    return row


def _find_reconcilable(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    account = _find_account(conn, code)
    if account["type"] not in RECONCILABLE:
        raise LedgerError(
            f"account {code} is {account['type']}; only asset and liability "
            "accounts have statements to reconcile"
        )
    return account


def _account_from_row(row: sqlite3.Row) -> Account:
    return Account(
        code=row["code"],
        name=row["name"],
        type=row["type"],
        normal_side="debit" if row["type"] in DEBIT_NORMAL else "credit",
        balance_minor=_natural(row["type"], row["net"]),
    )


def _entry_lines(conn: sqlite3.Connection, entry_id: int) -> tuple[Line, ...]:
    rows = conn.execute(
        """
        SELECT p.*, (
            SELECT c.id FROM journal_entries AS c
            WHERE c.corrects_line_id = p.id AND c.status = 'posted'
              AND NOT EXISTS (SELECT 1 FROM journal_entries AS r
                              WHERE r.reverses_entry_id = c.id)
        ) AS corrected_by
        FROM posted_lines AS p WHERE p.entry_id = ? ORDER BY p.id
        """,
        (entry_id,),
    ).fetchall()
    return tuple(
        Line(
            line_id=row["id"],
            account_code=row["code"],
            account_name=row["name"],
            debit_minor=row["debit_minor"],
            credit_minor=row["credit_minor"],
            memo=row["memo"],
            reconciled_on=row["statement_date"],
            recategorized_by_entry_id=row["corrected_by"],
        )
        for row in rows
    )


def _type_total(rows: Iterable[sqlite3.Row], account_type: AccountType) -> int:
    return sum(
        _natural(account_type, r["net"]) for r in rows if r["type"] == account_type
    )


def _statement_rows(
    rows: Iterable[sqlite3.Row], account_type: AccountType
) -> tuple[IncomeStatementRow, ...]:
    return tuple(
        IncomeStatementRow(r["code"], r["name"], _natural(account_type, r["net"]))
        for r in rows
        if r["type"] == account_type
    )


def _reconciled_balance(conn: sqlite3.Connection, account: sqlite3.Row) -> int:
    row = conn.execute(
        "SELECT coalesce(sum(debit_minor - credit_minor), 0) AS net FROM posted_lines"
        " WHERE account_id = ? AND statement_date IS NOT NULL",
        (account["id"],),
    ).fetchone()
    return _natural(account["type"], row["net"])


def _latest_statement(conn: sqlite3.Connection, account: sqlite3.Row) -> str | None:
    row = conn.execute(
        "SELECT max(statement_date) AS latest FROM posted_lines WHERE account_id = ?",
        (account["id"],),
    ).fetchone()
    latest: str | None = row["latest"]
    return latest
