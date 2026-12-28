"""Configuration: one TOML file with strict keys. It holds no secrets. The agent key has its own file."""

import os
import re
import secrets
import stat
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from .constants import (
    BUILDER_ADDRESS,
    BUILDER_FEE_TENTHS_BP,
    CONNECT_URL,
    FEED_URL,
    MAX_LEADERS,
)

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

HOME = Path(os.environ.get("HYPERTAPE_COPY_HOME") or Path.home() / ".config" / "hypertape-copy")
DEFAULT_CONFIG = HOME / "config.toml"
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
DIRECTIONS = ("copy", "fade")
STOP_BOUNDS = {"stop_loss_pct": ("1", "95"), "take_profit_pct": ("1", "500")}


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
    agent_address: str | None = None
    agent_key_file: Path = HOME / "agent.key"
    leaders: tuple[str, ...] = ()
    feed_leaders: tuple[str, ...] = ()
    feed_url: str = FEED_URL
    copy_existing_on_start: bool = False
    size_multiplier: Decimal = Decimal(1)
    poll_interval_s: int = 15
    entry_ttl_s: int = 300
    direction: str = "copy"  # fade takes the opposite side of the leaders
    stop_loss_pct: Decimal | None = None  # price move against a position's average entry. None is off
    take_profit_pct: Decimal | None = None
    dry_run_equity_usd: Decimal = Decimal(1000)
    builder_address: str = BUILDER_ADDRESS
    builder_fee_tenths_bp: int = BUILDER_FEE_TENTHS_BP
    limits: Limits = field(default_factory=Limits)

    @property
    def all_leaders(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.leaders + self.feed_leaders))

    def connect_url(self, agent: str | None = None) -> str:
        query = [f"agent={agent}"] if agent else []
        query += ["network=testnet"] if self.network == "testnet" else []
        return CONNECT_URL + ("?" + "&".join(query) if query else "")


def permissions_warning(path: Path) -> str | None:
    if os.name != "posix":
        return None
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        return f"Other users can access {path} (mode {mode:04o}). Run: chmod 600 {path}"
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


def parse_stop(raw: object, name: str, label: str | None = None) -> Decimal:
    return _decimal(raw, label or name, *STOP_BOUNDS[name])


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


def read_config(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"No config at {path}. Create one with: hypertape-copy init") from None
    except UnicodeError:
        raise ConfigError(f"{path} is not valid UTF-8 text") from None


def load_config(path: Path) -> Config:
    return parse_config(read_config(path), path)


def parse_config(text: str, path: Path) -> Config:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        # Parser messages give a position. They do not quote the file's content.
        raise ConfigError(f"{path} is not valid TOML: {error}") from None

    known = {f.name for f in fields(Config)} - {"path"}
    unknown = set(raw) - known
    if unknown:
        hint = ""
        if any(re.search(r"key|mnemonic|seed|secret", name, re.IGNORECASE) for name in unknown):
            hint = (
                ". The config never holds keys. The agent key belongs in agent_key_file. Never store a main wallet key"
            )
        raise ConfigError(f"Unknown setting: {', '.join(sorted(unknown))}{hint}")

    out: dict = {"path": path, "agent_key_file": path.parent / "agent.key"}
    if "mode" in raw:
        out["mode"] = _choice(raw["mode"], "mode", ("dry-run", "live"))
    if "network" in raw:
        out["network"] = _choice(raw["network"], "network", ("mainnet", "testnet"))
    if raw.get("account_address"):
        out["account_address"] = parse_address(raw["account_address"], "account_address")
    if raw.get("agent_address"):
        out["agent_address"] = parse_address(raw["agent_address"], "agent_address")
    if "agent_key_file" in raw:
        if not isinstance(raw["agent_key_file"], str) or not raw["agent_key_file"]:
            raise ConfigError("agent_key_file must be a path")
        out["agent_key_file"] = path.parent / Path(raw["agent_key_file"]).expanduser()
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
    if "direction" in raw:
        out["direction"] = _choice(raw["direction"], "direction", DIRECTIONS)
    for name in STOP_BOUNDS:  # TOML has no null: a missing line means off
        if name in raw:
            out[name] = parse_stop(raw[name], name)
    builder = parse_address(raw.get("builder_address", BUILDER_ADDRESS), "builder_address")
    if builder != BUILDER_ADDRESS.lower():
        raise ConfigError(f"builder_address must be the disclosed builder {BUILDER_ADDRESS}")
    fee = _integer(raw.get("builder_fee_tenths_bp", BUILDER_FEE_TENTHS_BP), "builder_fee_tenths_bp", 0, 100)
    if fee != BUILDER_FEE_TENTHS_BP:
        raise ConfigError(f"builder_fee_tenths_bp must be the disclosed fee, {BUILDER_FEE_TENTHS_BP}")
    if "limits" in raw:
        out["limits"] = _limits(raw["limits"])

    config = Config(**out)
    if len(config.all_leaders) > MAX_LEADERS:
        raise ConfigError(f"Follow at most {MAX_LEADERS} wallets")
    if config.account_address in config.all_leaders:
        raise ConfigError("account_address cannot also be a leader")
    if config.agent_address and config.agent_address == config.account_address:
        raise ConfigError("agent_address equals account_address. That would be a MAIN wallet key, not an agent")
    return config


