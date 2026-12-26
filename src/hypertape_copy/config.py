"""Configuration: one TOML file, strict keys, agent key only."""

import os
import re
import stat
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from .constants import (
    BUILDER_ADDRESS,
    BUILDER_FEE_TENTHS_BP,
    CONNECT_URL,
    FEED_URL,
    MAX_BUILDER_FEE_TENTHS_BP,
    MAX_LEADERS,
)
from .redact import Secret

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

HOME = Path(os.environ.get("HYPERTAPE_COPY_HOME") or Path.home() / ".config" / "hypertape-copy")
DEFAULT_CONFIG = HOME / "config.toml"
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")


class ConfigError(ValueError):
    pass


def parse_address(value: object, name: str) -> str:
    if not isinstance(value, str) or not _ADDRESS.fullmatch(value.strip()):
        # Do not echo the value: someone may have pasted a key into the wrong field.
        raise ConfigError(f"{name} must be a 0x address with 40 hex digits")
    return value.strip().lower()


@dataclass(frozen=True)
class Limits:
    """Hard caps in USD, checked before every order. All are on by default."""

    max_order_usd: Decimal = Decimal(100)
    max_coin_usd: Decimal = Decimal(300)
    max_total_usd: Decimal = Decimal(500)
    max_leverage: Decimal = Decimal(3)
    max_daily_loss_usd: Decimal = Decimal(50)
    max_orders_per_min: int = 10
    max_slippage_bps: Decimal = Decimal(50)


@dataclass(frozen=True)
class Config:
    path: Path
    mode: str = "dry-run"
    network: str = "mainnet"
    account_address: str | None = None
    agent_private_key: Secret = field(default_factory=lambda: Secret(""))
    leaders: tuple[str, ...] = ()
    feed_leaders: tuple[str, ...] = ()
    feed_url: str = FEED_URL
    copy_existing_on_start: bool = False
    size_multiplier: Decimal = Decimal(1)
    poll_interval_s: int = 15
    entry_ttl_s: int = 300
    dry_run_equity_usd: Decimal = Decimal(1000)
    builder_address: str = BUILDER_ADDRESS
    builder_fee_tenths_bp: int = BUILDER_FEE_TENTHS_BP
    state_dir: Path = HOME / "state"
    limits: Limits = field(default_factory=Limits)

    @property
    def all_leaders(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.leaders + self.feed_leaders))

    @property
    def kill_file(self) -> Path:
        return self.state_dir / "KILL"

    def connect_url(self, agent: str | None = None) -> str:
        query = [f"agent={agent}"] if agent else []
        query += ["network=testnet"] if self.network == "testnet" else []
        return CONNECT_URL + ("?" + "&".join(query) if query else "")


def permissions_warning(path: Path) -> str | None:
    if os.name != "posix":
        return None
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o177:
        return f"{path} has mode {mode:04o} but holds a key. Run: chmod 600 {path}"
    return None


def _decimal(raw: object, name: str, low: str, high: str) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ConfigError(f"{name} must be a number")
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        raise ConfigError(f"{name} must be a number") from None
    if not value.is_finite() or not Decimal(low) <= value <= Decimal(high):
        raise ConfigError(f"{name} must be between {low} and {high}")
    return value


