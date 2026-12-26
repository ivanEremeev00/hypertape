# HyperTape — Hyperliquid Smart Money & Liquidation Radar

[![Open Telegram Bot](https://img.shields.io/badge/Telegram%20Bot-@HyperTapeHLBot-00E599?style=for-the-badge&logo=telegram&logoColor=white)](https://t.me/HyperTapeHLBot)
[![Join Free Channel](https://img.shields.io/badge/Free%20Channel-@HyperTapeHL-1E293B?style=for-the-badge&logo=telegram&logoColor=white)](https://t.me/HyperTapeHL)
[![Live Landing Page](https://img.shields.io/badge/Web-hypertape.tgharbor.fyi-0F172A?style=for-the-badge)](https://hypertape.tgharbor.fyi/)
[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-ivaneremeev00-hypertape-8d2ad3a2/badge.svg)](https://www.tensorblock.co/mcp/servers/github-ivaneremeev00-hypertape-8d2ad3a2)

Track **70+ PnL-scored Hyperliquid smart-money wallets**, real-time whale position flips, net smart-money positioning across 70+ perps, and liquidation magnet clusters — straight inside Telegram with zero wallet connection required.

[Connect an AI agent](#mcp-server-for-ai-agents-claude-cursor-windsurf-vs-code) · [Check wallet copyability](https://hypertape.tgharbor.fyi/#scanner)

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

Ask your agent *“How long does this wallet hold positions, and how quickly would I have to react to its trades?”* Include a public wallet address.

**HyperTape MCP v1.2.1** supports remote Streamable HTTP and local stdio. Both offer six read-only tools without API keys or wallet connections. They query Hyperliquid’s public [`/info` endpoint](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint) and never sign transactions, place orders or touch funds. Wallet lookups send only the public address and query type.

The [Official MCP Registry](https://registry.modelcontextprotocol.io/?q=io.github.ivanEremeev00%2Fhypertape) ID is `io.github.ivanEremeev00/hypertape`. See [llms.txt](https://hypertape.tgharbor.fyi/llms.txt) for a concise guide to the tools, scoring rules and Telegram plans.

### Remote MCP with zero install

Use `https://hypertape.tgharbor.fyi/mcp` as a Streamable HTTP server. The [connection panel](https://hypertape.tgharbor.fyi/#mcp) has one-click URL and config copying for Claude Code, Cursor and Windsurf. Remote requests pass through HyperTape. For direct queries to Hyperliquid, use local stdio or the [browser scanner](https://hypertape.tgharbor.fyi/#scanner).

For [Claude Code](https://code.claude.com/docs/en/mcp), run

```bash
claude mcp add --transport http hypertape https://hypertape.tgharbor.fyi/mcp
```

For [Cursor](https://cursor.com/docs/context/mcp), merge this into `.cursor/mcp.json`. For [Windsurf](https://docs.devin.ai/windsurf/plugins/cascade/mcp), use `serverUrl` in place of `url` in your MCP config.

```json
{
  "mcpServers": {
    "hypertape": { "url": "https://hypertape.tgharbor.fyi/mcp" }
  }
}
```

### Available tools

| Tool | Arguments | Returns |
| --- | --- | --- |
| `hyperliquid_wallet_copyability` | `address`, `max_fills=200` (clamped to 20–500) | Score from 0 to 100, tier, verdict, fills/day, median hold, win rate, closed PnL, volume, coin count and open position count |
| `hyperliquid_wallet_positions` | `address` | Account value, margin used, margin as a percentage of equity and open perps sorted by notional |
| `hyperliquid_top_markets` | `limit=15` (1–50), `sort_by="open_interest"` | Perps ranked by `open_interest`, `volume` (24h) or `funding_abs` |
| `hyperliquid_funding_extremes` | `limit=10` (1–25 per side) | Highest positive and most negative hourly funding among markets with at least $100,000 in open interest |
| `hyperliquid_wallet_fills` | `address`, `limit=20` (1–50) | Latest trades first, with side, direction, price, size, notional, closed PnL and fees |
| `hyperliquid_mid_prices` | Optional `coins` such as `["btc", "ETH"]` | Requested mids and missing symbols, or all mids and a count when omitted |

Every successful MCP result includes `realtime_alerts` with links to [@HyperTapeHLBot](https://t.me/HyperTapeHLBot?start=mcp) and [@HyperTapeHL](https://t.me/HyperTapeHL). Wallet results also link to the web scanner.

Use a public `0x` address with 40 hex digits. Funding APR is the current hourly rate multiplied by 8,760, without compounding.

### Reading a copyability score

Higher scores mean more time to react. The score uses cadence and estimated holding time only. It cannot predict execution prices or returns. The first matching row applies.

| Tier | Rule |
| --- | --- |
| `INSUFFICIENT_DATA` | Fewer than three fills. The API returns a placeholder score of 0 and the scanner shows a dash. |
| `HFT_NOISE` | At least 80 fills/day or a median hold under 5 minutes |
| `SCALPER_BORDERLINE` | At least 20 fills/day or a median hold under 30 minutes |
| `COPYABLE_POSITION` | Fewer than 5 fills/day or a median hold of at least 4 hours |
| `COPYABLE_SWING` | Remaining wallets with moderate cadence |

- Fills/day uses the span between the oldest and newest sampled fills with a one-hour minimum. Partial fills count individually, so a single burst can produce a high estimated rate.
- For each coin, the latest observed open or increase pairs with the next reduction or close. A flip closes one side and opens the other. The median hold is `null` without a match.
- Each fill with nonzero `closedPnl` counts once toward the win rate, which is `null` without such fills. Net closed PnL sums those gains and losses before fees and funding. Volume sums absolute price times quantity.

### Local stdio for Claude Desktop, Cursor and Windsurf

Merge **one** of these entries into your client's MCP configuration (`claude_desktop_config.json` for Claude Desktop or `.cursor/mcp.json` for Cursor). Restart the client and check that it lists six HyperTape tools.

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

**From a local checkout** — runs `python3 hypertape_mcp.py` without installation. Replace the path with the absolute path to the script and keep the other Python modules beside it.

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

### Self-host with Python or Docker

From a checkout, use Python 3.10+ in a virtual environment. Installing the package adds `hypertape-mcp` and `hypertape-cli`. Both commands use only the standard library at runtime. Run the offline suite with `python3 -m unittest discover -s tests` or `pytest`.

```bash
python3 -m pip install .
hypertape-mcp --http --host 127.0.0.1 --port 8788
```

The Docker image runs as a non-root user and defaults to stdio. Choose one transport after building.

```bash
docker build -t hypertape-mcp:1.2.1 .
docker run --rm -i hypertape-mcp:1.2.1
docker run --rm -p 127.0.0.1:8788:8788 hypertape-mcp:1.2.1 --http --host 0.0.0.0
```

Check `curl http://127.0.0.1:8788/healthz` and point your MCP client to `http://127.0.0.1:8788/mcp`. The [Streamable HTTP transport](https://modelcontextprotocol.io/specification/2025-03-26/basic/transports) returns JSON for POST requests, 202 for notifications and 405 for GET on `/mcp`. Sessions are optional.

The HTTP server caps JSON bodies at 64 KiB, limits each IP to 60 calls in a rolling minute, and shares upstream results for 15 seconds. The upstream timeout is 12 seconds. Browser origins are restricted to the HyperTape site and loopback. Keep the listener private behind a trusted TLS proxy that strips or overwrites incoming `CF-Connecting-IP` and `X-Forwarded-For` headers before forwarding requests.

[MIT License](LICENSE) · [Live web scanner](https://hypertape.tgharbor.fyi/#scanner) · [@HyperTapeHLBot](https://t.me/HyperTapeHLBot) · [@HyperTapeHL](https://t.me/HyperTapeHL)

---

## Open-Source CLI (`hl_snapshot.py`) & Live Web Inspector

Want a quick zero-dependency terminal lookup for any Hyperliquid address or top perp markets (OI & funding)?

```bash
# Inspect any Hyperliquid wallet (positions, leverage, liquidation distance, uPnL)
python3 hl_snapshot.py 0x6fadc31ce2fd163b1aeecbd43ef1293e5150430d

# Machine-readable JSON output for scripts & AI agents
python3 hl_snapshot.py 0x6fadc31ce2fd163b1aeecbd43ef1293e5150430d --json

# Score the latest 200 fills (requires copyability.py beside the script)
python3 hl_snapshot.py 0x6fadc31ce2fd163b1aeecbd43ef1293e5150430d --copyability --max-fills 200

# Top Hyperliquid perpetuals by Open Interest & annualized funding rate
python3 hl_snapshot.py markets --limit 15
```

Select a live example wallet or enter a public address in the [wallet and market scanner](https://hypertape.tgharbor.fyi/#scanner). It fetches positions and recent fills directly from Hyperliquid in parallel. The badge shows the same copyability tier and score as the MCP tool, plus fills/day, estimated hold time and win rate for up to 200 fills. Open [@HyperTapeHLBot](https://t.me/HyperTapeHLBot?start=web) for copyability-filtered alerts.

No external packages required — uses Python's standard library against Hyperliquid's public read-only `/info` API. Licensed under the [MIT License](LICENSE).

For continuous 24/7 smart-money tracking, PnL-scored leaderboards, and instant Telegram alerts without maintaining your own server, open **[@HyperTapeHLBot](https://t.me/HyperTapeHLBot)** or join **[@HyperTapeHL](https://t.me/HyperTapeHL)**.

---

*Disclaimer: Public on-chain analytics only. Not financial advice.*
