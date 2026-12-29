# Hyperliquid Copy Trading Bot & MCP Server (HyperTape / CopyHarbor)

CopyHarbor ([copy.tgharbor.fyi](https://copy.tgharbor.fyi/)) is a non-custodial Hyperliquid copy-trading app with a free leaderboard of copyable wallets; its open-source engine is HyperTape (`hypertape-copy`), and its only fee is 0.03% per copied fill.

[![CI](https://github.com/ivanEremeev00/hypertape/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ivanEremeev00/hypertape/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-0e7a56)](https://github.com/ivanEremeev00/hypertape/blob/main/LICENSE)
[![Release](https://img.shields.io/github/v/release/ivanEremeev00/hypertape?color=0e7a56)](https://github.com/ivanEremeev00/hypertape/releases)
[![Security policy](https://img.shields.io/badge/security-policy-0e7a56)](https://github.com/ivanEremeev00/hypertape/blob/main/SECURITY.md)
[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-ivaneremeev00-hypertape-8d2ad3a2/badge.svg)](https://www.tensorblock.co/mcp/servers/github-ivaneremeev00-hypertape-8d2ad3a2)

**Copy Hyperliquid wallets while your funds stay in your own account.** [CopyHarbor](https://copy.tgharbor.fyi/) lists wallets that trade slowly enough to follow. Its open-source engine, `hypertape-copy`, copies their trades with an agent key that cannot withdraw. Use the hosted CopyHarbor app, where our server creates and stores that key, or run the engine on your own computer and keep the key there.

This repository holds the two open-source parts of CopyHarbor: the self-hosted engine `hypertape-copy` and the read-only Hyperliquid MCP server `io.github.ivanEremeev00/hypertape`. The hosted app was called HyperTape until December 2026. The repository, packages, MCP server and Telegram accounts keep that name, and the MCP endpoint, JSON feed and connect page stay at `hypertape.tgharbor.fyi`.

> **Fee and risk.** Live copying costs a 0.03% builder fee per fill, on top of Hyperliquid's fee, when a trade opens and when it closes. The fee applies while your wallet's approval is active. Opening new positions requires that approval, and you can set it back to 0% at any time. Reduce-only exits can still run without it, and then carry no builder fee. Paper trading, the leaderboard, scanner, alerts, JSON feed and MCP tools are free. Copy trading can lose money, and a price gap can cause losses beyond your daily loss limit. This is not financial advice.

## Start copying

### Option 1: CopyHarbor, the hosted web app (fastest setup)

**[Open CopyHarbor → copy.tgharbor.fyi/app/](https://copy.tgharbor.fyi/app/)**

1. Pick Swing or Intraday wallets from the [live leaderboard](https://copy.tgharbor.fyi/).
2. Connect a browser wallet and sign in. The sign-in signature (EIP-191) moves no funds, but it opens a session that controls your bot.
3. Choose a mode:
   - **Paper Mode** starts in one click. It uses live prices, simulates trades and fees, and sends no real orders.
   - **Live Mode** needs two EIP-712 signatures. `ApproveAgent` lets a key trade for 90 days, with no permission to withdraw or transfer. `ApproveBuilderFee` allows the 0.03% fee.

Your wallet signs the sign-in and these approvals. After that, our server signs the orders with the stored agent key. **A signed-in session can change settings, resume an approved live bot and request closes without a new wallet signature**, so sign out on shared devices.

The dashboard shows equity, exposure, today's PnL and copied positions.

| Control | Effect |
| --- | --- |
| Pause | Stops the bot. Open positions stay open, and the bot does not manage them until you resume. |
| Close All Positions | Stops the bot first, then tries to close the positions it tracks with reduce-only immediate-or-cancel orders. These can fill partly or fail, and the bot does not manage what remains. Check your positions and open orders on Hyperliquid afterwards. |
| Reconcile | Checks orders and fills against Hyperliquid again when the state is unclear. |
| Revoke 0.03% Fee | Sets the fee approval to 0% with one signature. The bot then opens nothing new but can still close. This does not remove the agent. To do that, first check that nothing is left open, then remove `copyharbor` on [Hyperliquid's API page](https://app.hyperliquid.xyz/API). If you approved an agent before the rename, remove `hypertape-cloud` too. |

CopyHarbor runs the `hypertape-copy` engine from this repository on our server. **The server creates the agent key and stores it encrypted.** That key cannot withdraw, but it can lose money by trading. To hold the key yourself, use Option 2.

### Option 2: Self-hosted CLI (`hypertape-copy`)

The bot and its agent key stay on your own Linux or macOS computer. It starts in dry-run. The builder fee is the same as in the app.

1. [Verify the code in 30 seconds](#verify-before-you-run-30-seconds), before you install anything.
2. [Start in dry-run](#start-in-dry-run-5-minutes). The [setup page](https://copy.tgharbor.fyi/cli/) can write the commands and limits for you.
3. [Go live](#go-live) when you are ready.

[SECURITY.md](https://github.com/ivanEremeev00/hypertape/blob/main/SECURITY.md) covers what the self-hosted bot can do to your account and links to [a live mainnet test](https://github.com/ivanEremeev00/hypertape/blob/main/SECURITY.md#a-live-test-you-can-look-up) that you can check on-chain.

**More:** [Wallet reports](https://copy.tgharbor.fyi/wallets/) · [Market reports](https://copy.tgharbor.fyi/markets/) · [Scanner](https://copy.tgharbor.fyi/scanner/) · [Guides](https://copy.tgharbor.fyi/guides/) · [MCP server](#mcp-server-for-ai-agents-claude-cursor-windsurf-vs-code) · [Telegram channel](https://t.me/HyperTapeHL) · [Telegram bot](https://t.me/HyperTapeHLBot)

---

## Verify before you run (30 seconds)

These checks are for the self-hosted bot. Clone the repository and run them before you install it. They need no wallet and no key.

```bash
git clone https://github.com/ivanEremeev00/hypertape && cd hypertape

grep -oE 'https?://[^/"]+' uv.lock | sort | uniq -c          # where packages come from: PyPI only
grep -rInoE '(https?|wss?)://[^/" ,]+' src/hypertape_copy     # every host the bot can name
python3 scripts/verify_supply_chain.py                       # hidden code, hosts, imports, connect page
```

Read [`verify_supply_chain.py`](https://github.com/ivanEremeev00/hypertape/blob/main/scripts/verify_supply_chain.py) before you run it. It is a single file that uses only Python's standard library. It also runs [on every change](https://github.com/ivanEremeev00/hypertape/actions/workflows/ci.yml), together with the tests. [SECURITY.md](https://github.com/ivanEremeev00/hypertape/blob/main/SECURITY.md) explains what the self-hosted bot can and cannot do with your account, and links to a live test trade that you can look up on-chain.

New to this? Read [how to audit a copy-trading bot](https://copy.tgharbor.fyi/guides/audit-hyperliquid-copy-trading-bot/) and [why many top wallets can't be copied](https://copy.tgharbor.fyi/guides/why-top-hyperliquid-wallets-cant-be-copied/).

---

## Live Visual Cards

### 1. Smart Money Pulse (Net Positioning & 1H Flow)
![HyperTape Smart Money Pulse](https://raw.githubusercontent.com/ivanEremeev00/hypertape/main/assets/pulse.png)

### 2. Whale Alert (Position Open / Flip / Close + 90D Wallet PnL)
![HyperTape Whale Alert](https://raw.githubusercontent.com/ivanEremeev00/hypertape/main/assets/whale.png)

### 3. Liquidation Radar (±1% / ±2% / ±5% / ±10% Tracked Clusters)
![HyperTape Liquidation Radar](https://raw.githubusercontent.com/ivanEremeev00/hypertape/main/assets/liq.png)

---

## Features

- **Free Public Channel ([@HyperTapeHL](https://t.me/HyperTapeHL)):** Automated Smart Money Pulse snapshots every 4 hours, high-conviction whale moves, and liquidation magnet warnings.
- **Interactive Telegram Bot ([@HyperTapeHLBot](https://t.me/HyperTapeHLBot)):**
  - `/pulse` — Instant Smart Money Net Long vs Net Short PNG snapshot
  - `/liq BTC` — Liquidation cluster radar for any tracked Hyperliquid perp
  - `/top` — Top-performing tracked smart wallets by 30d/90d PnL
  - `/copybot` — How the self-hosted copy bot works and what it costs
  - `/wallet <0x...>` — Instant position, leverage & liquidation breakdown for any Hyperliquid address
  - `/watch <0x...>` — Custom real-time wallet watchlist (up to 25 wallets)
  - `/alerts` — Custom USD notional & coin filters (`$25k` / `$100k` / `$250k` / `$500k`)
  - Everything in the Telegram bot is free, including alerts and the 25-wallet watchlist. There is no trial and no paid plan.

---

## Self-hosted copy-trading bot (`hypertape-copy`)

This section covers the self-hosted bot. For the hosted version, [open CopyHarbor](https://copy.tgharbor.fyi/app/).

`hypertape-copy` runs on your own computer and mirrors the position changes of Hyperliquid wallets you choose. It starts in dry-run, uses a key that cannot withdraw, and has hard loss and size limits on by default.

> **Fee: 0.03% builder fee per fill, on top of Hyperliquid's fee.** It goes to `0xA166AB3eA874981B6758D110F7640aDa73974824` and is charged on both the open and the close, whether the trade wins or loses. It applies while your own wallet's approval is active, and you can revoke it at any time. Without the approval the bot opens nothing new, but reduce-only exits still run, without the builder fee. The bot refuses any other builder address or fee in its config.

> **Risk.** Copy trading can lose money, including more than the daily limit if a market gaps. Past performance proves nothing. This is not financial advice.

### Start in dry-run (5 minutes)

You need [uv](https://docs.astral.sh/uv/) and Linux or macOS. With `uv sync --frozen`, the lockfile pins every runtime dependency by hash. The build backend is pinned by version. The Docker image starts the MCP server. It contains the bot's source, but not the extra packages that the bot needs for trading.

```bash
git clone https://github.com/ivanEremeev00/hypertape && cd hypertape
uv sync --frozen --no-dev --extra copy
source .venv/bin/activate

hypertape-copy feed                      # copyable wallets from the public feed
hypertape-copy init --account 0xYOUR_ACCOUNT --follow 0xWALLET_FROM_THE_FEED
hypertape-copy run                       # paper trading on real prices
hypertape-copy status
```

`init` writes `config.toml` and a new **agent key** in `agent.key`, both in `~/.config/hypertape-copy` with mode 600. Live trading refuses either file if other users can access it. An agent can trade for your account but cannot withdraw. Only live commands read the key. Never put your main wallet key in either file: the bot refuses to run with it.

**Use a Hyperliquid account that only this bot trades.** Hyperliquid merges all trades of an account into one position per coin. The bot works out its own share from the fill history and compares size and average entry price, but that is not proof. If you close its position and open one of the same size at the same or nearly the same price before Hyperliquid lists those fills, the bot takes yours for its own and may close it.

Use `--leader 0x…` for a wallet that is not in the feed. The [config builder](https://copy.tgharbor.fyi/cli/) writes these commands and your limits for you, and each top wallet has a [report](https://copy.tgharbor.fyi/wallets/) with its pace and fee cost.

### Go live

1. Open the link printed by `init`, check that the page shows your agent address, and sign both approvals with your own wallet. The [connect page](https://hypertape.tgharbor.fyi/connect.html) ([source](https://github.com/ivanEremeev00/hypertape/blob/main/docs/connect.html)) is static and never asks for a private key.
2. Set `mode = "live"` in the config.
3. Run `hypertape-copy run --live`. Both the setting and the flag are required.

Agent approvals expire. The bot warns 14, 7 and 1 days before. To renew, stop the bot, run `hypertape-copy init --rotate-agent` and approve the new agent. Rotation writes the new key to a new file and leaves the old one alone.

**Renew before the approval ends.** A key whose approval expired, was removed or was repeated is retired for good and signs nothing more, exits included. Until a new agent runs, open positions are yours to manage by hand. The connect page refuses an agent that Hyperliquid lists or that was approved in the same browser before. It cannot know every removed agent, so always create a new one. Approving a new agent replaces the old one, so use one bot per account.

### Stop

| Command | Effect |
| --- | --- |
| `hypertape-copy kill` | Stops every bot of this user, cancels open bot orders and reads them again to confirm. It exits with an error if anything is unresolved, if the trading history is missing, or if an open order carries a bot ID that is not in this bot's records. The bot never cancels such an order. **Positions stay open.** Creating `~/.local/state/hypertape-copy/KILL` also stops a running bot. |
| `hypertape-copy flatten --confirm` | Tries to close every bot-owned position with reduce-only immediate-or-cancel orders, which can fill partly or fail. Check on Hyperliquid that nothing is left. Without `--confirm` it only lists them. Stop the bot first. In live mode this needs no `--live` flag and no fee approval. |
| `hypertape-copy resume` | Clears the kill switch and any halt. `--release COIN` also hands that coin's position over to you. `--accept-lost-history` continues after the trading history was lost. |

Stopping the bot in any other way also leaves positions open, and nothing manages them until the next run.

### Limits

Every order passes one check in [`risk.py`](https://github.com/ivanEremeev00/hypertape/blob/main/src/hypertape_copy/risk.py), in dry-run too.

| Setting | Default | |
| --- | --- | --- |
| `max_order_usd` | 100 | per opening order |
| `max_coin_usd` | 300 | bot exposure per coin |
| `max_total_usd` | 500 | bot exposure in total |
| `max_leverage` | 3 | account notional divided by equity, your manual positions included. A breach while the bot has a position halts it |
| `max_daily_loss_usd` | 50 | UTC day, includes unrealized PnL, fees and funding, survives restarts |
| `max_orders_per_min` | 10 | leverage updates count too, and two are reserved for exits |
| `max_slippage_bps` | 50 | 0.5% from the mid price |

Exits may be larger than `max_order_usd`, because they only reduce a bot-owned position. When the daily loss limit is reached, or exposure rises above a cap, new entries stop and exits continue until you run `resume`. A daily loss halt stays until the next UTC day unless you raise the limit. The bot fills caps to 90%, so small price moves do not trigger the halt.

### Copy or fade, stop-loss and take-profit

These settings go at the top of `config.toml`, before `[limits]`. `init` also takes them as `--direction`, `--stop-loss-pct` and `--take-profit-pct`.

| Setting | Default | |
| --- | --- | --- |
| `direction` | `"copy"` | `"fade"` takes the opposite side: a leader's long becomes your short. All limits apply in the same way. Fading loses when the leader wins |
| `stop_loss_pct` | off | 1 to 95. Closes a position when the price moves this many percent against its average entry |
| `take_profit_pct` | off | 1 to 500. The same for a move in your favor |

Both percentages are price moves, not returns on margin: at 3x leverage, a 5% stop costs about 15% of the margin. The bot compares the mark price on every pass, about every 15 seconds while it runs. For a live account it comes with the positions. If Hyperliquid gives no mark price, it uses the mid price, and closes only if two checks in a row reach the stop. It places no stop order on Hyperliquid, so **a stopped bot has no stop-loss**, and a gap can close worse than the set value.

A stop closes only the bot's own share of a position, reduce-only. **That side of the coin then stays closed while the leaders still hold it**, also after a restart. New entries are possible again once they are flat or on the other side. `flatten` and a change of the leaders or the direction also clear the block, and then only later leader changes are traded. `hypertape-copy status` lists active blocks, as `triggered_exits` with `--json`.

If you change `direction`, the next run closes the copied positions and trades only new leader changes in the new direction. Version 1.4.0 upgrades the trading history on first use, and older versions then refuse to open it.

### How it copies

- **First start.** If the account already holds positions at the first live start, the bot cannot know who opened them. It opens nothing until you run `hypertape-copy resume --accept-lost-history`, then starts on the next UTC day. An empty account starts at once.
- **Sizing.** A leader position worth 10% of the leader's equity becomes 10% of yours, before limits. Several leaders share your equity equally. Leader equity counts perps value, or USDC in unified accounts. Other spot tokens and vaults are ignored, which can make a leader look smaller and your copy larger, up to your limits. If your equity falls before an entry is filled, the rest of that entry shrinks with it. Fills are tracked per leader, so when one leader exits, only its own part closes.
- **Only new changes.** Positions a leader already holds at start are skipped, and so are trades opened while the bot was offline. If a leader closes a copied position while the bot is offline, the bot closes its part on the next start.
- **Your own trades.** The bot works out its share of each position from the account's fills. It does not enter a coin where you have a position or an open order, and it plans to close no more than its own share. If its size or average entry price does not match the fill history, the bot leaves that coin alone and halts after two minutes. If you close a copied position by hand, it is not reopened.
- **Missing data means hold.** If a leader cannot be read, is stale or shows zero equity, its copied positions stay as they are. The same applies to data older than what the bot already used. No order is sent on account data older than 6 seconds, by your clock and by Hyperliquid's, or on leader data older than 60 seconds. Keep your clock in sync. Portfolio margin accounts are not supported.
- **Unknown orders.** If a reply is lost, the bot opens nothing new until order status, fills and position agree. It never resends blindly.
- **One history per account.** Trades, PnL and halts live in `~/.local/state/hypertape-copy`. If that history is deleted or restored from a backup, new entries stop, and positions it no longer knows count as yours. Check the account, then run `hypertape-copy resume --accept-lost-history`. Entries start again on the next UTC day.
- **Funding.** After each full hour, new entries wait until the funding of everything the bot held at that moment is booked, so the daily loss is never understated. A payment that is not listed yet keeps them waiting, however small. If it is unclear how much of a payment belongs to the bot, the worst case counts. Exits do not wait.
- **Feed wallets.** A wallet in `feed_leaders` that loses its Swing or Intraday badge gets no new entries. Exits continue. The feed only validates wallets. It cannot start trades or change limits.
- **Orders.** Entries set isolated margin and send immediate-or-cancel limit orders. Orders under Hyperliquid's $10 minimum wait until the difference is large enough.

Not covered: spot, HIP-3 markets, sub-accounts, vaults and portfolio margin. Paper trading estimates funding from public rates.

### JSON output for scripts and AI agents

Add `--json` to any command. It then prints one JSON object to stdout and keeps logs on stderr. It changes no check, limit or confirmation, and no command ever prompts.

```bash
hypertape-copy schema                    # every command, flag, setting and safety rule
hypertape-copy status --json             # {"ok": true, "command": "status", "data": {...}}
hypertape-copy run --once --json         # one dry-run pass
```

An error looks like `{"ok": false, "command": "...", "error_code": "...", "message": "...", "next_step": "..."}`. Exit codes are 0 for success, 1 for an error, and 2 for bad usage or `flatten` without `--confirm`. `run` without `--once` prints its object when it stops.

Agents can start with [AGENTS.md](https://github.com/ivanEremeev00/hypertape/blob/main/AGENTS.md) or install the skill in [skills/copyharbor/SKILL.md](https://github.com/ivanEremeev00/hypertape/blob/main/skills/copyharbor/SKILL.md).

There is no telemetry. The bot contacts Hyperliquid and, with `feed_leaders` or `hypertape-copy feed`, the wallet feed.

---

## MCP Server for AI Agents (Claude, Cursor, Windsurf, VS Code)

Ask your agent *“How long does this wallet hold positions, and how quickly would I have to react to its trades?”* Include a public wallet address.

**HyperTape MCP v1.4.2** supports remote Streamable HTTP and local stdio. Both offer eight read-only tools without API keys or wallet connections. They query Hyperliquid’s public [`/info` endpoint](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint) and never sign transactions, place orders or touch funds. Wallet lookups send only the public address and query type. `hyperliquid_top_wallets` and `hyperliquid_build_copy_plan` also download CopyHarbor's public wallet lists. They send no address to CopyHarbor.

The [Official MCP Registry](https://registry.modelcontextprotocol.io/?q=io.github.ivanEremeev00%2Fhypertape) ID is `io.github.ivanEremeev00/hypertape`. See [llms.txt](https://copy.tgharbor.fyi/llms.txt) for a concise guide to the tools, scoring rules and free Telegram alerts.

### Remote MCP with zero install

Use `https://hypertape.tgharbor.fyi/mcp` as a Streamable HTTP server. The [connection panel](https://copy.tgharbor.fyi/mcp/) has one-click URL and config copying for Claude Code, Cursor and Windsurf. Remote requests pass through our server. For direct queries to Hyperliquid, use local stdio or the [browser scanner](https://copy.tgharbor.fyi/scanner/).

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
| `hyperliquid_top_wallets` | `limit=10` (1–50), `style="any"` (`swing`, `intraday`), `low_cost_only=false`, optional `max_copy_cost_bps_day` (0 or more) | Ranked copyable wallets with PnL, drawdown, pace, estimated copy cost, track record and eligibility, and one link that opens the top three eligible wallets in CopyHarbor |
| `hyperliquid_build_copy_plan` | `wallets` (up to 10, or none to pick three), `budget_usd=200` (20–100,000), `max_leverage=3` (1–5), `mode="paper"` (`live`), `direction="copy"` (`fade`), optional `stop_loss_pct` (1–95) and `take_profit_pct` (1–500) | Eligible and excluded wallets with reasons, copy cost per wallet and on average, warnings, recommended limits, a launch link, `hypertape-copy` commands and the fee. It places no order |
| `hyperliquid_top_markets` | `limit=15` (1–50), `sort_by="open_interest"` | Perps ranked by `open_interest`, `volume` (24h) or `funding_abs` |
| `hyperliquid_funding_extremes` | `limit=10` (1–25 per side) | Highest positive and most negative hourly funding among markets with at least $100,000 in open interest |
| `hyperliquid_wallet_fills` | `address`, `limit=20` (1–50) | Latest trades first, with side, direction, price, size, notional, closed PnL and fees |
| `hyperliquid_mid_prices` | Optional `coins` such as `["btc", "ETH"]` | Requested mids and missing symbols, or all mids and a count when omitted |

Every successful MCP result includes `realtime_alerts` with links to [@HyperTapeHLBot](https://t.me/HyperTapeHLBot?start=mcp) and [@HyperTapeHL](https://t.me/HyperTapeHL). Wallet results also link to the web scanner and include `wallet_report_url` (a live scanner report for that wallet) and `copy_app_url` (the CopyHarbor app with that wallet selected in paper mode). `copyharbor_actions` holds `copy_launch_url`, `paper_launch_url` and `wallet_markdown_url`, plus a `warning` when the wallet is not recommended to copy.

The server also has three resources (`copyharbor://overview`, `copyharbor://top-wallets`, `copyharbor://agent-workflow`) and two prompts (`pick-hyperliquid-wallets`, `check-wallet-before-copying`).

Wallets in CopyHarbor's feed also have these fields. A field is `null` when the feed does not have it.

- `copy_cost_bps_day` estimates the fees of copying every fill, in basis points of equity per day: `turnover_30d × 7.5 / 30`, from Hyperliquid's 4.5 bps taker fee plus the 3 bps builder fee. `copy_cost_tier` is `low` up to 5, `moderate` up to 15 and `high` above. `low_cost_only=true` keeps the low tier.
- `days_in_list`, `streak_days` and `first_seen_date` are the wallet's track record in our daily snapshots, 61 days as of 29 December 2026. `universe_history_days` has the current number. A streak counts consecutive snapshots, and a wallet first seen on the oldest one may have been listed earlier.

`hyperliquid_wallet_copyability` includes them on the remote server. Local stdio adds them only after another tool has loaded the feed.

A copy plan excludes wallets that trade too fast, have no capital (`NO_CAPITAL`), use portfolio margin, or hold under $1,000 of USDC equity. A wallet that cannot be read is excluded as `CHECK_FAILED`. Wallets in the feed use its filter, and all others are scored from their latest 200 fills.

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

Merge **one** of these entries into your client's MCP configuration (`claude_desktop_config.json` for Claude Desktop or `.cursor/mcp.json` for Cursor). Restart the client and check that it lists eight HyperTape tools.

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

From a checkout, use Python 3.10+ in a virtual environment. Installing the package adds `hypertape-mcp` and `hypertape-cli`. Both commands use only the standard library at runtime. Run the offline test suite with `uv run --frozen pytest`.

```bash
python3 -m pip install .
hypertape-mcp --http --host 127.0.0.1 --port 8788
```

The Docker image runs as a non-root user and defaults to stdio. Choose one transport after building.

```bash
docker build -t hypertape-mcp:1.4.2 .
docker run --rm -i hypertape-mcp:1.4.2
docker run --rm -p 127.0.0.1:8788:8788 hypertape-mcp:1.4.2 --http --host 0.0.0.0
```

Check `curl http://127.0.0.1:8788/healthz` and point your MCP client to `http://127.0.0.1:8788/mcp`. The [Streamable HTTP transport](https://modelcontextprotocol.io/specification/2025-03-26/basic/transports) returns JSON for POST requests, 202 for notifications and 405 for GET on `/mcp`. Sessions are optional. `GET /.well-known/mcp.json`, also at `/mcp/manifest.json`, describes the server and all its tools. Both paths and `/healthz` also answer HEAD.

The HTTP server caps JSON bodies at 64 KiB, limits each IP to 60 calls in a rolling minute (a copy plan counts one per listed wallet in the feed and two per other wallet), and shares upstream results for 15 seconds. The upstream timeout is 12 seconds. All clients together may use 80 of the 1,200 request weight that Hyperliquid allows an IP address each minute. `HYPERTAPE_MCP_MAX_WEIGHT_PER_MIN` changes that. The server reserves the most a request can weigh and frees the rest when the answer has fewer fills. A fill history can weigh 120, more than the default cap, so it is requested only when nothing else counted in the last minute. Checking one wallet outside the feed can weigh 144, so with the default cap a wallet with more than about 700 recent fills can come back as `CHECK_FAILED`. Set the cap to 144 or more to check every wallet. Above the cap, a tool returns a busy error with the seconds to wait, and a copy plan excludes the wallet as `CHECK_FAILED`. Cached answers and local stdio do not count. Browser origins are restricted to `https://copy.tgharbor.fyi`, `https://hypertape.tgharbor.fyi` and loopback. Keep the listener private behind a trusted TLS proxy that strips or overwrites incoming `CF-Connecting-IP` and `X-Forwarded-For` headers before forwarding requests.

## Custom Hyperliquid Bots & MCP Servers

HyperTape and CopyHarbor are built by [TG Harbor](https://tgharbor.fyi/), which also takes fixed-scope custom engineering projects from $800. You get a fixed price before work starts. A first version takes from a few days to two weeks, and you get the full source code.

- [Hyperliquid trading and execution bots](https://tgharbor.fyi/services/hyperliquid-trading-bots/): alert and signal bots from $800 (3–5 days), trading and copy bots from $1,500 (5–10 days).
- [MCP servers and AI-agent integrations](https://tgharbor.fyi/services/mcp-server-development/): from $1,500 (5–10 days).
- [Telegram bots and Mini Apps](https://tgharbor.fyi/services/telegram-bots-mini-apps/): from $800 (3–5 days).

Contact: [project form](https://tgharbor.fyi/#contact), [@ivanzhaks](https://t.me/ivanzhaks) on Telegram, or main@tgharbor.fyi.

---

[MIT License](https://github.com/ivanEremeev00/hypertape/blob/main/LICENSE) · [Live web scanner](https://copy.tgharbor.fyi/scanner/) · [@HyperTapeHLBot](https://t.me/HyperTapeHLBot) · [@HyperTapeHL](https://t.me/HyperTapeHL)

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

Select a live example wallet or enter a public address in the [wallet and market scanner](https://copy.tgharbor.fyi/scanner/). It fetches positions and recent fills directly from Hyperliquid in parallel. The badge shows the same copyability tier and score as the MCP tool, plus fills/day, estimated hold time and win rate for up to 200 fills. Open [@HyperTapeHLBot](https://t.me/HyperTapeHLBot?start=web) for copyability-filtered alerts.

No external packages required — uses Python's standard library against Hyperliquid's public read-only `/info` API. Licensed under the [MIT License](https://github.com/ivanEremeev00/hypertape/blob/main/LICENSE).

For continuous 24/7 smart-money tracking, PnL-scored leaderboards, and instant Telegram alerts without maintaining your own server, open **[@HyperTapeHLBot](https://t.me/HyperTapeHLBot)** or join **[@HyperTapeHL](https://t.me/HyperTapeHL)**.

---

*Disclaimer: Public on-chain analytics only. Not financial advice.*