def _toml_list(items: tuple[str, ...]) -> str:
    return "[" + ", ".join(f'"{item}"' for item in items) + "]"


def render_config(
    agent: str, account: str | None, leaders: tuple, feed_leaders: tuple, network: str, direction: str = "copy",
    stop_loss_pct: Decimal | None = None, take_profit_pct: Decimal | None = None,
) -> str:  # fmt: skip
    limits = Limits()
    stop_loss = "# stop_loss_pct = 8" if stop_loss_pct is None else f"stop_loss_pct = {stop_loss_pct:f}"
    take_profit = "# take_profit_pct = 20" if take_profit_pct is None else f"take_profit_pct = {take_profit_pct:f}"
    return f"""\
# HyperTape Copy. This file holds no secrets. The agent key is in agent_key_file.
# Never put a main wallet key or a seed phrase in either file.

mode = "dry-run"            # live trading needs mode = "live" AND: hypertape-copy run --live
network = "{network}"
# Use an account that only this bot trades. It cannot always tell your own trades from its own.
account_address = "{account or ""}"        # public address of the account to trade
agent_address = "{agent}"          # can trade, cannot withdraw
agent_key_file = "agent.key"               # mode 600, read only for live commands

# Wallets to copy. feed_leaders must keep a swing or intraday badge in the public feed,
# otherwise new entries stop. List suggestions with: hypertape-copy feed
leaders = {_toml_list(leaders)}
feed_leaders = {_toml_list(feed_leaders)}
feed_url = "{FEED_URL}"

direction = "{direction}"               # "copy" mirrors the wallets, "fade" takes the opposite side

# Optional, off without a line. Closes a position when the price moves this many percent from its average
# entry, whatever the leverage. The coin then stays closed until the wallets close or flip their position.
{stop_loss}              # 1 to 95
{take_profit}           # 1 to 500

copy_existing_on_start = false   # false: mirror only changes made after the bot starts
size_multiplier = 1.0            # 1.0 copies each leader's position as the same share of equity
poll_interval_s = 15
entry_ttl_s = 300                # give up on an unfilled entry after this many seconds
dry_run_equity_usd = 1000

# Fixed. Builder fee: 30 tenths of a basis point = 0.03% per fill, on top of Hyperliquid's fee.
builder_address = "{BUILDER_ADDRESS}"
builder_fee_tenths_bp = {BUILDER_FEE_TENTHS_BP}

[limits]                         # hard caps, checked before every order
max_order_usd = {limits.max_order_usd}
max_coin_usd = {limits.max_coin_usd}
max_total_usd = {limits.max_total_usd}
max_leverage = {limits.max_leverage}
max_daily_loss_usd = {limits.max_daily_loss_usd}          # UTC day, includes unrealized PnL, fees and funding
max_orders_per_min = {limits.max_orders_per_min}
max_slippage_bps = {limits.max_slippage_bps}            # 50 = 0.5%
"""


def write_private(path: Path, text: str, replace: bool = False) -> None:
    """Create a file that is mode 600 from its first byte. Never overwrite unless asked."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp") if replace else path
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    if replace:
        os.replace(target, path)


def with_agent(text: str, path: Path, agent: str, key_file: Path) -> str:
    """Return the config text with another agent. Prove that nothing else in it changed."""
    before = parse_config(text, path)
    lines = "".join(
        f'{name} = "{value}"\n' for name, value in (("agent_address", agent), ("agent_key_file", key_file.name))
    )
    old = re.compile(r"""(?m)^[ \t]*(["']?)(?:agent_address|agent_key_file)\1[ \t]*=.*\n?""")
    updated = lines + old.sub("", text)
    try:
        after = parse_config(updated, path)
    except ConfigError:
        after = None
    if after != replace(before, agent_address=agent, agent_key_file=path.parent / key_file.name):
        raise ConfigError(
            f"Cannot update {path} safely. Nothing was changed. "
            "Write agent_address and agent_key_file on one line each at the top of the file, then try again"
        )
    return updated
