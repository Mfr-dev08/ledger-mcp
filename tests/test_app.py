"""The setup app, bundled files, and Claude Desktop configuration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from ledger_mcp.client_config import (
    build_config,
    check_server,
    default_config_path,
    render_config,
    server_command,
    validate_config,
)
from scripts.seed_demo import create_ledger

ROOT = Path(__file__).resolve().parent.parent

tk = pytest.importorskip("tkinter", reason="tkinter is not installed")

import gui_common  # noqa: E402
import ledger_mcp_gui  # noqa: E402


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    path = tmp_path / "my ledger.db"
    create_ledger(path)
    return path


@pytest.fixture
def display() -> None:
    try:
        tk.Tk().destroy()
    except tk.TclError:
        pytest.skip("no display available")


def test_resource_path_in_source_and_in_a_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert gui_common.resource_path(ledger_mcp_gui.SEED_SCRIPT).is_file()
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert gui_common.resource_path("scripts/x.py") == tmp_path / "scripts/x.py"


def test_app_passes_its_self_test() -> None:
    assert ledger_mcp_gui.self_test() == 0


def test_program_runs_as_the_server_when_given_a_ledger(
    monkeypatch: pytest.MonkeyPatch, ledger: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["ledger-mcp", "--db", str(ledger), "--check"])
    assert ledger_mcp_gui.main() == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "13 tools ready" in captured.err


def test_packaged_program_is_its_own_server(monkeypatch: pytest.MonkeyPatch) -> None:
    program = str(Path("/apps/ledger-mcp.exe").absolute())
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", program)
    assert server_command(ROOT) == [program]


def test_generated_config_is_valid_and_its_command_works(ledger: Path) -> None:
    command = server_command(ROOT)
    config = build_config(command, ledger, read_only=True)
    assert config["mcpServers"]["ledger"]["args"][-1] == "--read-only"
    assert validate_config(render_config(config)) == []
    passed, message = check_server(command, ledger)
    assert passed and "13 tools ready" in message
    passed, message = check_server(command, ledger.with_name("missing.db"))
    assert not passed and "no ledger at" in message


def test_config_never_uses_pythonw(monkeypatch: pytest.MonkeyPatch) -> None:
    folder = Path("/python").absolute()
    monkeypatch.setattr(sys, "executable", str(folder / "pythonw.exe"))
    assert server_command(ROOT)[0] == str(folder / "python.exe")


def test_config_problems_are_explained(ledger: Path) -> None:
    def problems(**changes: Any) -> str:
        config = build_config(server_command(ROOT), ledger)
        config["mcpServers"]["ledger"].update(changes)
        return " ".join(validate_config(json.dumps(config)))

    assert problems() == ""
    assert "double backslashes" in validate_config(r'{"a": "C:\me"}')[0]
    assert "mcpServers" in validate_config("[]")[0]
    assert "'ledger' entry" in validate_config('{"mcpServers": {}}')[0]
    assert "full path" in problems(command="python")
    assert "does not exist" in problems(command=str(ledger.with_name("gone.exe")))
    assert "'--db'" in problems(args=["server.py"])
    assert "full path" in problems(args=["--db", "ledger.db"])
    assert "not a readable ledger" in problems(args=["--db", str(Path(__file__))])


def test_default_config_path_is_the_claude_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", "roaming")
    expected = Path("roaming", "Claude", "claude_desktop_config.json")
    assert default_config_path() == expected


@pytest.mark.usefixtures("display")
def test_mcp_helper_window(ledger: Path) -> None:
    app = ledger_mcp_gui.McpHelperApp()
    try:
        app.select_ledger(ledger)
        assert "Trial balance: balanced" in app.status.text()
        assert validate_config(app.config_text.text()) == []
        app.read_only.set(True)
        app.refresh_config()
        assert "--read-only" in app.config_text.text()
    finally:
        app.destroy()
