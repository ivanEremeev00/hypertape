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

from copyability import wallet_copyability
from hl_snapshot import market_rows, position_rows, post_info

SERVER_VERSION = "1.3.1"
SERVER_INFO = {"name": "hypertape-mcp", "version": SERVER_VERSION}
PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
ADDRESS = {
    "type": "string",
    "pattern": "^0x[0-9a-fA-F]{40}$",
    "description": "Public Hyperliquid wallet address (0x followed by 40 hex digits).",
}
SORTS = ("open_interest", "volume", "funding_abs")
TOOLS = {}
INFO_CACHE = ContextVar("info_cache", default=None)


def fetch_info(payload: dict):
    """Only HTTP requests share a cache. Local stdio keeps fetching fresh snapshots."""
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
    """Get account value, margin used as a percentage of equity and open perps by descending notional."""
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
    """Get the latest wallet fills, newest first, including direction, price, size, realized PnL and fees."""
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
    """Estimate real-time copyability from recent fill cadence and holding times, with volume and closed PnL."""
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
        text = json.dumps(data, indent=2, allow_nan=False)
    except InputError as exc:
        return tool_error(str(exc))
    except (OSError, HTTPException) as exc:
        return tool_error(f"Hyperliquid request failed: {exc}")
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError):
        return tool_error("Invalid response from Hyperliquid.")
    return {"content": [{"type": "text", "text": text}], "structuredContent": data}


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
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [spec for spec, _ in TOOLS.values()]}
    elif method == "tools/call":
        result = call_tool(params)
    elif method in ("prompts/list", "resources/list"):
        result = {method.split("/")[0]: []}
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
