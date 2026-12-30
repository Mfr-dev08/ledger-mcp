"""Create, check, and test Claude Desktop configuration for the MCP server."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ledger_mcp import db

SERVER_NAME = "ledger"
CHECK_TIMEOUT_SECONDS = 60


def server_command(source_root: Path) -> list[str]:
    """Return the command that starts the server on this computer.

    The packaged Windows program is both the setup app and the server: started with
    ``--db``, it runs as the server.
    """
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return [str(executable)]
    if executable.stem.lower() == "pythonw":
        executable = executable.with_name("python" + executable.suffix)
    return [str(executable), str(source_root / "server.py")]


def build_config(
    command: Sequence[str], ledger: Path, *, read_only: bool = False
) -> dict[str, Any]:
    """Return a complete Claude Desktop configuration with one server."""
    args = [*command[1:], "--db", str(ledger.resolve())]
    if read_only:
        args.append("--read-only")
    return {"mcpServers": {SERVER_NAME: {"command": command[0], "args": args}}}


def render_config(config: Mapping[str, Any]) -> str:
    """Return configuration as JSON text."""
    return json.dumps(config, indent=2, ensure_ascii=False)


def default_config_path() -> Path:
    """Return the usual location of Claude Desktop's configuration file."""
    if sys.platform == "win32":
        roaming = os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming"
        folder = Path(roaming)
    elif sys.platform == "darwin":
        folder = Path.home() / "Library" / "Application Support"
    else:
        folder = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return folder / "Claude" / "claude_desktop_config.json"


def validate_config(text: str) -> list[str]:
    """Return every problem found in the ``ledger`` entry; empty means valid.

    Nothing in the configuration is executed.
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return [
            f"This is not valid JSON (line {exc.lineno}, column {exc.colno}): "
            f"{exc.msg}. Windows paths need double backslashes."
        ]
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return ["There is no 'mcpServers' section."]
    entry = servers.get(SERVER_NAME)
    if not isinstance(entry, dict):
        return [f"There is no '{SERVER_NAME}' entry inside 'mcpServers'."]
    return _command_problems(entry.get("command")) + _args_problems(entry.get("args"))


def check_server(command: Sequence[str], ledger: Path) -> tuple[bool, str]:
    """Start the server in check mode and return its result and message."""
    # Makes a packaged app start a second copy of itself as an independent program.
    environment = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    try:
        result = subprocess.run(
            [*command, "--db", str(ledger.resolve()), "--check"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CHECK_TIMEOUT_SECONDS,
            env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except OSError as exc:
        return False, f"cannot start {command[0]}: {exc.strerror}"
    except subprocess.TimeoutExpired:
        return False, f"no answer within {CHECK_TIMEOUT_SECONDS} seconds"
    return result.returncode == 0, result.stderr.strip()


def _command_problems(command: Any) -> list[str]:
    if not isinstance(command, str) or not command:
        return ["'command' is missing."]
    path = Path(command)
    if not path.is_absolute():
        return [f"'command' must be a full path, not {command!r}."]
    if not path.is_file():
        return [f"The program {command} does not exist."]
    return []


def _args_problems(args: Any) -> list[str]:
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        return ["'args' must be a list of text values."]
    if "--db" not in args[:-1]:
        return ["'args' must contain '--db' followed by the ledger path."]
    problems = []
    ledger = Path(args[args.index("--db") + 1])
    if not ledger.is_absolute():
        problems.append(f"The ledger path must be a full path, not '{ledger}'.")
    else:
        try:
            with db.connect(ledger, read_only=True):
                pass
        except db.DatabaseFileError as exc:
            problems.append(f"Ledger problem: {exc}.")
    script = args[0]
    if script.endswith(".py") and not Path(script).is_file():
        problems.append(f"The server script {script} does not exist.")
    return problems
