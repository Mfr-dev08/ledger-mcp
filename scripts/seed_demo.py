"""Create a ledger with a freelance/student chart of accounts and demo entries.

python scripts/seed_demo.py --db demo.db
python scripts/seed_demo.py --db my-ledger.db --currency PKR --accounts-only
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger_mcp import db, engine  # noqa: E402
from ledger_mcp.client_config import (  # noqa: E402
    build_config,
    render_config,
    server_command,
)
from ledger_mcp.engine import AccountType, LineInput, WriteContext  # noqa: E402
from ledger_mcp.money import parse_money  # noqa: E402

ACCOUNTS: tuple[tuple[str, str, AccountType], ...] = (
    ("1000", "Cash", "asset"),
    ("1010", "Checking Account", "asset"),
    ("1020", "Savings Account", "asset"),
    ("1100", "Accounts Receivable", "asset"),
    ("1500", "Computer Equipment", "asset"),
    ("2000", "Credit Card", "liability"),
    ("2100", "Student Loan", "liability"),
    ("3000", "Opening Balances", "equity"),
    ("3100", "Owner Drawings", "equity"),
    ("4000", "Freelance Income", "income"),
    ("4100", "Scholarships and Grants", "income"),
    ("4200", "Interest Income", "income"),
    ("5000", "Software and Subscriptions", "expense"),
    ("5100", "Tuition and Course Fees", "expense"),
    ("5200", "Books and Supplies", "expense"),
    ("5300", "Rent", "expense"),
    ("5400", "Groceries and Meals", "expense"),
    ("5500", "Transport", "expense"),
    ("5600", "Internet and Phone", "expense"),
    ("5700", "Bank and Platform Fees", "expense"),
    ("5999", "Uncategorized Expense", "expense"),
)

DemoLine = tuple[str, engine.Side, str]
DemoEntry = tuple[str, str, str | None, tuple[DemoLine, ...]]

ENTRIES: tuple[DemoEntry, ...] = (
    (
        "2026-10-01", "Opening balances", "OPEN-2026",
        (
            ("1010", "debit", "2400.00"),
            ("1020", "debit", "1500.00"),
            ("2100", "credit", "3000.00"),
            ("3000", "credit", "900.00"),
        ),
    ),
    (
        "2026-10-02", "October rent", None,
        (("5300", "debit", "550.00"), ("1010", "credit", "550.00")),
    ),
    (
        "2026-10-05", "Invoice 001: landing page design", "INV-001",
        (("1100", "debit", "1200.00"), ("4000", "credit", "1200.00")),
    ),
    (
        "2026-10-09", "Autumn scholarship payment", None,
        (("1010", "debit", "1000.00"), ("4100", "credit", "1000.00")),
    ),
    (
        "2026-10-12", "Course fees", None,
        (("5100", "debit", "780.00"), ("1010", "credit", "780.00")),
    ),
    (
        "2026-10-19", "Invoice 001 paid, less platform fee", "PAY-001",
        (
            ("1010", "debit", "1140.00"),
            ("5700", "debit", "60.00"),
            ("1100", "credit", "1200.00"),
        ),
    ),
    (
        "2026-10-23", "Design software, annual plan", None,
        (("5000", "debit", "119.88"), ("2000", "credit", "119.88")),
    ),
    (
        "2026-11-02", "Groceries and transit pass", None,
        (
            ("5400", "debit", "86.45"),
            ("5500", "debit", "42.00"),
            ("1010", "credit", "128.45"),
        ),
    ),
    (
        "2026-11-06", "Used laptop for client work", None,
        (("1500", "debit", "640.00"), ("1010", "credit", "640.00")),
    ),
    (
        "2026-11-10", "Card purchase 7731", None,
        (("5999", "debit", "34.99"), ("2000", "credit", "34.99")),
    ),
    (
        "2026-11-15", "Credit card payment", None,
        (("2000", "debit", "119.88"), ("1010", "credit", "119.88")),
    ),
    (
        "2026-11-30", "Savings interest", None,
        (("1020", "debit", "3.17"), ("4200", "credit", "3.17")),
    ),
)  # fmt: skip


def seed_accounts(conn: sqlite3.Connection, context: WriteContext) -> None:
    """Create the starter chart of accounts."""
    for code, name, account_type in ACCOUNTS:
        engine.create_account(
            conn, context, code=code, name=name, account_type=account_type
        )


def seed_entries(conn: sqlite3.Connection, context: WriteContext) -> None:
    """Post the demo journal entries."""
    units = engine.get_settings(conn).minor_units
    for entry_date, description, reference, lines in ENTRIES:
        engine.post_entry(
            conn,
            context,
            entry_date=date.fromisoformat(entry_date),
            description=description,
            reference=reference,
            lines=[
                LineInput(code, side, parse_money(amount, units))
                for code, side, amount in lines
            ],
        )


def create_ledger(
    path: Path, currency: str = "USD", *, accounts_only: bool = False
) -> int:
    """Create a ledger file and return the number of entries posted."""
    context = WriteContext(actor="scripts/seed_demo.py", reason="Set up the ledger")
    db.create_database(path, currency.upper())
    with db.connect(path) as conn:
        seed_accounts(conn, context)
        if not accounts_only:
            seed_entries(conn, context)
        return engine.list_entries(conn).total_matches


def main(argv: Sequence[str] | None = None) -> int:
    """Create a ledger, then print the Claude Desktop configuration for it."""
    parser = argparse.ArgumentParser(description="Create a ledger for ledger_mcp.")
    parser.add_argument("--db", type=Path, default=Path("demo.db"))
    parser.add_argument("--currency", default="USD", help="three-letter code")
    parser.add_argument(
        "--accounts-only", action="store_true", help="skip the demo journal entries"
    )
    args = parser.parse_args(argv)
    path = args.db.expanduser()
    try:
        entries = create_ledger(path, args.currency, accounts_only=args.accounts_only)
    except (db.DatabaseFileError, engine.LedgerError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Created {path} with {len(ACCOUNTS)} accounts and {entries} entries")
    print("\nClaude Desktop configuration for this ledger:\n")
    print(render_config(build_config(server_command(ROOT), path)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
