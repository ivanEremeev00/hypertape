"""A machine-readable description of the command line, the config file and the safety rules."""

import argparse
from dataclasses import fields
from pathlib import Path

from . import __version__
from .config import Config, Limits
from .constants import BUILDER_ADDRESS, BUILDER_FEE_TENTHS_BP, MAX_LEADERS, fee_percent
from .output import NEXT_STEPS

# type, lowest, highest, meaning. The bounds repeat parse_config, and a test keeps them equal.
SETTINGS = {
    "mode": ("dry-run | live", None, None, "Live trading needs live here and the --live flag"),
    "network": ("mainnet | testnet", None, None, "Hyperliquid network"),
    "account_address": ("address", None, None, "Public address of the account to trade. Use it for this bot only"),
    "agent_address": ("address", None, None, "Public address of the agent key. Written by init"),
    "agent_key_file": ("path", None, None, "File with the trade-only agent key, mode 600. Do not read or print it"),
    "leaders": ("address list", None, None, "Wallets to copy, any address"),
    "feed_leaders": ("address list", None, None, "Wallets to copy that must keep a badge in the public feed"),
    "feed_url": ("https URL", None, None, "Public wallet feed"),
    "copy_existing_on_start": ("boolean", None, None, "false mirrors only changes made after the bot starts"),
    "size_multiplier": ("number", "0.001", "100", "1 copies each position as the same share of equity"),
    "poll_interval_s": ("integer", "15", "30", "Seconds between passes"),
    "entry_ttl_s": ("integer", "30", "3600", "Seconds before an unfilled entry is given up"),
    "direction": ("copy | fade", None, None, "copy mirrors the wallets. fade takes the opposite side of each position"),
    "stop_loss_pct": (
        "number", "1", "95",
        "Closes a position after this % price move against its average entry, before leverage. Off when absent",
    ),
    "take_profit_pct": ("number", "1", "500", "The same for a % price move in favor of the position. Off when absent"),
    "dry_run_equity_usd": ("number", "10", "100000000", "Simulated account size in dry-run"),
    "builder_address": ("address", None, None, "Fixed. Any other value is refused"),
    "builder_fee_tenths_bp": ("integer", "30", "30", "Fixed. 30 is 0.03% per fill"),
}  # fmt: skip
LIMITS = {
    "max_order_usd": ("number", "1", "100000000", "Per opening order"),
    "max_coin_usd": ("number", "1", "100000000", "Bot exposure per coin"),
    "max_total_usd": ("number", "1", "100000000", "Bot exposure in total"),
    "max_leverage": ("number", "0.1", "50", "Account notional divided by equity"),
    "max_daily_loss_usd": ("number", "1", "100000000", "UTC day, unrealized PnL, fees and funding included"),
    "max_orders_per_min": ("integer", "1", "60", "Two of them are reserved for exits"),
    "max_slippage_bps": ("number", "1", "500", "Distance from the mid price. 50 is 0.5%"),
}
# reads the agent key, can send orders or cancels, what it changes, ask the user first
EFFECTS = {
    "init": ("no", "no", "Creates a config and a new agent key. Never overwrites either", False),
    "run": (
        "only live", 'only with --live and mode = "live"',
        "Trades. Without both live settings it only simulates. Runs until stopped, or one pass with --once", True,
    ),
    "status": ("no", "no", "Nothing", False),
    "kill": ("only live", "cancels bot orders in live mode", "Turns the kill switch on. Positions stay open", False),
    "resume": ("no", "no", "Clears the kill switch and any halt", True),
    "flatten": ("only live", "only with --confirm", "Closes bot-owned positions. Lists them without --confirm", True),
    "feed": ("no", "no", "Nothing", False),
    "claim-fees": ("builder key", "claims fees", "For the builder only. Users and their agents never need it", True),
    "schema": ("no", "no", "Nothing", False),
}  # fmt: skip
SAFETY = [
    "Never ask for, read or store the private key or seed phrase of a main wallet. The bot refuses such a key.",
    "The agent key can trade and lose money. It cannot withdraw or transfer. Never print the key file.",
    'Dry-run is the default. Live trading needs mode = "live" in the config and the --live flag.',
    "The user approves the agent and the builder fee in their own wallet. No command can do that for them.",
    "After a stop-loss or take-profit, that side of the coin stays closed until the wallets close or flip.",
    "Every order passes the limits. Ask the user before raising a limit, going live, resuming or flattening.",
    "Stopping the bot, also with kill, leaves positions open and unmanaged.",
    "--json never skips a check or a confirmation. There are no interactive prompts.",
]


def _flag(action: argparse.Action) -> dict:
    kind = "flag" if action.nargs == 0 else {int: "integer", Path: "path"}.get(action.type, "string")
    default = action.default if action.default is not argparse.SUPPRESS else False
    return {
        "flags": list(action.option_strings), "type": kind, "required": action.required,
        "repeatable": isinstance(action.default, list), "help": action.help,
        "default": str(default) if isinstance(default, Path) else default,
        **({"choices": list(action.choices)} if action.choices else {}),
    }  # fmt: skip


def _flags(parser: argparse.ArgumentParser) -> list[dict]:
    return [_flag(a) for a in parser._actions if a.option_strings and a.dest not in ("help", "version")]


def _settings(table: dict, source: type) -> dict:
    out = {}
    for field in fields(source):
        if field.name not in table:
            continue
        kind, low, high, text = table[field.name]
        default = str(field.default) if isinstance(field.default, Path) else field.default
        out[field.name] = {"type": kind, "default": default, "description": text}
        if low is not None:
            out[field.name] |= {"minimum": float(low), "maximum": float(high)}
    return out


def describe(root: argparse.ArgumentParser) -> dict:
    commands = next(a for a in root._actions if isinstance(a, argparse._SubParsersAction)).choices
    names = ("reads_key", "sends_orders", "changes", "ask_user_first")
    return {
        "name": root.prog,
        "version": __version__,
        "description": root.description,
        "commands": {
            name: {"description": sub.description, "flags": _flags(sub), **dict(zip(names, EFFECTS[name]))}
            for name, sub in commands.items()
        },
        "config": {
            "format": "TOML. Unknown settings are refused",
            "max_wallets": MAX_LEADERS,
            "settings": _settings(SETTINGS, Config),
            "limits": _settings(LIMITS, Limits),
        },
        "fee": {
            "builder_fee_per_live_fill": fee_percent(BUILDER_FEE_TENTHS_BP),
            "builder_address": BUILDER_ADDRESS,
            "note": "On top of Hyperliquid's own fee, on opens and closes. Dry-run is free. No subscription",
        },
        "safety": SAFETY,
        "json_output": {
            "success": {"ok": True, "command": "status", "data": {"messages": ["what text mode prints"]}},
            "error": {
                "ok": False, "command": "status", "error_code": "one of error_codes", "message": "what went wrong",
                "next_step": "what to do", "exit_code": 1, "data": {"messages": []},
            },
            "streams": "One JSON object on stdout when the command ends. Logs go to stderr",
            "exit_codes": {
                "0": "ok", "1": "error", "2": "bad usage, or flatten without --confirm", "130": "interrupted",
            },
            "error_codes": NEXT_STEPS,
        },
    }  # fmt: skip
