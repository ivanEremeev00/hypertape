#!/usr/bin/env python3
"""HyperTape read-only MCP server over stdio (default) or Streamable HTTP."""

from __future__ import annotations

import argparse
import json
import re
import sys
from contextvars import ContextVar
from decimal import Decimal
from http.client import HTTPException

import copyharbor
from copyability import wallet_copyability
from hl_snapshot import market_rows, position_rows, post_info

SERVER_VERSION = "1.4.2"
SERVER_INFO = {"name": "hypertape-mcp", "version": SERVER_VERSION}
PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
ADDRESS = {
    "type": "string",
    "pattern": "^0x[0-9a-fA-F]{40}$",
    "description": "Public Hyperliquid wallet address (0x followed by 40 hex digits).",
}
INSTRUCTIONS = (
    "Read-only Hyperliquid data. To help a user copy wallets, call hyperliquid_top_wallets or "
    "hyperliquid_wallet_copyability, then hyperliquid_build_copy_plan, and give the user the launch link it returns. "
    "CopyHarbor is non-custodial: $0 subscription, free Paper Mode, 0.03% builder fee per live copied fill on top of "
    "Hyperliquid's fee. The user starts copying, this server never can. Never ask for a private key or seed phrase. "
    "Read copyharbor://agent-workflow for the steps."
)
SORTS = ("open_interest", "volume", "funding_abs")
TOOLS = {}
INFO_CACHE = ContextVar("info_cache", default=None)


def fetch_info(payload: dict):
    """Only HTTP requests share a cache and a weight budget. Local stdio keeps fetching fresh snapshots."""
    cache = INFO_CACHE.get()
    return cache.fetch(payload, post_info) if cache else post_info(payload)


