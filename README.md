# ledger-mcp

A local double-entry ledger that Claude can query, categorize and reconcile through the Model Context Protocol (MCP), for freelancers, students and personal finances.

- **The model never does arithmetic.** Claude chooses a tool and explains the result. Python and SQLite calculate every figure.
- **Exact money.** Amounts are integer minor units (cents, paisa) and pass to and from Claude as decimal text. Floats are never used.
- **Every entry balances.** The engine and a database trigger each check that `sum(debits) == sum(credits)`.
- **Permanent history.** Mistakes are corrected with reversing entries. No tool can edit or delete a posted entry.
- **Preview first.** Every write tool defaults to a dry run and is recorded in an audit log.

> **Not tax, legal, or accounting advice.** This software organizes and adds up the data you give it, and its output may contain mistakes. Check important figures and consult a qualified professional before relying on them.

## Download for Windows

Programs for Windows 10 and 11 are published on the [Releases page](https://github.com/Mfr-dev08/ledger-mcp/releases). If no release is listed yet, [run from source](#quickstart-from-source) or [build the program](#build-the-windows-program).

It is one file. Opened normally, it is the setup app. Claude Desktop starts the same file as the MCP server, so put it in a permanent folder before you connect it. A console window may appear for a moment when it opens.

Windows may show "Windows protected your PC", because the program is new and unsigned. First compare the file's checksum with the one in the release notes:

```powershell
Get-FileHash .\ledger-mcp-v0.1.0-windows-x64.exe
```

If they match and you want to continue, select **More info**, then **Run anyway**. You do not need to turn off SmartScreen or your antivirus.

## Quickstart from source

Requires Python 3.11 or newer with tkinter. Run these in the repository folder.

**Windows (PowerShell)**

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python ledger_mcp_gui.py
```

**macOS or Linux**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python ledger_mcp_gui.py
```

The Windows installer from python.org includes tkinter unless "tcl/tk and IDLE" was turned off. Some Linux distributions package it separately. In the commands below, `python` means the one in `.venv`.

## Connect it to Claude Desktop

1. Open the setup app. Select **Create demo ledger...** to experiment, or **Create my ledger...** to start with a chart of accounts and no entries.
2. Select **Test server** to confirm that it starts.
3. Select **Copy**. In Claude Desktop, open Settings > Developer > Edit Config and paste.
4. If the file already has settings, keep them and add only the `ledger` part inside `mcpServers`. **Check existing config file...** finds common mistakes.
5. Quit Claude Desktop completely, not only its window, and open it again.

If you cannot find that menu, the file is usually `%APPDATA%\Claude\claude_desktop_config.json` on Windows and `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS.

With the Windows program, the configuration looks like this:

```json
{
  "mcpServers": {
    "ledger": {
      "command": "C:\\Accounting\\ledger-mcp-v0.1.0-windows-x64.exe",
      "args": ["--db", "C:\\Users\\you\\LedgerMCP\\demo.db"]
    }
  }
}
```

From source, `command` is your Python program and the first argument is the full path to `server.py`. If you move or update the program, or move the ledger, generate the configuration again.

Without the app, `python scripts/seed_demo.py --db demo.db` creates the demo ledger and prints its configuration. Add `--currency PKR --accounts-only` for an empty ledger.

Things to ask Claude with the demo ledger:

- "Show my income statement for October 2026."
- "What is in Uncategorized Expense? Move it to Software."
- "Reconcile my credit card. The 30 November 2026 statement balance is 34.99."

## Architecture

```text
Claude Desktop
     |  MCP over stdio
ledger_mcp/server.py   typed tools, input validation, decimal text in and out
     |
ledger_mcp/engine.py   accounting rules and reports, integer minor units
     |
ledger_mcp/db.py       SQLite schema, constraints and triggers
     |
your-ledger.db         one local file
```

A new entry is written as a draft inside a database transaction. A trigger lets it become posted only if it has at least two lines and `sum(debits) == sum(credits)`. Reports read only posted entries. Other triggers stop posted entries, their lines and the audit log from being changed or deleted.

## Tools

| Read tools | Purpose |
| --- | --- |
| `list_accounts` | Accounts and current balances |
| `get_entry`, `list_entries` | One entry, or a search by account, date and text |
| `get_trial_balance` | Net balances, variance, and totals by account type |
| `get_income_statement` | Income and expenses for a date range |
| `get_unreconciled_lines` | Lines not yet matched to a statement |
| `get_audit_log` | Previewed, committed and rejected writes |

| Write tools | Purpose |
| --- | --- |
| `create_account` | Add an account |
| `post_entry` | Post a balanced entry |
| `reverse_entry` | Cancel an entry with its mirror image |
| `recategorize_line` | Move an amount to another account with a correcting entry |
| `reconcile_lines` | Match lines to a statement. Commits only if the difference is zero |
| `undo_last_reconciliation` | Release the lines of the latest statement |

`recategorize_line` dates its correction the same as the original entry, so it changes past reports. `reverse_entry` uses today's date unless you give another.

If an entry was reversed before it reached the bank, both the entry and its reversal appear as unreconciled. Select both when reconciling. They cancel out.

## Security model

**What the software enforces**

- **Read-only mode.** Tick **Read-only** in the app, or add `"--read-only"` to `args`, and the write tools do not exist. Read tools always open the database in SQLite's read-only mode, in either mode.
- **Balanced, permanent entries.** The engine and the database each reject unbalanced entries. No tool can edit or delete a posted entry.
- **Audit log.** Each write that reaches the ledger is logged with the time, operating system user, MCP client name, reason, arguments and outcome, including previews and rejections. The user and client names come from the system, not the model. The reason is written by the model. Calls with malformed input, such as an invalid date, are refused before this point and are not logged.
- **No SQL from the model.** There is no query tool, and every value is passed as a bound parameter.

**What depends on you and Claude**

- **Dry run.** Every write tool defaults to `dry_run=true`, which runs the full change, shows the result and rolls it back. The server tells Claude to commit only after you approve, but it cannot verify that you did. **Your real checkpoint is Claude Desktop's tool approval prompt.** Avoid choosing "always allow" for write tools, and check that `dry_run` is `false` only when you mean to save.
- **Untrusted text.** A description copied from a bank statement or invoice could contain instructions aimed at Claude. The server tells Claude to treat such text as data, but no prompt is a guarantee. Use read-only mode if you only need reports.

## Privacy

- The server opens no network connections, and has no telemetry or API keys.
- The ledger file is local, but **what Claude reads from it is sent to Anthropic** as part of your conversation.
- The database is not encrypted. Use disk encryption and keep backups.
- `.gitignore` excludes databases, and CSV or JSON files in the repository root. Check what you commit.

## Build the Windows program

On Windows 10 or 11, with Python 3.11 or newer:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
```

The script creates its own environment, runs the tests, builds with PyInstaller and runs the program's self-test. It writes the `.exe` and `SHA256SUMS.txt` to `dist\`. Attach both to a GitHub release instead of committing them.

The program contains Python, Tcl/Tk and other open source packages. If you distribute it, include the license notices that those projects require.

## Repository layout

```text
server.py                    MCP server entrypoint when running from source
ledger_mcp_gui.py            setup app, and entrypoint of the Windows program
gui_common.py                bundled-file lookup and shared window code
ledger_mcp/server.py         MCP tools
ledger_mcp/engine.py         accounting rules and reports
ledger_mcp/db.py             SQLite schema, constraints and triggers
ledger_mcp/money.py          exact amounts
ledger_mcp/client_config.py  Claude Desktop configuration
scripts/seed_demo.py         creates demo and empty ledgers
build_exe.ps1                Windows build
tests/                       run with: python -m pytest
```

This project uses version 2 of the MCP Python SDK. Version 1 examples that import `FastMCP` do not apply.

## Limits

- One currency per ledger.
- No closed periods: entries can be posted to any date.
- No tax calculation, invoicing or bank connection.

## License

MIT. See `LICENSE`.
