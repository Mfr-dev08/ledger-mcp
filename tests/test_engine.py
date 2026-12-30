"""Accounting rules, enforced by both the engine and the database."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest

from ledger_mcp import db, engine
from ledger_mcp.engine import EntryWrite, LedgerError, LineInput, WriteContext
from ledger_mcp.money import format_money, parse_money
from scripts import seed_demo

COMMIT = WriteContext(actor="pytest", reason="test")
PREVIEW = WriteContext(actor="pytest", reason="test", dry_run=True)
DAY = date(2026, 11, 5)
ACCOUNTS: tuple[tuple[str, str, engine.AccountType], ...] = (
    ("1010", "Bank", "asset"),
    ("2000", "Card", "liability"),
    ("3000", "Opening", "equity"),
    ("4000", "Sales", "income"),
    ("5000", "Books", "expense"),
    ("5999", "Uncategorized", "expense"),
)


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "ledger.db"
    db.create_database(path, "USD")
    with db.connect(path) as conn:
        for code, name, kind in ACCOUNTS:
            engine.create_account(conn, COMMIT, code=code, name=name, account_type=kind)
        yield conn


@pytest.fixture
def demo(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "demo.db"
    assert seed_demo.main(["--db", str(path)]) == 0
    with db.connect(path) as conn:
        yield conn


def post(
    conn: sqlite3.Connection,
    debit: str,
    credit: str,
    amount: int,
    *,
    day: date = DAY,
    context: WriteContext = COMMIT,
    reference: str | None = None,
) -> EntryWrite:
    lines = [LineInput(debit, "debit", amount), LineInput(credit, "credit", amount)]
    return engine.post_entry(
        conn,
        context,
        entry_date=day,
        description="Test",
        lines=lines,
        reference=reference,
    )


def ids(result: EntryWrite) -> tuple[int, list[int]]:
    """Return the committed entry id and its line ids."""
    assert result.entry.entry_id is not None
    lines = [line.line_id for line in result.entry.lines if line.line_id is not None]
    return result.entry.entry_id, lines


def balance(conn: sqlite3.Connection, code: str) -> int:
    return next(a.balance_minor for a in engine.list_accounts(conn) if a.code == code)


def outcomes(conn: sqlite3.Connection) -> list[str]:
    return [record.outcome for record in engine.get_audit_log(conn)]


# --- Balanced entries -------------------------------------------------------


def test_unbalanced_entry_is_rejected_and_logged(ledger: sqlite3.Connection) -> None:
    lines = [LineInput("5000", "debit", 1000), LineInput("1010", "credit", 999)]
    with pytest.raises(engine.UnbalancedEntryError, match="debits are larger by 1"):
        engine.post_entry(
            ledger, COMMIT, entry_date=DAY, description="Bad", lines=lines
        )
    assert engine.list_entries(ledger).total_matches == 0
    record = engine.get_audit_log(ledger)[0]
    assert (record.outcome, record.actor, record.entry_id) == (
        "rejected",
        "pytest",
        None,
    )
    assert record.error is not None and "does not balance" in record.error


def test_split_entry_balances(ledger: sqlite3.Connection) -> None:
    lines = [
        LineInput("5000", "debit", 700),
        LineInput("5999", "debit", 300),
        LineInput("1010", "credit", 1000),
    ]
    result = engine.post_entry(
        ledger, COMMIT, entry_date=DAY, description=" Two   things ", lines=lines
    )
    assert result.entry.description == "Two things"
    assert result.entry.total_debits_minor == result.entry.total_credits_minor == 1000


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [LineInput("1010", "debit", 5)],
        [LineInput("1010", "debit", 0), LineInput("5000", "credit", 0)],
        [LineInput("1010", "debit", -5), LineInput("5000", "credit", -5)],
        [LineInput("1010", "debit", 5), LineInput("9999", "credit", 5)],
        [LineInput("1010", "debit", 5.0), LineInput("5000", "credit", 5.0)],  # type: ignore[arg-type]
        [LineInput("1010", "debit", True), LineInput("5000", "credit", True)],
    ],
)
def test_invalid_lines_are_rejected(
    ledger: sqlite3.Connection, lines: list[LineInput]
) -> None:
    with pytest.raises(LedgerError):
        engine.post_entry(
            ledger, COMMIT, entry_date=DAY, description="Bad", lines=lines
        )
    assert engine.list_entries(ledger).total_matches == 0


def test_reference_prevents_double_posting(ledger: sqlite3.Connection) -> None:
    first, _ = ids(post(ledger, "1010", "4000", 500, reference="INV-1"))
    with pytest.raises(LedgerError, match="already used by entry"):
        post(ledger, "1010", "4000", 500, reference="INV-1")
    repeat = post(ledger, "1010", "4000", 500, context=PREVIEW)
    assert repeat.possible_duplicate_entry_ids == (first,)
    assert post(ledger, "1010", "4000", 501).possible_duplicate_entry_ids == ()


# --- Database guarantees that hold even without the engine ------------------


def test_database_refuses_to_post_unbalanced_entries(
    ledger: sqlite3.Connection,
) -> None:
    insert = (
        "INSERT INTO journal_entries (entry_date, description, kind)"
        " VALUES ('2026-01-01', 'raw', 'standard')"
    )
    entry_id = ledger.execute(insert).lastrowid
    publish = "UPDATE journal_entries SET status = 'posted' WHERE id = ?"
    with pytest.raises(sqlite3.IntegrityError, match="two lines"):
        ledger.execute(publish, (entry_id,))
    ledger.executemany(
        "INSERT INTO journal_lines (entry_id, account_id, debit_minor, credit_minor)"
        " VALUES (?, ?, ?, ?)",
        [(entry_id, 1, 100, 0), (entry_id, 2, 0, 99)],
    )
    with pytest.raises(sqlite3.IntegrityError, match="does not balance"):
        ledger.execute(publish, (entry_id,))
    assert engine.get_trial_balance(ledger).total_debits_minor == 0


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE journal_entries SET description = 'x'",
        "UPDATE journal_entries SET status = 'draft'",
        "DELETE FROM journal_entries",
        "UPDATE journal_lines SET debit_minor = 1 WHERE debit_minor > 0",
        "DELETE FROM journal_lines",
        "INSERT INTO journal_lines (entry_id, account_id, debit_minor, credit_minor)"
        " VALUES (1, 1, 5, 0)",
        "REPLACE INTO journal_lines (id, entry_id, account_id, debit_minor, credit_minor)"
        " VALUES (1, 1, 1, 5, 0)",
        "INSERT INTO journal_entries (entry_date, description, kind, status)"
        " VALUES ('2026-01-01', 'x', 'standard', 'posted')",
        "UPDATE accounts SET type = 'equity'",
        "DELETE FROM accounts",
        "UPDATE audit_log SET actor = 'someone else'",
        "DELETE FROM audit_log",
        "UPDATE ledger_settings SET minor_units = 0",
    ],
)
def test_history_cannot_be_rewritten(
    ledger: sqlite3.Connection, statement: str
) -> None:
    post(ledger, "5000", "1010", 1000)
    before = engine.get_entry(ledger, 1)
    with pytest.raises(sqlite3.IntegrityError):
        ledger.execute(statement)
    assert engine.get_entry(ledger, 1) == before


# --- Dry runs and audit -----------------------------------------------------


def test_dry_run_shows_effects_but_saves_only_an_audit_record(
    ledger: sqlite3.Connection,
) -> None:
    preview = post(ledger, "1010", "4000", 2500, context=PREVIEW)
    assert not preview.committed
    assert preview.entry.entry_id is None
    assert [(c.before_minor, c.after_minor) for c in preview.balance_changes] == [
        (0, 2500),
        (0, 2500),
    ]
    assert balance(ledger, "1010") == 0
    assert outcomes(ledger)[0] == "previewed"
    committed = post(ledger, "1010", "4000", 2500)
    assert committed.balance_changes == preview.balance_changes
    entry_id, _ = ids(committed)
    assert engine.get_audit_log(ledger, entry_id=entry_id)[0].outcome == "committed"


def test_writes_need_an_actor_and_a_reason(ledger: sqlite3.Connection) -> None:
    for context in (WriteContext("", "why"), WriteContext("who", "  ")):
        with pytest.raises(LedgerError, match="must not be empty"):
            post(ledger, "1010", "4000", 1, context=context)


# --- Reversals --------------------------------------------------------------


def test_reversal_mirrors_the_entry_and_keeps_history(
    ledger: sqlite3.Connection,
) -> None:
    entry_id, _ = ids(post(ledger, "5000", "1010", 1234))
    result = engine.reverse_entry(ledger, COMMIT, entry_id=entry_id, reversal_date=DAY)
    assert [
        (x.account_code, x.debit_minor, x.credit_minor) for x in result.entry.lines
    ] == [
        ("5000", 0, 1234),
        ("1010", 1234, 0),
    ]
    assert result.entry.reverses_entry_id == entry_id
    original = engine.get_entry(ledger, entry_id)
    assert original.reversed_by_entry_id == result.entry.entry_id
    assert balance(ledger, "5000") == balance(ledger, "1010") == 0
    assert engine.list_entries(ledger).total_matches == 2


def test_invalid_reversals_are_rejected(ledger: sqlite3.Connection) -> None:
    entry_id, _ = ids(post(ledger, "5000", "1010", 10))
    with pytest.raises(LedgerError, match="dated before"):
        engine.reverse_entry(
            ledger, COMMIT, entry_id=entry_id, reversal_date=date(2026, 11, 4)
        )
    reversal, _ = ids(engine.reverse_entry(ledger, COMMIT, entry_id=entry_id))
    with pytest.raises(LedgerError, match="already reversed"):
        engine.reverse_entry(ledger, COMMIT, entry_id=entry_id)
    with pytest.raises(LedgerError, match="cannot be reversed"):
        engine.reverse_entry(ledger, COMMIT, entry_id=reversal)
    with pytest.raises(LedgerError, match="no entry"):
        engine.reverse_entry(ledger, COMMIT, entry_id=999)


# --- Recategorizing ---------------------------------------------------------


def test_recategorizing_moves_the_amount_within_its_original_period(
    ledger: sqlite3.Connection,
) -> None:
    entry_id, lines = ids(post(ledger, "5999", "1010", 800))
    move = {"line_id": lines[0], "new_account_code": "5000"}
    result = engine.recategorize_line(ledger, COMMIT, **move)  # type: ignore[arg-type]
    correction, _ = ids(result)
    assert result.entry.entry_date == DAY.isoformat()
    statement = engine.get_income_statement(ledger, DAY, DAY)
    assert [(r.account_code, r.amount_minor) for r in statement.expenses] == [
        ("5000", 800)
    ]
    assert balance(ledger, "1010") == -800
    with pytest.raises(LedgerError, match="already recategorized"):
        engine.recategorize_line(ledger, COMMIT, **move)  # type: ignore[arg-type]
    with pytest.raises(LedgerError, match=f"first reverse entry {correction}"):
        engine.reverse_entry(ledger, COMMIT, entry_id=entry_id)
    engine.reverse_entry(ledger, COMMIT, entry_id=correction)
    assert balance(ledger, "5999") == 800
    engine.recategorize_line(ledger, COMMIT, **move)  # type: ignore[arg-type]
    assert (balance(ledger, "5999"), balance(ledger, "5000")) == (0, 800)


# --- Reports ----------------------------------------------------------------


def test_demo_trial_balance_has_zero_variance(demo: sqlite3.Connection) -> None:
    report = engine.get_trial_balance(demo)
    assert engine.list_entries(demo).total_matches == 12
    assert (report.variance_minor, report.is_balanced) == (0, True)
    assert report.total_debits_minor == report.total_credits_minor > 0
    assert report.total_assets_minor == (
        report.total_liabilities_minor
        + report.total_equity_minor
        + report.net_income_to_date_minor
    )


def test_trial_balance_respects_as_of(ledger: sqlite3.Connection) -> None:
    post(ledger, "1010", "4000", 100, day=date(2026, 1, 31))
    post(ledger, "1010", "4000", 50, day=date(2026, 2, 1))
    january = engine.get_trial_balance(ledger, date(2026, 1, 31))
    assert (january.total_debits_minor, january.variance_minor) == (100, 0)
    assert engine.get_trial_balance(ledger).total_debits_minor == 150


def test_income_statement_uses_inclusive_dates(demo: sqlite3.Connection) -> None:
    october = engine.get_income_statement(demo, date(2026, 10, 2), date(2026, 10, 23))
    assert (october.total_income_minor, october.total_expenses_minor) == (
        220000,
        150988,
    )
    assert october.net_income_minor == 69012
    with pytest.raises(LedgerError, match="after end date"):
        engine.get_income_statement(demo, date(2026, 2, 1), date(2026, 1, 1))


def test_entry_search_filters(demo: sqlite3.Connection) -> None:
    assert engine.list_entries(demo, text="inv-001").total_matches == 1
    assert engine.list_entries(demo, text="%").total_matches == 0
    assert engine.list_entries(demo, account_code="2000").total_matches == 3
    page = engine.list_entries(demo, start_date=date(2026, 11, 1), limit=2)
    assert (page.total_matches, len(page.entries)) == (5, 2)
    with pytest.raises(LedgerError, match="no account"):
        engine.list_entries(demo, account_code="1010' OR '1'='1")


# --- Reconciliation ---------------------------------------------------------


def test_reconciliation_requires_an_exact_match(ledger: sqlite3.Connection) -> None:
    _, income = ids(post(ledger, "1010", "4000", 1000))
    _, expense = ids(post(ledger, "5000", "1010", 300))
    selected = [income[0], expense[1]]

    def reconcile(context: WriteContext, amount: int) -> engine.ReconciliationResult:
        return engine.reconcile_lines(
            ledger,
            context,
            account_code="1010",
            line_ids=selected,
            statement_date=DAY,
            statement_balance_minor=amount,
        )

    assert reconcile(PREVIEW, 750).difference_minor == 50
    with pytest.raises(LedgerError, match="do not match"):
        reconcile(COMMIT, 750)
    assert engine.get_unreconciled_lines(ledger, "1010").total_lines == 2
    assert reconcile(COMMIT, 700).is_balanced
    report = engine.get_unreconciled_lines(ledger, "1010")
    assert (report.total_lines, report.reconciled_balance_minor) == (0, 700)
    with pytest.raises(LedgerError, match="already reconciled"):
        reconcile(COMMIT, 700)
    undone = engine.undo_last_reconciliation(ledger, COMMIT, account_code="1010")
    assert undone.line_ids == tuple(selected)
    assert engine.get_unreconciled_lines(ledger, "1010").total_lines == 2


def test_liability_amounts_are_positive_when_owed(ledger: sqlite3.Connection) -> None:
    post(ledger, "5000", "2000", 450)
    report = engine.get_unreconciled_lines(ledger, "2000")
    assert (report.lines[0].amount_minor, report.ledger_balance_minor) == (450, 450)
    with pytest.raises(LedgerError, match="only asset and liability"):
        engine.get_unreconciled_lines(ledger, "5000")


# --- Money ------------------------------------------------------------------


def test_minor_unit_arithmetic_is_exact(ledger: sqlite3.Connection) -> None:
    for _ in range(10):
        post(ledger, "1010", "4000", parse_money("0.10", 2))
    assert format_money(balance(ledger, "1010"), 2) == "1.00"
    post(ledger, "1010", "4000", parse_money("9007199254740.93", 2))
    assert format_money(balance(ledger, "1010"), 2) == "9007199254741.93"


def test_money_text_round_trip() -> None:
    assert [parse_money(t, 2) for t in ("1", "1.5", "-0.05", "0.00")] == [
        100,
        150,
        -5,
        0,
    ]
    assert [format_money(n, 2) for n in (100, 5, -5, 0)] == [
        "1.00",
        "0.05",
        "-0.05",
        "0.00",
    ]
    assert (parse_money("150", 0), format_money(-150, 0)) == (150, "-150")


@pytest.mark.parametrize("text", ["", "1.005", "1,000", "$5", "1e3", "NaN", ".5", "٥"])
def test_ambiguous_money_text_is_rejected(text: str) -> None:
    with pytest.raises(ValueError):
        parse_money(text, 2)