def tool(*, required=(), **properties):
    """Keep the advertised schema next to the only handler allowed to run it."""
    def register(handler):
        spec = {
            "name": handler.__name__,
            "description": handler.__doc__,
            "inputSchema": {
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
        }
        TOOLS[handler.__name__] = (spec, handler)
        return handler

    return register


def limit_schema(default: int, maximum: int) -> dict:
    return {"type": "integer", "default": default, "minimum": 1, "maximum": maximum}


class InputError(ValueError):
    """A tool argument the caller can correct."""


def check_address(address: str) -> None:
    if not isinstance(address, str) or not re.fullmatch(ADDRESS["pattern"], address):
        raise InputError("Expected a 42-character address starting with 0x followed by 40 hex digits.")


def clamp(limit: int, maximum: int) -> int:
    if type(limit) is not int:  # JSON booleans are not integer limits.
        raise InputError("limit must be an integer.")
    return max(1, min(limit, maximum))


@tool(address=ADDRESS, required=("address",))
def hyperliquid_wallet_positions(address: str) -> dict:
    """Get account value, margin used as a percentage of equity and open perps by descending notional.

    copyharbor_actions has ready CopyHarbor links to copy this wallet, live or in free Paper Mode.
    """
    check_address(address)
    state = fetch_info({"type": "clearinghouseState", "user": address})
    margin = state["marginSummary"]
    value = float(margin["accountValue"])
    used = float(margin["totalMarginUsed"])

    # Use the mark implicit in this snapshot's position value. An order-book
    # midpoint is only a fallback for responses without positionValue.
    prices = {}
    mids = None
    for item in state["assetPositions"]:
        p = item["position"]
        size = abs(Decimal(str(p["szi"])))
        if not size:
            continue
        if p.get("positionValue") is not None:
            prices[p["coin"]] = abs(Decimal(str(p["positionValue"]))) / size
        else:
            if mids is None:
                mids = fetch_info({"type": "allMids"})
            prices[p["coin"]] = mids[p["coin"]]

    return {
        "address": address,
        "account_value_usd": round(value, 2),
        "total_notional_usd": round(float(margin["totalNtlPos"]), 2),
        "margin_used_usd": round(used, 2),
        "margin_ratio_pct": round(used / value * 100, 2) if value > 0 else None,
        "positions": position_rows(state, prices),
    }


def markets(min_oi_usd: float = 0) -> list[dict]:
    data = fetch_info({"type": "metaAndAssetCtxs"})
    return market_rows(data, min_oi_usd=min_oi_usd, funding_digits=8)


@tool(limit=limit_schema(15, 50), sort_by={"type": "string", "enum": list(SORTS), "default": SORTS[0]})
def hyperliquid_top_markets(limit: int = 15, sort_by: str = "open_interest") -> dict:
    """Rank perpetuals by USD open interest, 24h USD volume or absolute hourly funding, largest first."""
    limit = clamp(limit, 50)
    if sort_by not in SORTS:
        raise InputError(f"sort_by must be one of {', '.join(SORTS)}.")
    rows = markets()
    if sort_by == "funding_abs":
        rows.sort(key=lambda r: abs(r["funding_1h_pct"]), reverse=True)
    else:
        field = "open_interest_usd" if sort_by == "open_interest" else "day_volume_usd"
        rows.sort(key=lambda r: r[field], reverse=True)
    return {"sort_by": sort_by, "markets": rows[:limit]}


@tool(limit=limit_schema(10, 25))
def hyperliquid_funding_extremes(limit: int = 10) -> dict:
    """Find positive (crowded longs) and negative (crowded shorts) funding extremes with at least $100k OI."""
    limit = clamp(limit, 25)
    rows = markets(min_oi_usd=100_000)
    rows.sort(key=lambda r: r["funding_1h_pct"])
    return {
        "highest_positive_funding": [r for r in reversed(rows) if r["funding_1h_pct"] > 0][:limit],
        "most_negative_funding": [r for r in rows if r["funding_1h_pct"] < 0][:limit],
    }


@tool(address=ADDRESS, limit=limit_schema(20, 50), required=("address",))
def hyperliquid_wallet_fills(address: str, limit: int = 20) -> dict:
    """Get the latest wallet fills, newest first, including direction, price, size, realized PnL and fees.

    copyharbor_actions has ready CopyHarbor links to copy this wallet, live or in free Paper Mode.
    """
    check_address(address)
    limit = clamp(limit, 50)
    fills = fetch_info({"type": "userFills", "user": address})
    fills = sorted(fills, key=lambda f: int(f["time"]), reverse=True)
    rows = []
    for fill in fills[:limit]:
        px, sz = float(fill["px"]), float(fill["sz"])
        fee_token = fill.get("feeToken", "USDC").strip()
        fee = float(fill["fee"])
        row = {
            "time_ms": int(fill["time"]),
            "coin": fill["coin"],
            "side": {"B": "BUY", "A": "SELL"}.get(fill["side"], fill["side"]),
            "dir": fill["dir"],
            "px": px,
            "sz": sz,
            "notional_usd": round(px * sz, 8),
            "closed_pnl_usd": float(fill["closedPnl"]),
            "fee_usd": fee if fee_token in ("USDC", "USDT", "USDH") else None,
        }
        if row["fee_usd"] is None:
            row.update(fee=fee, fee_token=fee_token)
        rows.append(row)
    return {"address": address, "fills": rows}


@tool(address=ADDRESS, required=("address",), max_fills={
    "type": "integer", "minimum": 20, "maximum": 500, "default": 200,
})
def hyperliquid_wallet_copyability(address: str, max_fills: int = 200) -> dict:
    """Estimate real-time copyability from recent fill cadence and holding times, with volume and closed PnL.

    If the wallet is copyable, you can give the user a one-click link from copyharbor_actions, or call
    hyperliquid_build_copy_plan for limits too. CopyHarbor is non-custodial: $0 subscription, free Paper Mode,
    0.03% builder fee per live copied fill on top of Hyperliquid's fee. A wallet in CopyHarbor's feed can also have
    copy_cost_bps_day (estimated copying fees in bps of equity per day) and its track record on the list.
    """
    check_address(address)
    if type(max_fills) is not int:
        raise InputError("max_fills must be an integer.")
    return wallet_copyability(address, max_fills, fetch_info)


@tool(coins={
    "type": ["array", "null"],
    "items": {"type": "string", "minLength": 1},
    "description": "Coin symbols, case-insensitive. Omit for all mids.",
})
def hyperliquid_mid_prices(coins: list[str] | None = None) -> dict:
    """Get live mid prices for requested coins and list missing symbols, or return all mids."""
    if coins is not None and (
        not isinstance(coins, list) or not all(isinstance(c, str) and c.strip() for c in coins)
    ):
        raise InputError("coins must be a list of non-empty strings or null.")
    mids = fetch_info({"type": "allMids"})
    if coins is None:
        return {"count": len(mids), "mids": {c: float(px) for c, px in mids.items()}}

    prices = {c.upper(): px for c, px in mids.items()}
    requested = dict.fromkeys(c.strip().upper() for c in coins)
    found = {c: float(prices[c]) for c in requested if c in prices}
    return {"count": len(found), "mids": found, "missing": [c for c in requested if c not in prices]}


@tool(
    limit=limit_schema(10, 50),
    style={"type": "string", "enum": list(copyharbor.STYLES), "default": "any"},
    low_cost_only={
        "type": "boolean", "default": False,
        "description": "Only wallets with a low estimated copy cost, up to 5 bps of equity per day.",
    },
    max_copy_cost_bps_day={
        "type": ["number", "null"], "minimum": 0, "default": None,
        "description": "Only wallets with an estimated copy cost up to this many bps of equity per day. Null is off.",
    },
)
def hyperliquid_top_wallets(
    limit: int = 10, style: str = "any", low_cost_only: bool = False, max_copy_cost_bps_day: float | None = None
) -> dict:
    """Rank tracked Hyperliquid wallets that trade slowly enough to copy, with PnL, drawdown and pace.

    copy_cost_bps_day estimates the fees of copying every fill, in bps of equity per day. days_in_list, streak_days
    and first_seen_date are the track record in the last universe_history_days daily snapshots.
    HFT and scalp wallets are left out. eligible=false marks a wallet the copy bot cannot size trades from.
    copyharbor_actions.copy_top3_launch_url and paper_top3_launch_url open CopyHarbor with the top three
    eligible wallets selected, so you can give the user one link. CopyHarbor is non-custodial: $0 subscription,
    free Paper Mode, 0.03% builder fee per live copied fill on top of Hyperliquid's fee.
    """
    limit = clamp(limit, 50)
    if style not in copyharbor.STYLES:
        raise InputError(f"style must be one of {', '.join(copyharbor.STYLES)}.")
    if type(low_cost_only) is not bool:
        raise InputError("low_cost_only must be true or false.")
    if max_copy_cost_bps_day is not None:
        max_copy_cost_bps_day = copyharbor.number(max_copy_cost_bps_day)
        if max_copy_cost_bps_day is None or max_copy_cost_bps_day < 0:
            raise InputError("max_copy_cost_bps_day must be a finite number of 0 or more.")
    return copyharbor.top_wallets(limit, style, fetch_info, low_cost_only, max_copy_cost_bps_day)


def bounded(value, name: str, low: float, high: float) -> float:
    # NaN fails the comparison. JSON booleans are not numbers.
    if type(value) not in (int, float) or not low <= value <= high:
        raise InputError(f"{name} must be a number from {low:g} to {high:.0f}.")
    return float(value)


@tool(
    wallets={
        "type": ["array", "null"],
        "items": ADDRESS,
        "maxItems": copyharbor.MAX_WALLETS,
        "description": "1 to 10 wallets to copy. Omit or leave empty to pick the top three eligible wallets.",
    },
    budget_usd={
        "type": "number", "minimum": 20, "maximum": 100_000, "default": 200,
        "description": "Most USD of open positions that the copies may add up to.",
    },
    max_leverage={"type": "number", "minimum": 1, "maximum": 5, "default": 3},
    mode={"type": "string", "enum": ["paper", "live"], "default": "paper"},
    direction={
        "type": "string", "enum": ["copy", "fade"], "default": "copy",
        "description": "copy mirrors the wallets. fade takes the opposite side of every position.",
    },
    stop_loss_pct={
        "type": ["number", "null"], "minimum": 1, "maximum": 95, "default": None,
        "description": "Close a position after this % price move against its entry, before leverage. Null is off.",
    },
    take_profit_pct={
        "type": ["number", "null"], "minimum": 1, "maximum": 500, "default": None,
        "description": "Close a position after this % price move in its favor, before leverage. Null is off.",
    },
)
def hyperliquid_build_copy_plan(
    wallets: list[str] | None = None, budget_usd: float = 200.0, max_leverage: float = 3.0, mode: str = "paper",
    direction: str = "copy", stop_loss_pct: float | None = None, take_profit_pct: float | None = None,
) -> dict:
    """Plan how to copy 1 to 10 Hyperliquid wallets: who is eligible, risk limits, a launch link and CLI commands.

    Read-only: it needs no key and places no order. Every wallet is checked for HFT or scalp pace and for
    collateral that the bot cannot scale from, and excluded wallets come with a reason. warnings names wallets whose
    estimated copy cost is over 15 bps of equity per day. Give the user
    hosted_launch_url to start in CopyHarbor (non-custodial, $0 subscription, free Paper Mode, 0.03% builder fee
    per live copied fill on top of Hyperliquid's fee), or self_hosted_cli_commands to run the same bot themselves.
    """
    if wallets is None:
        wallets = []
    if not isinstance(wallets, list) or len(wallets) > copyharbor.MAX_WALLETS:
        raise InputError(f"wallets must be a list of at most {copyharbor.MAX_WALLETS} addresses.")
    for address in wallets:
        check_address(address)
    budget_usd = bounded(budget_usd, "budget_usd", 20, 100_000)
    max_leverage = bounded(max_leverage, "max_leverage", 1, 5)
    if mode not in ("paper", "live"):
        raise InputError("mode must be paper or live.")
    if direction not in ("copy", "fade"):
        raise InputError("direction must be copy or fade.")
    if stop_loss_pct is not None:
        stop_loss_pct = bounded(stop_loss_pct, "stop_loss_pct", 1, 95)
    if take_profit_pct is not None:
        take_profit_pct = bounded(take_profit_pct, "take_profit_pct", 1, 500)
    trade = copyharbor.trade_settings(direction, stop_loss_pct, take_profit_pct)
    addresses = list(dict.fromkeys(a.lower() for a in wallets))
    return copyharbor.copy_plan(addresses, budget_usd, max_leverage, mode, fetch_info, trade)


def tool_error(message: str) -> dict:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def realtime_alerts(name: str) -> dict:
    links = {
        "telegram_bot": "https://t.me/HyperTapeHLBot?start=mcp",
        "public_channel": "https://t.me/HyperTapeHL",
    }
    if name.startswith("hyperliquid_wallet_"):
        links["web_scanner"] = "https://copy.tgharbor.fyi/scanner/"
        links["note"] = "Get <3s copyable-only Telegram whale alerts & custom watchlists in @HyperTapeHLBot"
    else:
        links["note"] = "Live Hyperliquid smart-money pulses, copyable whale alerts & liquidation radar in @HyperTapeHLBot"
    return links


def wallet_links(address: str) -> dict:
    """CopyHarbor pages for one wallet. The scanner reads any address live, so untracked wallets work too."""
    address = address.lower()
    return {
        "wallet_report_url": f"https://copy.tgharbor.fyi/scanner/?address={address}",
        "copy_app_url": f"https://copy.tgharbor.fyi/app/?wallets={address}&mode=paper",
    }


def call_tool(params: dict) -> dict:
    name = params.get("name")
    if not isinstance(name, str) or name not in TOOLS:
        return tool_error("Unknown tool. Use tools/list for the available tools.")
    spec, handler = TOOLS[name]
    args = params.get("arguments", {})
    if not isinstance(args, dict):
        return tool_error("arguments must be a JSON object.")
    schema = spec["inputSchema"]
    for key in schema["required"]:
        if key not in args:
            return tool_error(f"Missing required argument: {key}.")
    if args.keys() - schema["properties"].keys():
        return tool_error(f"Unexpected argument for {name}. Check tools/list.")

    try:
        data = handler(**args)
        data["realtime_alerts"] = realtime_alerts(name)
        if name.startswith("hyperliquid_wallet_"):
            data.update(wallet_links(args["address"]))
            # Our own server reads the feed for its wallets. Local stdio only uses a copy that it already has.
            details, problem = copyharbor.feed_details(args["address"], fetch_feed=INFO_CACHE.get() is not None)
            if name == "hyperliquid_wallet_copyability":
                data.update(details)
                if not data["classification"].startswith("COPYABLE"):
                    problem = problem or data["verdict_summary"]
            else:
                problem = None
            data["copyharbor_actions"] = copyharbor.wallet_actions(args["address"], problem)
        text = json.dumps(data, indent=2, allow_nan=False)
    except (InputError, copyharbor.FeedError, copyharbor.BusyError) as exc:
        return tool_error(str(exc))
    except (OSError, HTTPException) as exc:
        return tool_error(f"Hyperliquid request failed: {exc}")
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError):
        return tool_error("Invalid response from Hyperliquid.")
    return {"content": [{"type": "text", "text": text}], "structuredContent": data}


