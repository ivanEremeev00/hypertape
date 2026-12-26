# HyperTape — Hyperliquid Smart Money & Liquidation Radar

[![Open Telegram Bot](https://img.shields.io/badge/Telegram%20Bot-@HyperTapeHLBot-00E599?style=for-the-badge&logo=telegram&logoColor=white)](https://t.me/HyperTapeHLBot)
[![Join Free Channel](https://img.shields.io/badge/Free%20Channel-@HyperTapeHL-1E293B?style=for-the-badge&logo=telegram&logoColor=white)](https://t.me/HyperTapeHL)
[![Live Landing Page](https://img.shields.io/badge/Web-HyperTape%20Overview-0F172A?style=for-the-badge)](https://ivaneremeev00.github.io/hypertape/)
[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-ivaneremeev00-hypertape-8d2ad3a2/badge.svg)](https://www.tensorblock.co/mcp/servers/github-ivaneremeev00-hypertape-8d2ad3a2)


Track **70+ PnL-scored Hyperliquid smart-money wallets**, real-time whale position flips, net smart-money positioning across 70+ perps, and liquidation magnet clusters — straight inside Telegram with zero wallet connection required.

[Connect an AI agent](#mcp-server-for-ai-agents-claude-cursor-windsurf-vs-code) · [Open the live scanner](https://ivaneremeev00.github.io/hypertape/#scanner)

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

## MCP Server for AI Agents (Claude, Cursor, Windsurf, VS Code)

Ask your agent *“Which five Hyperliquid perps have the most negative hourly funding, and how much open interest does each have?”*

**HyperTape MCP v1.1.0** runs locally over stdio with Python 3.10+ and the standard library. **Zero API keys. Zero wallet keys.** All five tools are read-only. They query Hyperliquid’s public [`/info` endpoint](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint) and never sign transactions, place orders or touch funds. Wallet lookups send only the public address and query type.

| Tool | Arguments | Returns |
| --- | --- | --- |
| `hyperliquid_wallet_positions` | `address` | Account value, margin used, margin as a percentage of equity and open perps sorted by notional |
| `hyperliquid_top_markets` | `limit=15` (1–50), `sort_by="open_interest"` | Perps ranked by `open_interest`, `volume` (24h) or `funding_abs` |
| `hyperliquid_funding_extremes` | `limit=10` (1–25 per side) | Highest positive and most negative hourly funding among markets with at least $100,000 in open interest |
| `hyperliquid_wallet_fills` | `address`, `limit=20` (1–50) | Latest trades first, with side, direction, price, size, notional, closed PnL and fees |
| `hyperliquid_mid_prices` | Optional `coins` such as `["btc", "ETH"]` | Requested mids and missing symbols, or all mids and a count when omitted |

Use a public `0x` address with 40 hex digits. Funding APR is the current hourly rate multiplied by 8,760, without compounding.

### Claude Desktop, Cursor and Windsurf

Merge **one** of these entries into your client's MCP configuration (`claude_desktop_config.json` for Claude Desktop or `.cursor/mcp.json` for Cursor). Restart the client and check that it lists five HyperTape tools.

**From GitHub with [uv](https://docs.astral.sh/uv/)** — runs `uvx --from git+https://github.com/ivanEremeev00/hypertape hypertape-mcp`.

```json
{
  "mcpServers": {
    "hypertape": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ivanEremeev00/hypertape", "hypertape-mcp"]
    }
  }
}
```

**From a local checkout** — runs `python3 hypertape_mcp.py` without installation. Replace the path with the absolute path to the script and keep `hl_snapshot.py` beside it.

```json
{
  "mcpServers": {
    "hypertape": {
      "command": "python3",
      "args": ["/absolute/path/to/hypertape/hypertape_mcp.py"]
    }
  }
}
```

For [Claude Code](https://code.claude.com/docs/en/mcp), run this from the checkout.

```bash
claude mcp add --transport stdio hypertape -- python3 "$PWD/hypertape_mcp.py"
```

In [VS Code](https://code.visualstudio.com/docs/agent-customization/mcp-servers), add a local **stdio** server named `hypertape` using either command and its arguments above.

For terminal use, `python3 -m pip install .` in a virtual environment installs `hypertape-mcp` and `hypertape-cli`. Run the offline suite with `python3 -m unittest discover -s tests`.

[MIT License](LICENSE) · [Live web scanner](https://ivaneremeev00.github.io/hypertape/#scanner) · [@HyperTapeHLBot](https://t.me/HyperTapeHLBot) · [@HyperTapeHL](https://t.me/HyperTapeHL)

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
