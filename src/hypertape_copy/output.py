"""JSON output for programs and AI agents. It changes what a command prints, never what it does.

With --json, stdout carries exactly one JSON object. Logs stay on stderr. Every string is redacted.
"""

import json
from decimal import Decimal
from typing import Any

from .redact import redact

# What to do next, for each error code. Steps that touch money or a stop signal go through the user.
NEXT_STEPS = {
    "USAGE_ERROR": "List every command and flag with: hypertape-copy schema",
    "CONFIG_NOT_FOUND": "Create a config in dry-run mode with: hypertape-copy init --json",
    "CONFIG_ERROR": "Fix the setting or flag named in the message. See the config section of: hypertape-copy schema",
    "KEY_REFUSED": "Do not work around this check. A new agent key comes from: hypertape-copy init --rotate-agent --json. "
    "The user approves it in their own wallet",
    "LIVE_REFUSED": "Show the user the message. Going live needs their settings and their wallet approvals. "
    "Dry-run needs neither: hypertape-copy run --once --json",
    "KILL_SWITCH_ON": "Ask the user first. Only if they agree: hypertape-copy resume --json",
    "ALREADY_RUNNING": "Read its state with: hypertape-copy status --json. Stop it with: hypertape-copy kill --json",
    "STATE_ERROR": "Do not retry blindly. Show the user the message and ask them to check their positions and open orders "
    "on Hyperliquid",
    "API_ERROR": "Wait a minute and try again. A missing answer never means that a position is closed",
    "MISSING_DEPENDENCY": "Install the copy extra: uv sync --frozen --no-dev --extra copy",
    "CONFIRMATION_REQUIRED": "Show the user the positions. Only if they agree: hypertape-copy flatten --confirm --json",
    "RUN_FAILED": "Read the log on stderr, then: hypertape-copy status --json. Positions stay open and unmanaged",
    "INTERRUPTED": "Nothing is confirmed. Read the state with: hypertape-copy status --json",
    "INTERNAL_ERROR": "Nothing is confirmed. Read the log on stderr, then: hypertape-copy status --json",
}


class Report:
    """Collects what a command says and finds. Inactive unless --json is given."""

    def __init__(self) -> None:
        self.active = False
        self.data: dict[str, Any] = {}
        self.messages: list[str] = []

    def start(self) -> None:
        self.active, self.data, self.messages = True, {}, []

    def stop(self) -> None:
        self.active = False

    def add(self, **data: Any) -> None:
        if self.active:
            self.data.update(data)

    def result(self) -> dict[str, Any]:
        return {**self.data, "messages": self.messages}


REPORT = Report()


class Text:
    """A minimal text sink for the help and version output of argparse."""

    def __init__(self) -> None:
        self.text = ""

    def write(self, text: str) -> None:
        self.text += text

    def flush(self) -> None:
        pass


def clean(value: Any) -> Any:
    """Redact every string on its own, so that redaction can never break the JSON around it."""
    if isinstance(value, dict):
        return {str(key): clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value]
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(value)


def success(command: str | None, data: dict) -> str:
    return json.dumps(clean({"ok": True, "command": command, "data": data}), allow_nan=False)


def failure(command: str | None, code: str, message: object, exit_code: int, data: dict) -> str:
    return json.dumps(clean({
        "ok": False, "command": command, "error_code": code, "message": message, "next_step": NEXT_STEPS[code],
        "exit_code": exit_code, "data": data,
    }), allow_nan=False)  # fmt: skip
