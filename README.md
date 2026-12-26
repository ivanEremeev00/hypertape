# HyperTape — Hyperliquid Smart Money & Liquidation Radar

[![Open Telegram Bot](https://img.shields.io/badge/Telegram%20Bot-@HyperTapeHLBot-00E599?style=for-the-badge&logo=telegram&logoColor=white)](https://t.me/HyperTapeHLBot)
[![Join Free Channel](https://img.shields.io/badge/Free%20Channel-@HyperTapeHL-1E293B?style=for-the-badge&logo=telegram&logoColor=white)](https://t.me/HyperTapeHL)
[![Live Landing Page](https://img.shields.io/badge/Web-HyperTape%20Overview-0F172A?style=for-the-badge)](https://ivaneremeev00.github.io/hypertape/)

Track **70+ PnL-scored Hyperliquid smart-money wallets**, real-time whale position flips, net smart-money positioning across 70+ perps, and liquidation magnet clusters — straight inside Telegram with zero wallet connection required.

---

## Live Visual Cards

### 1. Smart Money Pulse (Net Positioning & 1H Flow)
![HyperTape Smart Money Pulse](assets/pulse.png)

### 2. Whale Alert (Position Open / Flip / Close + 90D Wallet PnL)
![HyperTape Whale Alert](assets/whale.png)

### 3. Liquidation Radar (±1% / ±2% / ±5% / ±10% Tracked Clusters)
![HyperTape Liquidation Radar](assets/liq.png)

---

## Features

- **Free Public Channel ([@HyperTapeHL](https://t.me/HyperTapeHL)):** Automated Smart Money Pulse snapshots every 4 hours, high-conviction whale moves, and liquidation magnet warnings.
- **Interactive Telegram Bot ([@HyperTapeHLBot](https://t.me/HyperTapeHLBot)):**
  - `/pulse` — Instant Smart Money Net Long vs Net Short PNG snapshot
  - `/liq BTC` — Liquidation cluster radar for any tracked Hyperliquid perp
  - `/top` — Top-performing tracked smart wallets by 30d/90d PnL
  - `/wallet <0x...>` — Instant position, leverage & liquidation breakdown for any Hyperliquid address
  - `/watch <0x...>` — Custom real-time wallet watchlist (up to 15 wallets in Pro, 50 in Alpha)
  - `/alerts` — Custom USD notional & coin filters (`$25k` / `$100k` / `$250k` / `$500k`)
  - **24-Hour Free Pro Trial** included inside the bot, plus native **Telegram Stars** checkout (no credit card forms, no wallet keys).

---

## Open-Source CLI (`hl_snapshot.py`) & Live Web Inspector

Want a quick zero-dependency terminal lookup for any Hyperliquid address or top perp markets (OI & funding)?

```bash
# Inspect any Hyperliquid wallet (positions, leverage, liquidation distance, uPnL)
python3 hl_snapshot.py 0x6fadc31ce2fd163b1aeecbd43ef1293e5150430d

# Machine-readable JSON output for scripts & AI agents
python3 hl_snapshot.py 0x6fadc31ce2fd163b1aeecbd43ef1293e5150430d --json

# Top Hyperliquid perpetuals by Open Interest & annualized funding rate
python3 hl_snapshot.py markets --limit 15
```

Or try the **browser-based Live Wallet & Market Inspector** directly on [ivaneremeev00.github.io/hypertape/#scanner](https://ivaneremeev00.github.io/hypertape/#scanner) — queries Hyperliquid's public read-only `/info` API with zero wallet connection.

No external packages required — uses Python's standard library against Hyperliquid's public read-only `/info` API. Licensed under the [MIT License](LICENSE).

For continuous 24/7 smart-money tracking, PnL-scored leaderboards, and instant Telegram alerts without maintaining your own server, open **[@HyperTapeHLBot](https://t.me/HyperTapeHLBot)** or join **[@HyperTapeHL](https://t.me/HyperTapeHL)**.

---

*Disclaimer: Public on-chain analytics only. Not financial advice.*
