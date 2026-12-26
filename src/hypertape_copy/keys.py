"""Key files and agent history. Only live commands import a key."""

import json
import os
import stat
from pathlib import Path

from . import state
from .config import Config, ConfigError, write_private
from .redact import Secret
from .signing import address_from_key


class KeyRefused(ConfigError):
    pass


def read_private(path: Path) -> Secret:
    """Read a key only after the opened file itself proves to be private to this user."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise KeyRefused(f"Cannot open the key file {path}: {error.strerror}") from None
    with os.fdopen(descriptor, "r", encoding="ascii", errors="replace") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise KeyRefused(f"{path} must be a regular file that you own. The key was not read")
        if info.st_mode & 0o077:
            raise KeyRefused(f"Other users can access {path}. The key was not read. Run: chmod 600 {path}")
        folder = path.resolve().parent.stat()
        if folder.st_uid not in (os.getuid(), 0) or folder.st_mode & 0o022 and not folder.st_mode & stat.S_ISVTX:
            raise KeyRefused(f"Other users can replace files in {path.parent}. The key was not read")
        return Secret(handle.read(4096).strip())


def load_agent_key(config: Config) -> tuple[Secret, str]:
    """Load the agent key for a live command. Refuse a main wallet key."""
    key = read_private(config.agent_key_file)
    try:
        address = address_from_key(key)
    except ValueError as error:
        raise KeyRefused(str(error)) from None
    if address == config.account_address:
        raise KeyRefused(
            "The agent key file holds the key of account_address itself. That is a MAIN wallet key. "
            "Delete it and create an agent key with: hypertape-copy init --rotate-agent"
        )
    if address != config.agent_address:
        raise KeyRefused(
            f"The key file belongs to {address}, but agent_address in the config is {config.agent_address}. "
            "Create a new agent with: hypertape-copy init --rotate-agent"
        )
    return key, address


class SignerHistory:
    """Every agent this OS user ever used live, independent of any config or trading database.

    Hyperliquid may forget an agent's nonces once its approval ends, so an old signed order could be
    replayed if the same key were approved again. A key whose approval ended or changed stays retired.
    """

    def __init__(self, network: str) -> None:
        self.network = network
        self.path = state.DATA_DIR / "signers.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise KeyRefused(f"Cannot read the agent history {self.path}") from None
        if not isinstance(data, dict):
            raise KeyRefused(f"Cannot read the agent history {self.path}")
        return data

    def retire(self, agent: str, reason: str, only_known: bool = False) -> None:
        name = f"{self.network}:{agent}"
        with state.file_lock("signers", wait_s=10):
            data = self._load()
            entry = data.get(name)
            if entry is None and only_known or entry and entry.get("retired"):
                return
            data[name] = {**(entry or {}), "retired": reason}
            write_private(self.path, json.dumps(data, indent=1), replace=True)

    def check(self, agent: str, now_ms: int) -> None:
        """Raise if this key must not be used again. Needs no network, so an outage cannot hide an expiry."""
        entry = self._load().get(f"{self.network}:{agent}", {})
        reason = entry.get("retired")
        if not reason and entry.get("valid_until", now_ms + 1) <= now_ms:
            reason = "its approval expired"
            self.retire(agent, reason)
        if reason:
            raise KeyRefused(
                f"Agent {agent} is retired: {reason}. Never reuse an agent key. "
                "Create a new one with: hypertape-copy init --rotate-agent"
            )

    def accept(self, agent: str, valid_until_ms: int, now_ms: int) -> None:
        """Record an active approval, or raise if this key must not be used again."""
        self.check(agent, now_ms)
        with state.file_lock("signers", wait_s=10):
            data = self._load()
            entry = data.setdefault(f"{self.network}:{agent}", {})
            if entry.setdefault("valid_until", valid_until_ms) != valid_until_ms:
                entry["retired"] = "it was approved a second time"
            write_private(self.path, json.dumps(data, indent=1), replace=True)
        self.check(agent, now_ms)
