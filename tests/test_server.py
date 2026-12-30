"""The MCP surface, exercised through a real in-memory client."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

import pytest
from mcp import Client

from ledger_mcp.server import create_server, main
from scripts import seed_demo

T = TypeVar("T")
READ_TOOLS = {
    "list_accounts",
    "get_entry",
    "list_entries",
    "get_trial_balance",
    "get_income_statement",
    "get_unreconciled_lines",
    "get_audit_log",
}
WRITE_TOOLS = {
    "create_account",
    "post_entry",
    "reverse_entry",
    "recategorize_line",
    "reconcile_lines",
    "undo_last_reconciliation",
}


@pytest.fixture
def ledger_path(tmp_path: Path) -> Path:
    path = tmp_path / "demo ledger.db"
    assert seed_demo.main(["--db", str(path)]) == 0
    return path


def use_client(
    path: Path, steps: Callable[[Client], Awaitable[T]], *, read_only: bool = False
) -> T:
    async def session() -> T:
        async with Client(create_server(path, read_only=read_only)) as client:
            return await steps(client)

    return asyncio.run(session())


async def call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return dict(result.structured_content)


async def call_error(client: Client, tool: str, **arguments: Any) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return str(result.content[0])


def book_purchase(debit: str, credit: str, **changes: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "entry_date": "2026-12-01",
        "description": "Textbook",
        "reason": "User bought a book",
        "lines": [
            {"account_code": "5200", "side": "debit", "amount": debit},
            {"account_code": "1010", "side": "credit", "amount": credit},
        ],
    }
    return arguments | changes


def test_write_tools_preview_by_default_and_read_only_mode_hides_them(
    ledger_path: Path,
) -> None:
    async def tools(client: Client) -> dict[str, Any]:
        return {tool.name: tool for tool in (await client.list_tools()).tools}

    full = use_client(ledger_path, tools)
    assert set(full) == READ_TOOLS | WRITE_TOOLS
    for name, tool in full.items():
        assert tool.annotations.read_only_hint is (name in READ_TOOLS)
    for name in WRITE_TOOLS:
        assert full[name].input_schema["properties"]["dry_run"]["default"] is True
        assert "reason" in full[name].input_schema["required"]
    assert set(use_client(ledger_path, tools, read_only=True)) == READ_TOOLS


def test_preview_commit_and_audit(ledger_path: Path) -> None:
    async def steps(client: Client) -> None:
        preview = await call(client, "post_entry", **book_purchase("45.50", "45.50"))
        assert (preview["committed"], preview["entry"]["entry_id"]) == (False, None)
        assert preview["entry"]["total_debits"] == "45.50"
        saved = await call(
            client, "post_entry", **book_purchase("45.50", "45.50", dry_run=False)
        )
        assert saved["committed"]
        log = await call(client, "get_audit_log", limit=2)
        assert [r["outcome"] for r in log["records"]] == ["committed", "previewed"]
        assert " via " in log["records"][0]["actor"]
        assert log["records"][0]["reason"] == "User bought a book"
        trial = await call(client, "get_trial_balance")
        assert (trial["variance"], trial["is_balanced"]) == ("0.00", True)
        assert "_minor" not in json.dumps([preview, saved, log, trial])

    use_client(ledger_path, steps)


def test_errors_are_clear(ledger_path: Path) -> None:
    async def steps(client: Client) -> None:
        error = await call_error(
            client, "post_entry", **book_purchase("10.10", "10.00")
        )
        assert "debits are larger by 0.10" in error
        error = await call_error(
            client, "post_entry", **book_purchase("1.005", "1.005")
        )
        assert "line 1 amount" in error and "decimal places" in error
        error = await call_error(client, "post_entry", **book_purchase(5.5, "5.5"))  # type: ignore[arg-type]
        assert "valid string" in error
        error = await call_error(client, "get_unreconciled_lines", account_code="42")
        assert "no account with code '42'" in error
        error = await call_error(client, "get_trial_balance", as_of="31/12/2026")
        assert "YYYY-MM-DD" in error
        error = await call_error(client, "get_entry", entry_id=2**70)
        assert "less than or equal" in error

    use_client(ledger_path, steps)


def test_categorize_and_reconcile_the_credit_card(ledger_path: Path) -> None:
    async def steps(client: Client) -> None:
        found = await call(client, "list_entries", account_code="5999")
        line = found["entries"][0]["lines"][0]
        moved = await call(
            client,
            "recategorize_line",
            line_id=line["line_id"],
            new_account_code="5000",
            reason="User said it was software",
            dry_run=False,
        )
        assert moved["balance_changes"][0]["after"] == "154.87"
        card = await call(client, "get_unreconciled_lines", account_code="2000")
        assert card["ledger_balance"] == "34.99"
        result = await call(
            client,
            "reconcile_lines",
            account_code="2000",
            line_ids=[item["line_id"] for item in card["lines"]],
            statement_date="2026-11-30",
            statement_balance="34.99",
            reason="November statement",
            dry_run=False,
        )
        assert (result["is_balanced"], result["difference"]) == (True, "0.00")

    use_client(ledger_path, steps)


def test_server_refuses_to_start_without_a_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--db", str(tmp_path / "missing.db")]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no ledger at" in captured.err