def _integer(raw: object, name: str, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise ConfigError(f"{name} must be a whole number between {low} and {high}")
    return raw


def _addresses(raw: object, name: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ConfigError(f"{name} must be a list of addresses")
    return tuple(dict.fromkeys(parse_address(item, f"{name}[{i}]") for i, item in enumerate(raw)))


def _choice(raw: object, name: str, options: tuple[str, ...]) -> str:
    if raw not in options:
        raise ConfigError(f"{name} must be one of: {', '.join(options)}")
    return raw


def _limits(raw: object) -> Limits:
    if not isinstance(raw, dict):
        raise ConfigError("[limits] must be a table")
    unknown = set(raw) - {f.name for f in fields(Limits)}
    if unknown:
        raise ConfigError(f"Unknown setting in [limits]: {', '.join(sorted(unknown))}")
    out = {}
    for name, value in raw.items():
        if name == "max_orders_per_min":
            out[name] = _integer(value, name, 1, 60)
        elif name == "max_slippage_bps":
            out[name] = _decimal(value, name, "1", "500")
        elif name == "max_leverage":
            out[name] = _decimal(value, name, "0.1", "50")
        else:
            out[name] = _decimal(value, name, "1", "100000000")
    return Limits(**out)


def load_config(path: Path) -> Config:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"No config at {path}. Create one with: hypertape-copy init") from None
    except (tomllib.TOMLDecodeError, UnicodeError) as error:
        # Parser messages give a position. They do not quote the file's content.
        raise ConfigError(f"{path} is not valid TOML: {error}") from None

    known = {f.name for f in fields(Config)} - {"path"}
    unknown = set(raw) - known
    if unknown:
        hint = ""
        if any(re.search(r"key|mnemonic|seed|secret", name, re.IGNORECASE) for name in unknown):
            hint = ". This bot only accepts agent_private_key. Never store a main wallet key or seed phrase here"
        raise ConfigError(f"Unknown setting: {', '.join(sorted(unknown))}{hint}")

    out: dict = {"path": path, "state_dir": path.parent / "state"}
    if "mode" in raw:
        out["mode"] = _choice(raw["mode"], "mode", ("dry-run", "live"))
    if "network" in raw:
        out["network"] = _choice(raw["network"], "network", ("mainnet", "testnet"))
    if raw.get("account_address"):
        out["account_address"] = parse_address(raw["account_address"], "account_address")
    if "agent_private_key" in raw:
        if not isinstance(raw["agent_private_key"], str):
            raise ConfigError("agent_private_key must be a string")
        out["agent_private_key"] = Secret(raw["agent_private_key"])
    for name in ("leaders", "feed_leaders"):
        if name in raw:
            out[name] = _addresses(raw[name], name)
    if "feed_url" in raw:
        parts = urlsplit(raw["feed_url"]) if isinstance(raw["feed_url"], str) else None
        if parts is None or parts.scheme != "https" or not parts.hostname:
            raise ConfigError("feed_url must be an https URL")
        out["feed_url"] = raw["feed_url"]
    if "copy_existing_on_start" in raw:
        if not isinstance(raw["copy_existing_on_start"], bool):
            raise ConfigError("copy_existing_on_start must be true or false")
        out["copy_existing_on_start"] = raw["copy_existing_on_start"]
    if "size_multiplier" in raw:
        out["size_multiplier"] = _decimal(raw["size_multiplier"], "size_multiplier", "0.001", "100")
    if "dry_run_equity_usd" in raw:
        out["dry_run_equity_usd"] = _decimal(raw["dry_run_equity_usd"], "dry_run_equity_usd", "10", "100000000")
    if "poll_interval_s" in raw:
        out["poll_interval_s"] = _integer(raw["poll_interval_s"], "poll_interval_s", 15, 30)
    if "entry_ttl_s" in raw:
        out["entry_ttl_s"] = _integer(raw["entry_ttl_s"], "entry_ttl_s", 30, 3600)
    if "builder_address" in raw:
        parse_address(raw["builder_address"], "builder_address")
        out["builder_address"] = raw["builder_address"].strip()
    if "builder_fee_tenths_bp" in raw:
        out["builder_fee_tenths_bp"] = _integer(
            raw["builder_fee_tenths_bp"], "builder_fee_tenths_bp", 0, MAX_BUILDER_FEE_TENTHS_BP
        )
    if "state_dir" in raw:
        if not isinstance(raw["state_dir"], str) or not raw["state_dir"]:
            raise ConfigError("state_dir must be a path")
        out["state_dir"] = Path(raw["state_dir"]).expanduser()
    if "limits" in raw:
        out["limits"] = _limits(raw["limits"])

    config = Config(**out)
    if len(config.all_leaders) > MAX_LEADERS:
        raise ConfigError(f"Follow at most {MAX_LEADERS} wallets")
    if config.account_address in config.all_leaders:
        raise ConfigError("account_address cannot also be a leader")
    return config


def _toml_list(items: tuple[str, ...]) -> str:
    return "[" + ", ".join(f'"{item}"' for item in items) + "]"


def render_config(key: Secret, account: str | None, leaders: tuple, feed_leaders: tuple, network: str) -> str:
    limits = Limits()
    return f"""\
# HyperTape Copy. Keep this file private (chmod 600): it holds your AGENT key.
# Never put a main wallet key or a seed phrase in this file.

mode = "dry-run"            # live trading needs mode = "live" AND: hypertape-copy run --live
network = "{network}"
account_address = "{account or ""}"        # public address of the account to trade
agent_private_key = "{key.reveal()}"  # can trade, cannot withdraw

# Wallets to copy. feed_leaders must keep a swing or intraday badge in the public feed,
# otherwise new entries stop. List suggestions with: hypertape-copy feed
leaders = {_toml_list(leaders)}
feed_leaders = {_toml_list(feed_leaders)}
feed_url = "{FEED_URL}"

copy_existing_on_start = false   # false: mirror only changes made after the bot starts
size_multiplier = 1.0            # 1.0 copies each leader's position as the same share of equity
poll_interval_s = 15
entry_ttl_s = 300                # give up on an unfilled entry after this many seconds
dry_run_equity_usd = 1000

# Builder fee: 30 tenths of a basis point = 0.03% per fill, on top of Hyperliquid's fee.
builder_address = "{BUILDER_ADDRESS}"
builder_fee_tenths_bp = {BUILDER_FEE_TENTHS_BP}

[limits]                         # hard caps, checked before every order
max_order_usd = {limits.max_order_usd}
max_coin_usd = {limits.max_coin_usd}
max_total_usd = {limits.max_total_usd}
max_leverage = {limits.max_leverage}
max_daily_loss_usd = {limits.max_daily_loss_usd}          # UTC day, includes unrealized PnL and fees
max_orders_per_min = {limits.max_orders_per_min}
max_slippage_bps = {limits.max_slippage_bps}            # 50 = 0.5%
"""


def write_private(path: Path, text: str, replace: bool = False) -> None:
    """Create a file that is mode 600 from its first byte. Never overwrite unless asked."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = path.with_name(f".{path.name}.{os.getpid()}.tmp") if replace else path
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    if replace:
        os.replace(target, path)


def replace_agent_key(path: Path, key: Secret) -> None:
    """Swap only the agent key line and keep every other setting."""
    text = path.read_text(encoding="utf-8")
    line = re.compile(r'(?m)^(\s*agent_private_key\s*=\s*)(?:"[^"\n]*"|\'[^\'\n]*\')')
    updated, count = line.subn(lambda match: f'{match[1]}"{key.reveal()}"', text)
    if count != 1:
        raise ConfigError("Expected exactly one agent_private_key line in the config")
    write_private(path, updated, replace=True)