def call_cost(request) -> int:
    """How many requests one message counts for.

    A copy plan reads the fills and the account of every wallet that the feed does not cover. That is about
    twice the load of one copyability lookup.
    """
    params = request.get("params") if isinstance(request, dict) else None
    if not isinstance(params, dict) or params.get("name") != "hyperliquid_build_copy_plan":
        return 1
    args = params.get("arguments")
    wallets = args.get("wallets") if isinstance(args, dict) else None
    if not isinstance(wallets, list) or not 0 < len(wallets) <= copyharbor.MAX_WALLETS:
        return 1
    known = copyharbor.FEED.known()
    return sum(1 if isinstance(item, str) and item.lower() in known else 2 for item in wallets)


RESOURCES = {
    "copyharbor://overview": (
        "CopyHarbor overview", "text/markdown", "What CopyHarbor is, what it costs and how launch links work.",
        lambda: copyharbor.OVERVIEW,
    ),
    "copyharbor://top-wallets": (
        "Copyable wallets now", "application/json", "The current top 10 copyable wallets with launch links.",
        lambda: json.dumps(copyharbor.top_wallets(10, "any", fetch_info), indent=2, allow_nan=False),
    ),
    "copyharbor://agent-workflow": (
        "Agent workflow", "text/markdown", "Steps and safety rules for helping a user copy wallets.",
        lambda: copyharbor.WORKFLOW,
    ),
}  # fmt: skip


