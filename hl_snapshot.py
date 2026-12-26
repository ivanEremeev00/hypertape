#!/usr/bin/env python3
"""Zero-dependency Hyperliquid wallet & market radar CLI.

Usage:
    python3 hl_snapshot.py 0x6fadc31ce2fd163b1aeecbd43ef1293e5150430d
    python3 hl_snapshot.py 0x6fadc31ce2fd163b1aeecbd43ef1293e5150430d --json
    python3 hl_snapshot.py 0x6fadc31ce2fd163b1aeecbd43ef1293e5150430d --copyability
    python3 hl_snapshot.py markets [--limit 15] [--json]

For 24/7 real-time alerts across 70+ PnL-scored Hyperliquid smart-money wallets,
liquidation magnets, and custom watchlists in Telegram:
    Bot:     https://t.me/HyperTapeHLBot
    Channel: https://t.me/HyperTapeHL
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request

INFO_URL = "https://api.hyperliquid.xyz/info"


def post_info(payload: dict):
    req = urllib.request.Request(
        INFO_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "hypertape-cli/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fmt_usd(val: float) -> str:
    sign = "-" if val < 0 else ""
    av = abs(val)
    if av >= 1_000_000_000:
        return f"{sign}${av / 1_000_000_000:.2f}B"
    if av >= 1_000_000:
        return f"{sign}${av / 1_000_000:.2f}M"
    if av >= 1_000:
        return f"{sign}${av / 1_000:.1f}K"
    return f"{sign}${av:.2f}"


def position_rows(state: dict, prices: dict) -> list[dict]:
    """Value open positions at the supplied prices, largest notional first."""
    parsed = []
    for item in state.get("assetPositions", []):
        p = item.get("position", {})
        szi = float(p.get("szi", 0) or 0)
        if szi == 0:
            continue
        coin = p.get("coin", "?")
        side = "LONG" if szi > 0 else "SHORT"
        entry = float(p.get("entryPx", 0) or 0)
        mark = float(prices.get(coin, entry) or entry)
        notional = abs(szi) * mark
        upnl = float(p.get("unrealizedPnl", 0) or 0)
        lev = p.get("leverage", {})
        lev_val = float(lev.get("value", 0) or 0) if isinstance(lev, dict) else 0.0
        liq_raw = p.get("liquidationPx")
        liq_px = float(liq_raw) if liq_raw else None
        dist_pct = (abs(mark - liq_px) / mark * 100.0) if (liq_px and mark > 0) else None
        parsed.append(
            {
                "coin": coin,
                "side": side,
                "size": szi,
                "notional_usd": round(notional, 2),
                "entry_px": entry,
                "mark_px": mark,
                "liquidation_px": liq_px,
                "liq_distance_pct": round(dist_pct, 2) if dist_pct is not None else None,
                "leverage": lev_val,
                "unrealized_pnl_usd": round(upnl, 2),
            }
        )

    parsed.sort(key=lambda r: r["notional_usd"], reverse=True)
    return parsed


def inspect_wallet(addr: str, as_json: bool) -> int:
    state = post_info({"type": "clearinghouseState", "user": addr})
    mids = post_info({"type": "allMids"})

    margin = state.get("marginSummary", {})
    account_val = float(margin.get("accountValue", 0) or 0)
    total_ntl = float(margin.get("totalNtlPos", 0) or 0)
    margin_used = float(margin.get("totalMarginUsed", 0) or 0)
    parsed = position_rows(state, mids)

    if as_json:
        print(
            json.dumps(
                {
                    "address": addr,
                    "account_value_usd": round(account_val, 2),
                    "total_notional_usd": round(total_ntl, 2),
                    "margin_used_usd": round(margin_used, 2),
                    "positions": parsed,
                },
                indent=2,
            )
        )
        return 0

    print(f"Hyperliquid Wallet: {addr}")
    print(f"Account Value:      {fmt_usd(account_val)} | Total Position Notional: {fmt_usd(total_ntl)}")
    print("-" * 92)
    if not parsed:
        print("No open perpetual positions.")
    else:
        print(f"{'COIN':<10} {'SIDE':<6} {'LEV':>5} {'NOTIONAL':>12} {'ENTRY':>12} {'MARK':>12} {'LIQ DIST':>10} {'UPNL':>12}")
        print("-" * 92)
        for r in parsed:
            liq_str = f"{r['liq_distance_pct']:.1f}%" if r["liq_distance_pct"] is not None else "n/a"
            lev_str = f"{r['leverage']:.0f}x" if r["leverage"] else "-"
            print(
                f"{r['coin']:<10} {r['side']:<6} {lev_str:>5} {fmt_usd(r['notional_usd']):>12} "
                f"${r['entry_px']:>11,.2f} ${r['mark_px']:>11,.2f} {liq_str:>10} {fmt_usd(r['unrealized_pnl_usd']):>12}"
            )
    print("-" * 92)
    print("24/7 Smart Money Radar & Instant Telegram Alerts -> https://t.me/HyperTapeHLBot")
    return 0


def inspect_copyability(addr: str, max_fills: int, as_json: bool) -> int:
    # Keep the original snapshot commands runnable from this file alone.
    from copyability import wallet_copyability

    data = wallet_copyability(addr, max_fills, post_info)
    if as_json:
        print(json.dumps(data, indent=2, allow_nan=False))
        return 0
    hold = data["estimated_hold_minutes"]
    wins = data["win_rate_pct"]
    score = f"{data['copyability_score']}/100" if data["fills_analyzed"] >= 3 else "n/a"
    print(f"{data['classification']} ({score}) — {addr}")
    print(data["verdict_summary"])
    print(f"Fills analyzed: {data['fills_analyzed']} | Fills/day: {data['fills_per_day']}")
    print(f"Estimated hold: {hold} min" if hold is not None else "Estimated hold: n/a")
    print(f"Win rate: {wins}%" if wins is not None else "Win rate: n/a")
    print(data["next_step"])
    return 0


def fmt_px(val: float) -> str:
    if val >= 1000:
        return f"${val:,.2f}"
    if val >= 1:
        return f"${val:,.4f}"
    return f"${val:,.6f}"


def market_rows(data: list, *, min_oi_usd: float = 0, funding_digits: int = 5) -> list[dict]:
    """Pair perp metadata and contexts by index, filtering before rounding."""
    universe = data[0].get("universe", [])
    ctxs = data[1]

    rows = []
    for meta, ctx in zip(universe, ctxs):
        coin = meta.get("name", "?")
        mark = float(ctx.get("markPx") or 0)
        oi_coins = float(ctx.get("openInterest") or 0)
        oi_usd = oi_coins * mark
        if min_oi_usd and oi_usd < min_oi_usd:
            continue
        vol_usd = float(ctx.get("dayNtlVlm") or 0)
        funding_1h = float(ctx.get("funding") or 0)
        funding_apr = funding_1h * 24.0 * 365.0 * 100.0
        rows.append(
            {
                "coin": coin,
                "mark_px": mark,
                "open_interest_usd": round(oi_usd, 2),
                "day_volume_usd": round(vol_usd, 2),
                "funding_1h_pct": round(funding_1h * 100.0, funding_digits),
                "funding_apr_pct": round(funding_apr, 2),
            }
        )

    return rows


def inspect_markets(limit: int, as_json: bool) -> int:
    rows = market_rows(post_info({"type": "metaAndAssetCtxs"}))
    rows.sort(key=lambda r: r["open_interest_usd"], reverse=True)
    top = rows[: max(1, limit)]

    if as_json:
        print(json.dumps({"markets": top}, indent=2))
        return 0

    print(f"Hyperliquid Top {len(top)} Perpetuals by Open Interest")
    print("-" * 82)
    print(f"{'COIN':<10} {'MARK':>13} {'OPEN INT':>14} {'24H VOL':>14} {'1H FUND':>11} {'APR':>10}")
    print("-" * 82)
    for r in top:
        print(
            f"{r['coin']:<10} {fmt_px(r['mark_px']):>13} {fmt_usd(r['open_interest_usd']):>14} "
            f"{fmt_usd(r['day_volume_usd']):>14} {r['funding_1h_pct']:>+10.4f}% {r['funding_apr_pct']:>+9.1f}%"
        )
    print("-" * 82)
    print("24/7 Smart Money Radar & Instant Telegram Alerts -> https://t.me/HyperTapeHLBot")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Zero-dependency Hyperliquid wallet & market snapshot CLI (by HyperTape)."
    )
    parser.add_argument(
        "target",
        help="Hyperliquid 0x wallet address (42 chars) or 'markets' for top perp OI & funding.",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    parser.add_argument("--limit", type=int, default=15, help="Rows to show in 'markets' mode.")
    parser.add_argument("--copyability", action="store_true", help="Estimate wallet copyability from recent fills.")
    parser.add_argument("--max-fills", type=int, help="Sample for --copyability (default 200, clamped to 20–500).")
    args = parser.parse_args()

    target = args.target.strip()
    if args.copyability:
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", target):
            parser.error("--copyability requires a public 0x wallet address with 40 hex digits.")
        return inspect_copyability(target, 200 if args.max_fills is None else args.max_fills, args.json)
    if args.max_fills is not None:
        parser.error("--max-fills requires --copyability.")
    if target.lower() == "markets":
        return inspect_markets(args.limit, args.json)
    if target.startswith("0x") and len(target) == 42:
        return inspect_wallet(target, args.json)

    print("Error: pass 'markets' or a 42-char 0x Hyperliquid address.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
