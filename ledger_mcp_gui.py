"""Desktop setup app: create a ledger and connect it to Claude Desktop.

This is also the entrypoint of the packaged Windows program. Without arguments it
opens the setup window. With ``--db`` it runs as the MCP server, which is how Claude
Desktop starts it. ``--self-test`` checks a build without opening a window.
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from types import ModuleType

from gui_common import AppWindow, OutputBox, add_note, resource_path
from ledger_mcp import db, engine
from ledger_mcp.client_config import (
    build_config,
    check_server,
    default_config_path,
    render_config,
    server_command,
    validate_config,
)
from ledger_mcp.money import format_money

SEED_SCRIPT = "scripts/seed_demo.py"
DEFAULT_FOLDER = Path.home() / "LedgerMCP"

DISCLAIMER = (
    "The ledger file stays on this computer, but anything Claude reads from it is sent "
    "to Anthropic as part of your chat. This app does not give tax, legal, or "
    "accounting advice."
)
NEXT_STEPS = (
    "In Claude Desktop, open Settings > Developer > Edit Config and paste this in. If "
    "the file already has settings, add only the 'ledger' part inside 'mcpServers'. "
    "Then quit Claude Desktop completely and open it again."
)


class McpHelperApp(AppWindow):
    """Ledger status, configuration snippet, and checks."""

    def __init__(self) -> None:
        super().__init__("Ledger MCP Setup")
        self.ledger = tk.StringVar(self, "No ledger selected")
        self.read_only = tk.BooleanVar(self, value=False)
        self._ledger_path: Path | None = None
        self._build_ledger_section()
        self._build_config_section()
        add_note(self, DISCLAIMER).grid(row=2, column=0, sticky="w", padx=12, pady=10)

    def select_ledger(self, path: Path) -> None:
        """Show a ledger's status and its configuration."""
        self.status.show(describe_ledger(path))
        self._ledger_path = path
        self.ledger.set(str(path))
        self.refresh_config()

    def refresh_config(self) -> None:
        """Rebuild the snippet for the current ledger and mode."""
        if self._ledger_path is not None:
            command = server_command(resource_path("."))
            config = build_config(
                command, self._ledger_path, read_only=self.read_only.get()
            )
            self.config_text.show(render_config(config))

    def create_demo(self) -> None:
        """Create a ledger with sample entries."""
        if path := self._ask_new_file("demo.db"):
            load_seed_script().create_ledger(path)
            self.select_ledger(path)

    def create_empty(self) -> None:
        """Create a ledger with a chart of accounts and no entries."""
        currency = simpledialog.askstring(
            "Currency", "Three-letter currency code, such as USD or PKR:", parent=self
        )
        if not currency:
            return
        if path := self._ask_new_file("ledger.db"):
            load_seed_script().create_ledger(path, currency.strip(), accounts_only=True)
            self.select_ledger(path)

    def open_ledger(self) -> None:
        """Select an existing ledger."""
        chosen = filedialog.askopenfilename(
            parent=self, title="Open a ledger", filetypes=[("Ledger files", "*.db")]
        )
        if chosen:
            self.select_ledger(Path(chosen))

    def copy_config(self) -> None:
        """Put the snippet on the clipboard."""
        self._require_ledger()
        self.clipboard_clear()
        self.clipboard_append(self.config_text.text())
        messagebox.showinfo("Copied", NEXT_STEPS, parent=self)

    def test_server(self) -> None:
        """Start the server briefly to prove that the snippet's command works."""
        path = self._require_ledger()
        passed, message = check_server(server_command(resource_path(".")), path)
        if passed:
            messagebox.showinfo("Server works", message, parent=self)
        else:
            messagebox.showerror("Server problem", message, parent=self)

    def validate_file(self) -> None:
        """Check an existing Claude Desktop configuration file."""
        usual = default_config_path()
        chosen = filedialog.askopenfilename(
            parent=self,
            title="Choose claude_desktop_config.json",
            initialdir=usual.parent if usual.parent.is_dir() else Path.home(),
            initialfile=usual.name,
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not chosen:
            return
        problems = validate_config(Path(chosen).read_text(encoding="utf-8-sig"))
        if problems:
            messagebox.showwarning("Problems found", "\n\n".join(problems), parent=self)
        else:
            messagebox.showinfo("Valid", "The ledger entry looks correct.", parent=self)

    def _build_ledger_section(self) -> None:
        frame = ttk.LabelFrame(self, text="1. Ledger", padding=10)
        frame.grid(row=0, column=0, sticky="nsew", padx=12, pady=(12, 6))
        frame.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self._buttons(
            frame,
            ("Create demo ledger...", self.create_demo),
            ("Create my ledger...", self.create_empty),
            ("Open ledger...", self.open_ledger),
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(frame, textvariable=self.ledger).grid(
            row=1, column=0, sticky="w", pady=6
        )
        self.status = OutputBox(frame, height=8)
        self.status.grid(row=2, column=0, sticky="nsew")
        frame.rowconfigure(2, weight=1)

    def _build_config_section(self) -> None:
        frame = ttk.LabelFrame(self, text="2. Claude Desktop", padding=10)
        frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=6)
        frame.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        ttk.Checkbutton(
            frame,
            text="Read-only: Claude can view the ledger but not change it",
            variable=self.read_only,
            command=self.refresh_config,
        ).grid(row=0, column=0, sticky="w")
        self.config_text = OutputBox(frame, height=13)
        self.config_text.grid(row=1, column=0, sticky="nsew", pady=6)
        frame.rowconfigure(1, weight=1)
        self._buttons(
            frame,
            ("Copy", self.copy_config),
            ("Test server", self.test_server),
            ("Check existing config file...", self.validate_file),
        ).grid(row=2, column=0, sticky="w")

    def _buttons(
        self, master: tk.Misc, *actions: tuple[str, Callable[[], None]]
    ) -> ttk.Frame:
        frame = ttk.Frame(master)
        for column, (label, action) in enumerate(actions):
            button = ttk.Button(frame, text=label, command=self._guard(action))
            button.grid(row=0, column=column, padx=(0, 8))
        return frame

    def _guard(self, action: Callable[[], None]) -> Callable[[], None]:
        """Show expected failures as a message."""

        def run() -> None:
            try:
                action()
            except (
                engine.LedgerError,
                db.DatabaseFileError,
                OSError,
                ValueError,
            ) as exc:
                messagebox.showerror("Cannot continue", str(exc), parent=self)

        return run

    def _ask_new_file(self, name: str) -> Path | None:
        DEFAULT_FOLDER.mkdir(parents=True, exist_ok=True)
        chosen = filedialog.asksaveasfilename(
            parent=self,
            title="Name the new ledger",
            initialdir=DEFAULT_FOLDER,
            initialfile=name,
            defaultextension=".db",
            filetypes=[("Ledger files", "*.db")],
            confirmoverwrite=False,
        )
        return Path(chosen) if chosen else None

    def _require_ledger(self) -> Path:
        if self._ledger_path is None:
            raise engine.LedgerError("Create or open a ledger first.")
        return self._ledger_path


def load_seed_script() -> ModuleType:
    """Load ``scripts/seed_demo.py`` from the source tree or the bundle."""
    path = resource_path(SEED_SCRIPT)
    spec = importlib.util.spec_from_file_location("seed_demo", path)
    if spec is None or spec.loader is None:
        raise OSError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def describe_ledger(path: Path) -> str:
    """Summarize a ledger, including its trial balance check."""
    with db.connect(path, read_only=True) as conn:
        settings = engine.get_settings(conn)
        report = engine.get_trial_balance(conn)
        entries = engine.list_entries(conn, limit=1).total_matches
        uncategorized = sum(
            account.balance_minor != 0
            for account in engine.list_accounts(conn)
            if "uncategorized" in account.name.lower()
        )

    def money(amount_minor: int) -> str:
        return f"{format_money(amount_minor, settings.minor_units):>16}"

    verdict = "balanced" if report.is_balanced else "OUT OF BALANCE"
    lines = [
        f"{len(report.rows)} accounts, {entries} entries, currency {settings.currency}",
        f"Trial balance: {verdict}",
        f"  Debits       {money(report.total_debits_minor)}",
        f"  Credits      {money(report.total_credits_minor)}",
        f"  Assets       {money(report.total_assets_minor)}",
        f"  Liabilities  {money(report.total_liabilities_minor)}",
        f"  Net income   {money(report.net_income_to_date_minor)}",
    ]
    if uncategorized:
        lines.append("Some amounts are still uncategorized.")
    return "\n".join(lines)


def self_test() -> int:
    """Create a demo ledger, check it, and start the real server against it."""
    with tempfile.TemporaryDirectory() as folder:
        ledger = Path(folder, "demo.db")
        entries = load_seed_script().create_ledger(ledger)
        status = describe_ledger(ledger)
        command = server_command(resource_path("."))
        problems = validate_config(render_config(build_config(command, ledger)))
        server_works, _ = check_server(command, ledger)
    tk.Tcl().eval("info patchlevel")
    passed = entries == 12 and "Trial balance: balanced" in status and not problems
    return 0 if passed and server_works else 1


def main() -> int:
    """Open the setup window, run the self-test, or run as the MCP server."""
    arguments = sys.argv[1:]
    if arguments == ["--self-test"]:
        return self_test()
    if arguments:
        from ledger_mcp.server import main as run_server

        return run_server(arguments)
    McpHelperApp().mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