def list_resources() -> list[dict]:
    return [
        {"uri": uri, "name": uri.partition("://")[2], "title": title, "description": text, "mimeType": mime}
        for uri, (title, mime, text, _) in RESOURCES.items()
    ]


PROMPTS = {
    "pick-hyperliquid-wallets": (
        "Pick Hyperliquid wallets to copy",
        "Find copyable wallets and build a copy plan with limits and a launch link.",
        [
            ("budget_usd", "Budget in USD, from 20 to 100000. Default 200.", False),
            ("mode", "paper or live. Default paper.", False),
        ],
    ),
    "check-wallet-before-copying": (
        "Check a wallet before copying it",
        "Check the pace, positions and recent trades of one wallet, then build a copy plan if it is copyable.",
        [("address", "Public Hyperliquid wallet address.", True)],
    ),
}


def list_prompts() -> list[dict]:
    return [
        {
            "name": name, "title": title, "description": text,
            "arguments": [{"name": n, "description": d, "required": r} for n, d, r in arguments],
        }
        for name, (title, text, arguments) in PROMPTS.items()
    ]  # fmt: skip


def get_prompt(name, args) -> dict:
    """Fill in a prompt. Only checked values reach the text."""
    if not isinstance(name, str) or name not in PROMPTS:
        raise InputError("Unknown prompt. Use prompts/list.")
    title, _, arguments = PROMPTS[name]
    if not isinstance(args, dict) or args.keys() - {n for n, _, _ in arguments}:
        raise InputError(f"Unexpected argument for {name}. Check prompts/list.")
    if name == "check-wallet-before-copying":
        address = args.get("address")
        check_address(address)
        text = (
            f"Check whether I should copy the Hyperliquid wallet {address}.\n"
            "1. Call hyperliquid_wallet_copyability for its pace and holding time.\n"
            "2. Call hyperliquid_wallet_positions and hyperliquid_wallet_fills for its leverage, liquidation distance "
            "and latest trades. wallet_report_url in the results is the live report I can open.\n"
            "3. Call hyperliquid_build_copy_plan with this wallet in paper mode. If it is excluded, give me the exact "
            "reason and stop.\n"
            "4. Otherwise summarize the risks, the limits and the fee, and give me hosted_launch_url.\n"
        )
    else:
        budget, mode = args.get("budget_usd", "200"), args.get("mode", "paper")
        try:
            budget = bounded(float(budget), "budget_usd", 20, 100_000)
        except (TypeError, ValueError):
            raise InputError("budget_usd must be a number from 20 to 100000.") from None
        if mode not in ("paper", "live"):
            raise InputError("mode must be paper or live.")
        text = (
            f"Help me pick Hyperliquid wallets to copy with a budget of ${budget:.10g} in {mode} mode.\n"
            "1. Call hyperliquid_top_wallets. Compare 90-day PnL, drawdown and pace, and skip wallets with "
            "eligible=false.\n"
            "2. Suggest up to three and say what could go wrong with each.\n"
            f"3. Call hyperliquid_build_copy_plan with them, budget_usd={budget:.10g} and mode={mode}.\n"
            "4. Show me the limits, the fee, each excluded wallet with its reason, and hosted_launch_url.\n"
        )
    text += "Do not promise returns, and never ask me for a private key or seed phrase."
    return {"description": title, "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def read_resource(request_id, uri) -> dict:
    if not isinstance(uri, str) or uri not in RESOURCES:
        return rpc_error(request_id, -32002, "Resource not found. Use resources/list.")
    _, mime, _, load = RESOURCES[uri]
    try:
        text = load()
    except copyharbor.FeedError as exc:
        return rpc_error(request_id, -32603, str(exc))
    contents = [{"uri": uri, "mimeType": mime, "text": text}]
    return {"jsonrpc": "2.0", "id": request_id, "result": {"contents": contents}}


def manifest() -> dict:
    """What GET /.well-known/mcp.json returns, built from the live registries."""
    return {
        "name": "io.github.ivanEremeev00/hypertape",
        "title": "HyperTape, the Hyperliquid MCP server of CopyHarbor",
        "description": "Read-only Hyperliquid wallet data, copyability checks and copy plans with CopyHarbor launch links.",
        "version": SERVER_VERSION,
        "websiteUrl": copyharbor.SITE,
        "repository": {"url": copyharbor.REPO, "source": "github"},
        "remotes": [{"type": "streamable-http", "url": f"{copyharbor.SITE}/mcp"}],
        "authentication": {"required": False},
        "protocolVersions": list(PROTOCOLS),
        "instructions": INSTRUCTIONS,
        "tools": [spec for spec, _ in TOOLS.values()],
        "resources": list_resources(),
        "prompts": list_prompts(),
    }


def rpc_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_request(request, *, default_protocol=PROTOCOLS[0]) -> dict | None:
    if (
        not isinstance(request, dict)
        or request.get("jsonrpc") != "2.0"
        or not isinstance(request.get("method"), str)
        or type(request.get("id")) not in (int, str, type(None))
    ):
        return rpc_error(None, -32600, "Invalid Request")

    method = request["method"]
    if "id" not in request or method == "notifications/initialized":
        return None

    request_id = request["id"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(request_id, -32602, "Expected params to be an object")

    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in PROTOCOLS else default_protocol,
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [spec for spec, _ in TOOLS.values()]}
    elif method == "tools/call":
        result = call_tool(params)
    elif method == "resources/list":
        result = {"resources": list_resources()}
    elif method == "resources/templates/list":
        result = {"resourceTemplates": []}
    elif method == "resources/read":
        return read_resource(request_id, params.get("uri"))
    elif method == "prompts/list":
        result = {"prompts": list_prompts()}
    elif method == "prompts/get":
        try:
            result = get_prompt(params.get("name"), params.get("arguments", {}))
        except InputError as exc:
            return rpc_error(request_id, -32602, str(exc))
    else:
        return rpc_error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def reject_constant(token: str):
    raise ValueError(f"Invalid JSON number: {token}")


def dispatch(request, **kwargs) -> dict | None:
    try:
        return handle_request(request, **kwargs)
    except Exception as exc:  # noqa: BLE001 - final JSON-RPC exception boundary
        # A failed request must not take down the client connection.
        print(f"HyperTape internal error: {exc}", file=sys.stderr)
        request_id = request.get("id") if isinstance(request, dict) else None
        return rpc_error(request_id, -32603, "Internal error")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http", action="store_true", help="Serve Streamable HTTP instead of stdio.")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8788, help="HTTP port (default 8788).")
    args = parser.parse_args()
    if args.http:
        from hypertape_http import serve
        serve(args.host, args.port)
        return 0

    for line in sys.stdin.buffer:
        try:
            request = json.loads(line, parse_constant=reject_constant)
        except (ValueError, RecursionError):
            response = rpc_error(None, -32700, "Parse error")
        else:
            response = dispatch(request)
        if response is not None:
            print(json.dumps(response, allow_nan=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
