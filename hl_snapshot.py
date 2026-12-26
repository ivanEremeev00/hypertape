#!/usr/bin/env python3
"""Zero-dependency Hyperliquid wallet position & liquidation distance CLI.

Usage:
    python3 hl_snapshot.py 0x6fadc31ce2fd163b1aeecbd43ef1293e5150430d

For 24/7 real-time alerts across 70+ PnL-scored Hyperliquid smart-money wallets,
liquidation magnets, and custom watchlists in Telegram:
    Bot:     https://t.me/HyperTapeHLBot
    Channel: https://t.me/HyperTapeHL
"""

from __future__ import annotations

import json
import sys
import urllib.request

INFO_URL = "https://api.hyperliquid.xyz/info"


def post_info(payload: dict) -> dict:
    req = urllib.request.Request(
        INFO_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "hypertape-cli/0.1"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fmt_usd(val: float) -> str:
    sign = "-" if val < 0 else ""
    av = abs(val)
    if av >= 1_000_000:
        return f"{sign}${av / 1_000_000:.2f}M"
    if av >= 1_000:
        return f"{sign}${av / 1_000:.1f}K"
    return f"{sign}${av:.2f}"


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].startswith("0x") or len(sys.argv[1]) != 42:
        print("Usage: python3 hl_snapshot.py <0x40-hex-hyperliquid-address>")
        return 1

    addr = sys.argv[1].strip()
    state = post_info({"type": "clearinghouseState", "user": addr})
    mids = post_info({"type": "allMids"})

    margin = state.get("marginSummary", {})
    account_val = float(margin.get("accountValue", 0) or 0)
    total_ntl = float(margin.get("totalNtlPos", 0) or 0)

    print(f"Hyperliquid Wallet: {addr}")
    print(f"Account Value:      {fmt_usd(account_val)} | Total Position Notional: {fmt_usd(total_ntl)}")
    print("-" * 86)

    positions = state.get("assetPositions", [])
    if not positions:
        print("No open perpetual positions.")
    else:
        print(f"{'COIN':<10} {'SIDE':<6} {'NOTIONAL':>12} {'ENTRY':>12} {'MARK':>12} {'LIQ DIST':>10} {'UPNL':>12}")
        print("-" * 86)
        rows = []
        for item in positions:
            p = item.get("position", {})
            szi = float(p.get("szi", 0) or 0)
            if szi == 0:
                continue
            coin = p.get("coin", "?")
            side = "LONG" if szi > 0 else "SHORT"
            entry = float(p.get("entryPx", 0) or 0)
            mark = float(mids.get(coin, entry) or entry)
            notional = abs(szi) * mark
            upnl = float(p.get("unrealizedPnl", 0) or 0)
            liq_raw = p.get("liquidationPx")
            if liq_raw and mark > 0:
                liq = float(liq_raw)
                dist_pct = abs(mark - liq) / mark * 100.0
                liq_str = f"{dist_pct:.1f}%"
            else:
                liq_str = "n/a"
            rows.append((notional, coin, side, entry, mark, liq_str, upnl))
        for notional, coin, side, entry, mark, liq_str, upnl in sorted(rows, reverse=True):
            print(
                f"{coin:<10} {side:<6} {fmt_usd(notional):>12} "
                f"${entry:>11,.2f} ${mark:>11,.2f} {liq_str:>10} {fmt_usd(upnl):>12}"
            )

    print("-" * 86)
    print("24/7 Smart Money Radar & Instant Telegram Alerts -> https://t.me/HyperTapeHLBot")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
