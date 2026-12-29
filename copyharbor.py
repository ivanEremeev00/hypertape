"""CopyHarbor data for the MCP server: launch links, the wallet feed and read-only copy plans.

Standard library only. Nothing here signs, sends an order or reads a key.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as FutureTimeout
from contextvars import copy_context
from datetime import date, datetime, timezone
from http.client import HTTPException
from threading import Lock
from time import monotonic, time

from copyability import analyze_fills

SITE = "https://copy.tgharbor.fyi"
FEED_URL = f"{SITE}/feed/wallets.json"
LEADERS_URL = f"{SITE}/api/leaders"
REPO = "https://github.com/ivanEremeev00/hypertape"
# The copy bot refuses any other builder or fee. A test keeps these equal to hypertape_copy.constants.
BUILDER_ADDRESS = "0xA166AB3eA874981B6758D110F7640aDa73974824"
FEE_PCT = 0.03
TAKER_FEE_BPS = 4.5  # Hyperliquid's own taker fee
# The feed's own limits for the tiers of the estimated copy cost, in bps of equity a day.
LOW_COPY_COST = 5.0
MODERATE_COPY_COST = 15.0

MAX_WALLETS = 10  # the copy bot follows at most ten
MAX_AGE_S = 3600  # the copy bot calls an older feed stale too
MIN_EQUITY_USD = 1000  # MIN_LEADER_EQUITY in the copy bot
MAX_BODY = 5 * 1024 * 1024
PICK = 3
CONFIG = "~/.config/hypertape-copy/config.toml"
STYLES = ("any", "swing", "intraday")
RISK_NOTE = "Copy trading can lose money, and a price gap can exceed the daily loss limit. Past results prove nothing. Not financial advice."
UPSTREAM_ERRORS = (
    OSError, HTTPException, ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError,
    FutureTimeout,  # not an OSError before Python 3.11
)  # fmt: skip


class FeedError(Exception):
    """The public wallet feed is missing, malformed or too old to rely on."""


class BusyError(Exception):
    """The server's own share of Hyperliquid's request limit is used up. Nothing was sent."""


# Links


def trade_settings(direction: str = "copy", stop_loss_pct: float | None = None, take_profit_pct: float | None = None):
    """How to trade the wallets. Percentages keep two decimals, the same in links, commands and results."""
    stops = {"stop_loss_pct": stop_loss_pct, "take_profit_pct": take_profit_pct}
    return {"direction": direction, **{k: None if v is None else round(float(v), 2) for k, v in stops.items()}}


def app_url(addresses: list[str], paper: bool, trade: dict | None = None) -> str:
    """A launch link. Settings at their default are left out: the app reads a missing one as copy or off."""
    trade = trade or trade_settings()
    query = [f"wallets={','.join(a.lower() for a in addresses)}"]
    query += ["mode=paper"] if paper else []
    query += ["direction=fade"] if trade["direction"] == "fade" else []
    query += [f"{key}={trade[name]:g}" for key, name in (("sl", "stop_loss_pct"), ("tp", "take_profit_pct"))
              if trade[name] is not None]  # fmt: skip
    return f"{SITE}/app/?{'&'.join(query)}"


def wallet_actions(address: str, problem: str | None = None, trade: dict | None = None) -> dict:
    """Ready links for one wallet. /w/ reads any address live, a tracked one also has a Markdown report."""
    address = address.lower()
    page = f"wallets/{address}.md" if address in FEED.known() else f"w/{address}"
    return {
        "copy_launch_url": app_url([address], False, trade),
        "paper_launch_url": app_url([address], True, trade),
        "wallet_markdown_url": f"{SITE}/{page}",
        **({"warning": f"Not recommended to copy: {problem}"} if problem else {}),
    }


# Public data


def get_json(url: str, timeout: float = 5):
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "hypertape-mcp"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ValueError("Response is too large")
    return json.loads(raw)


def number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Also rejects NaN, infinity and an integer too large for float arithmetic.
    return value if abs(value) <= sys.float_info.max else None


def count_or_none(value) -> int | None:
    return value if type(value) is int and 0 <= value <= 1_000_000 else None


def date_or_none(value) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def text_or_none(value) -> str | None:
    return value[:300] if isinstance(value, str) and value else None


def is_address(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"0x[0-9a-fA-F]{40}", value) is not None


def copy_cost(row: dict) -> tuple[float | None, str | None]:
    """Estimated fees of mirroring every fill, in bps of equity a day, and its tier.

    An older feed has no such field. The cost then comes from turnover_30d with the feed's own formula and rounding.
    """
    cost = number(row.get("copy_cost_bps_day"))
    if cost is None or cost < 0:
        turnover = number(row.get("turnover_30d"))
        cost = None
        if turnover is not None and turnover >= 0:
            cost = number(turnover * (TAKER_FEE_BPS + FEE_PCT * 100) / 30)
            cost = round(cost, 1) if cost is not None else None
    tier = row.get("copy_cost_tier")
    if tier not in ("low", "moderate", "high"):
        tier = None
        if cost is not None:
            tier = "low" if cost <= LOW_COPY_COST else "moderate" if cost <= MODERATE_COPY_COST else "high"
    return cost, tier


def feed_fields(row: dict) -> dict:
    """Copy cost and track record of a feed row. A field that the feed lacks or garbles is null."""
    cost, tier = copy_cost(row)
    code = row.get("filter_code")
    return {
        "copy_cost_bps_day": cost,
        "copy_cost_tier": tier,
        "days_in_list": count_or_none(row.get("days_in_list")),
        "streak_days": count_or_none(row.get("streak_days")),
        "first_seen_date": date_or_none(row.get("first_seen_date")),
        "filter_code": code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code) else None,
    }


def no_capital(row: dict) -> bool:
    value = number(row.get("av"))
    return row.get("filter_code") == "no_capital" or (value is not None and value <= 0)


def filter_problem(row: dict) -> dict | None:
    """Why the feed does not list this wallet as copyable, or None."""
    if row["copyable"]:
        return None
    reason = text_or_none(row.get("filter_reason"))
    if no_capital(row):
        return exclusion("NO_CAPITAL", reason or "No capital: its account value is zero, negative or unknown.")
    return exclusion("HFT_OR_SCALP", reason or "Trades too fast to copy (HFT or scalp filter).")


def parse_feed(raw) -> dict:
    """Keep the documented fields of well-formed rows, in rank order."""
    if not isinstance(raw, dict) or raw.get("schema_version") != 1 or not isinstance(raw.get("wallets"), list):
        raise ValueError("Unexpected feed format")
    if type(raw.get("data_ts")) is not int:
        raise ValueError("The feed has no data timestamp")
    rows = {}
    for key in ("wallets", "filtered_wallets"):
        for row in raw.get(key) or []:
            if isinstance(row, dict) and is_address(row.get("addr")):
                # A wallet counts as copyable only when the list, the flag and the badge agree.
                copyable = key == "wallets" and row.get("copyable") is not False and row.get("style") in STYLES[1:]
                rows[row["addr"].lower()] = {**row, "copyable": copyable and not no_capital(row)}
    return {"time": raw["data_ts"], "rows": rows, "history_days": count_or_none(raw.get("universe_history_days"))}


def parse_leaders(raw) -> dict:
    """The hosted bot's own answer to whether it can size trades from a wallet."""
    checked = datetime.fromisoformat(raw["updated_at"].replace("Z", "+00:00")).timestamp()
    return {
        "time": checked,
        "rows": {
            row["address"].lower(): {
                "eligible": row["eligible"], "reason": text_or_none(row.get("reason")),
                "equity": number(row.get("equity_usd")),
            }
            for row in raw["leaders"]
            if is_address(row.get("address")) and isinstance(row.get("eligible"), bool)
        },
    }  # fmt: skip


class Source:
    """One public JSON file, kept for two minutes. A failed read is not repeated for 20 seconds."""

    def __init__(self, url: str, parse):
        self.url, self.parse = url, parse
        self.lock = Lock()
        self.data = None
        self.next = 0.0

    def get(self) -> dict | None:
        """The rows, or None when nothing recent enough is available."""
        with self.lock:
            if monotonic() >= self.next:
                try:
                    self.data = self.parse(get_json(self.url))
                    self.next = monotonic() + 120
                except UPSTREAM_ERRORS:
                    self.next = monotonic() + 20  # keep the last good copy until it is too old
        return self.recent()

    def recent(self) -> dict | None:
        """What get() returned last, unless it is too old by now. Never waits for the network."""
        data = self.data
        return data if data and abs(time() - data["time"]) <= MAX_AGE_S else None

    def known(self) -> dict:
        """Rows already in memory. Never waits for the network."""
        data = self.data
        return data["rows"] if data else {}


FEED = Source(FEED_URL, parse_feed)
LEADERS = Source(LEADERS_URL, parse_leaders)


def feed_or_error() -> dict:
    feed = FEED.get()
    if feed is None:
        raise FeedError("The CopyHarbor wallet feed is unavailable or more than an hour old. Try again in a minute.")
    return feed


def feed_details(address: str, fetch_feed: bool) -> tuple[dict, str | None]:
    """Feed fields of a tracked wallet, and why it has no capital to copy. Empty for any other wallet."""
    feed = FEED.get() if fetch_feed else FEED.recent()
    row = feed["rows"].get(address.lower()) if feed else None
    if row is None:
        return {}, None
    problem = filter_problem(row) if no_capital(row) else None
    return feed_fields(row) | {"universe_history_days": feed["history_days"]}, problem and problem["reason"]


# Checks


def exclusion(code: str, reason: str) -> dict:
    return {"reason_code": code, "reason": reason}


def collateral_problem(address: str, verdict: dict | None, fetch) -> dict | None:
    """Why the bot could not size trades from this wallet, or None. Reads equity the way the bot does."""
    if verdict:
        if verdict["eligible"]:
            return None
        reason = verdict["reason"] or "The bot cannot copy it right now."
        if "portfolio" in reason or verdict["equity"] == 0:
            return exclusion("NON_USDC_COLLATERAL", f"No USDC equity that the bot can scale from: {reason}")
        return exclusion("LOW_EQUITY" if "equity" in reason else "NOT_COPYABLE_NOW", reason)

    mode = fetch({"type": "userAbstraction", "user": address})
    if mode == "portfolioMargin":
        return exclusion("NON_USDC_COLLATERAL", "Portfolio margin account. The bot does not support it.")
    if mode not in ("unifiedAccount", "default", "disabled", "dexAbstraction"):
        raise ValueError("Unknown account mode")
    state = fetch({"type": "clearinghouseState", "user": address})
    equity = float(state["marginSummary"]["accountValue"])
    if mode == "unifiedAccount":
        balances = fetch({"type": "spotClearinghouseState", "user": address})["balances"]
        cash = sum(float(b["total"]) for b in balances if b["coin"] == "USDC")
        if cash <= 0:
            return exclusion("NON_USDC_COLLATERAL", "Unified account without USDC, so there is no equity to scale from.")
        equity = max(cash, cash + sum(float(p["position"]["unrealizedPnl"]) for p in state["assetPositions"]))
    if not equity >= MIN_EQUITY_USD:
        return exclusion("LOW_EQUITY", f"Its equity is under ${MIN_EQUITY_USD:,}, too small to scale from.")
    return None


def pace_warning(rate: float | None) -> list[str]:
    if rate is None or rate < 20:
        return []
    score = " The copyability score rates this pace as HFT_NOISE." if rate >= 80 else ""
    return [f"About {rate:g} fills per day.{score} Delayed entries are riskier and fees add up. Try paper mode first."]


def costly(item: dict) -> bool:
    cost = item.get("copy_cost_bps_day")
    return cost is not None and cost > MODERATE_COPY_COST


def cost_warning(item: dict) -> list[str]:
    if not costly(item):
        return []
    return [f"High estimated copy cost: about {item['copy_cost_bps_day']:g} bps of equity per day in fees."]


def assess(address: str, row: dict | None, verdict: dict | None, fetch) -> dict:
    """One wallet: eligible, or excluded with an exact reason. Anything unreadable is excluded, never assumed fine."""
    out = {"address": address, "tracked": row is not None}
    try:
        if row:
            rate = number(row.get("fills_day"))
            out |= {"style": row.get("style"), "rank": number(row.get("rank")), "fills_per_day": rate}
            out |= feed_fields(row)
            if problem := filter_problem(row):
                return out | {"eligible": False} | problem
        else:
            sample = analyze_fills(fetch({"type": "userFills", "user": address}), 200)
            tier, rate = sample["classification"], sample["fills_per_day"]
            out |= {
                "classification": tier, "copyability_score": sample["copyability_score"], "fills_per_day": rate,
                "estimated_hold_minutes": sample["estimated_hold_minutes"],
            }  # fmt: skip
            if not tier.startswith("COPYABLE"):
                code = "TOO_FEW_FILLS" if tier == "INSUFFICIENT_DATA" else "HFT_OR_SCALP"
                return out | {"eligible": False} | exclusion(code, sample["verdict_summary"])
        problem = collateral_problem(address, verdict, fetch)
    except BusyError as error:
        problem = exclusion("CHECK_FAILED", f"Not checked, so it is left out. {error}")
    except UPSTREAM_ERRORS:
        problem = exclusion("CHECK_FAILED", "It could not be checked right now, so it is left out. Try again in a minute.")
    if problem:
        return out | {"eligible": False} | problem
    return out | {"eligible": True, "warnings": pace_warning(rate) + cost_warning(out)}


def assess_all(addresses: list[str], feed: dict | None, fetch) -> list[dict]:
    """Check wallets four at a time, within 25 seconds in total."""
    rows = feed["rows"] if feed else {}
    verdicts = (LEADERS.get() or {"rows": {}})["rows"]
    pool = ThreadPoolExecutor(4)
    try:
        # Each job gets the caller's context, because the HTTP server passes its shared cache that way.
        jobs = [
            pool.submit(copy_context().run, assess, a, rows.get(a), verdicts.get(a), fetch) for a in addresses
        ]
        done, _ = wait(jobs, timeout=25)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    late = exclusion("CHECK_FAILED", "The check took too long, so it is left out. Try again in a minute.")
    return [
        job.result() if job in done else {"address": a, "tracked": a in rows, "eligible": False, **late}
        for a, job in zip(addresses, jobs)
    ]


def ranked(feed: dict, style: str, low_cost_only: bool = False, max_cost: float | None = None) -> list[dict]:
    """Copyable wallets in rank order. A wallet of unknown cost does not pass a cost filter."""
    def fits(row: dict) -> bool:
        cost, tier = copy_cost(row)
        low = tier == "low" or (cost is not None and cost <= LOW_COPY_COST)
        return (low or not low_cost_only) and (max_cost is None or (cost is not None and cost <= max_cost))

    return [row for row in feed["rows"].values() if row["copyable"] and style in ("any", row["style"]) and fits(row)]


def pick_top(rows: list[dict], feed: dict, fetch) -> tuple[list[dict], list[dict]]:
    """The first three wallets in rank order that passed every check, and the ones skipped on the way.

    At most twelve wallets are looked at, so a missing verdict list cannot start a flood of live checks.
    """
    picked, skipped = [], []
    queue = [row["addr"].lower() for row in rows[:12]]
    while queue and len(picked) < PICK:
        batch, queue = queue[:4], queue[4:]
        for item in assess_all(batch, feed, fetch):
            if len(picked) == PICK:
                break
            (picked if item["eligible"] else skipped).append(item)
    return picked, skipped


# Results


def with_actions(item: dict, trade: dict | None = None) -> dict:
    problem = item.get("reason") or item.get("ineligible_reason")
    return item | {"copyharbor_actions": wallet_actions(item["address"], problem, trade)}


def top_wallets(
    limit: int, style: str, fetch, low_cost_only: bool = False, max_copy_cost_bps_day: float | None = None
) -> dict:
    feed = feed_or_error()
    rows = ranked(feed, style, low_cost_only, max_copy_cost_bps_day)
    picked, _ = pick_top(rows, feed, fetch)
    verdicts = (LEADERS.get() or {"rows": {}})["rows"]
    confirmed = {item["address"] for item in picked}
    wallets = []
    for row in rows[:limit]:
        address = row["addr"].lower()
        verdict = verdicts.get(address)
        problem = collateral_problem(address, verdict, fetch) if verdict else None
        drawdown = number(row.get("max_dd"))
        positions = row.get("open_positions")
        wallets.append(with_actions({
            "address": address,
            "rank": number(row.get("rank")),
            "style": row["style"],
            "score": number(row.get("score")),
            "account_value_usd": number(row.get("av")),
            "pnl_30d_usd": number(row.get("pnl_30d")),
            "pnl_90d_usd": number(row.get("pnl_90d")),
            "max_drawdown_pct": round(drawdown * 100, 2) if drawdown is not None else None,
            "fills_per_day": number(row.get("fills_day")),
            "median_hold_minutes": number(row.get("median_hold_min")),
            **feed_fields(row),
            "open_positions_count": len(positions) if isinstance(positions, list) else None,
            "eligible": True if address in confirmed else (problem is None if verdict else None),
            "ineligible_reason": problem["reason"] if problem else None,
        }))  # fmt: skip
    top = [item["address"] for item in picked]
    return {
        "data_time": datetime.fromtimestamp(feed["time"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "style": style,
        "universe_history_days": feed["history_days"],
        "wallets": wallets,
        "eligible_note": "false: the copy bot would open nothing from this wallet now. null: not checked.",
        "copyharbor_actions": {
            "top3_wallets": top,
            "copy_top3_launch_url": app_url(top, paper=False) if top else None,
            "paper_top3_launch_url": app_url(top, paper=True) if top else None,
        },
        "fee_summary": fee_summary(),
        "risk_note": RISK_NOTE,
    }


def fee_summary() -> dict:
    return {
        "builder_fee_pct_per_live_fill": FEE_PCT,
        "charged_on": "Every live copied fill, opens and closes, on top of Hyperliquid's own fee.",
        "builder_address": BUILDER_ADDRESS,
        "subscription_usd": 0,
        "paper_mode": "free",
        "custody": "Non-custodial. A trade-only agent key signs orders. It cannot withdraw or transfer.",
    }


def recommended_limits(budget_usd: float, max_leverage: float) -> dict:
    """Caps that keep total exposure inside the budget. The ratios are CopyHarbor's defaults for $200."""
    total = min(budget_usd, 25_000)  # the hosted app accepts no more
    return {
        # Hyperliquid's minimum order is $10, and the bot fills a cap to 90%.
        "max_order_usd": round(min(max(total * 0.25, 12), 5000), 2),
        "max_coin_usd": round(max(total * 0.6, 12), 2),
        "max_total_usd": round(total, 2),
        "max_leverage": round(max_leverage, 2),
        "max_daily_loss_usd": round(max(total * 0.125, 5), 2),
    }


def cli_commands(wallets: list[dict], limits: dict, budget_usd: float, paper: bool, trade: dict) -> list[str]:
    follow = " ".join(f"{'--follow' if w['tracked'] else '--leader'} {w['address']}" for w in wallets)
    follow += " --direction fade" if trade["direction"] == "fade" else ""
    for name in ("stop_loss_pct", "take_profit_pct"):
        follow += f" --{name.replace('_', '-')} {trade[name]:g}" if trade[name] is not None else ""
    values = limits | ({"dry_run_equity_usd": round(budget_usd, 2)} if paper else {})
    edits = " ".join(f"-e 's/^{name} = [0-9.]*/{name} = {value}/'" for name, value in values.items())
    commands = [
        f"git clone {REPO} && cd hypertape",
        "uv sync --frozen --no-dev --extra copy && source .venv/bin/activate",
        f"hypertape-copy init {'' if paper else '--account 0xYOUR_ACCOUNT '}{follow} --json",
        f"sed -i.bak {edits} {CONFIG}",
    ]
    if paper:
        return [*commands, "hypertape-copy run --once --json", "hypertape-copy run", "hypertape-copy status --json"]
    return [
        *commands,
        "hypertape-copy run --once --json",
        "# The user opens connect_url from the init output and signs both approvals in their own wallet.",
        f'# The user then sets mode = "live" in {CONFIG}. Do not do this for them without a clear yes.',
        "hypertape-copy run --live",
    ]


def copy_plan(
    addresses: list[str], budget_usd: float, max_leverage: float, mode: str, fetch, trade: dict | None = None
) -> dict:
    """Check the wallets, or pick three, and return links, limits and commands. Places nothing."""
    if addresses:
        feed = FEED.get()
        checked = assess_all(addresses, feed, fetch)
        eligible = [item for item in checked if item["eligible"]]
        excluded = [item for item in checked if not item["eligible"]]
    else:
        feed = feed_or_error()
        eligible, excluded = pick_top(ranked(feed, "any"), feed, fetch)
    paper, trade = mode == "paper", trade or trade_settings()
    limits = recommended_limits(budget_usd, max_leverage)
    notes = [
        "max_total_usd caps the total size of open positions, not the margin. The bot sizes each trade from account equity.",
        "The launch link carries wallets, mode, direction and stops. Enter recommended_limits in the app before starting.",
    ]
    if trade["direction"] == "fade":
        notes.append(
            "Fade takes the opposite side of every position. It loses when these wallets win, so their past profits "
            "count against it. The bot also pays fees."
        )
    if trade["stop_loss_pct"] is not None or trade["take_profit_pct"] is not None:
        notes.append(
            "Stop-loss and take-profit are percent price moves from the average entry, before leverage. The bot checks "
            "them on every pass, about every 15 seconds, so a gap can close worse than the set value. That side of the "
            "coin then stays closed until the wallets close or flip."
        )
    if budget_usd > limits["max_total_usd"]:
        notes.append("The hosted app allows at most $25,000 of total exposure, so the limits stop there.")
    if eligible and limits["max_total_usd"] / len(eligible) < 50:
        notes.append("This budget is small for this many wallets. Orders under Hyperliquid's $10 minimum are not copied.")
    costs = [item["copy_cost_bps_day"] for item in eligible if item.get("copy_cost_bps_day") is not None]
    high = [f"{item['address']} (about {item['copy_cost_bps_day']:g})" for item in eligible if costly(item)]
    warnings = []
    if high:
        warnings.append(f"High estimated copy cost, over {MODERATE_COPY_COST:g} bps of equity per day: {', '.join(high)}.")
    links = [item["address"] for item in eligible]
    return {
        "mode": mode,
        **trade,
        "selection": "requested" if addresses else "auto_top3",
        "budget_usd": budget_usd,
        "eligible_wallets": [with_actions(item, trade) for item in eligible],
        "excluded_wallets": [with_actions(item, trade) for item in excluded],
        # Average of the eligible wallets with a known cost. Wallets outside the feed have none.
        "avg_copy_cost_bps_day": number(round(sum(cost / len(costs) for cost in costs), 2)) if costs else None,
        "universe_history_days": feed["history_days"] if feed else None,
        "recommended_limits": limits,
        "warnings": warnings,
        "notes": notes,
        "hosted_launch_url": app_url(links, paper, trade) if links else None,
        "self_hosted_cli_commands": cli_commands(eligible, limits, budget_usd, paper, trade) if links else [],
        "fee_summary": fee_summary(),
        "key_safety": "Never ask for, accept or store the private key or seed phrase of a main wallet.",
        "risk_note": RISK_NOTE,
        "read_only": "This plan placed no order and changed nothing. The user starts copying.",
    }


# Text for resources


OVERVIEW = f"""\
# CopyHarbor overview for AI agents

CopyHarbor ({SITE}) copies Hyperliquid wallets from the user's own account. It is non-custodial: a trade-only
agent key signs orders and cannot withdraw. The engine is open source: {REPO}

## Cost

| Item | Price |
| --- | --- |
| Subscription | $0 |
| Paper Mode, leaderboard, scanner, JSON feed, this MCP server | free |
| Live copied fill | {FEE_PCT}% builder fee to `{BUILDER_ADDRESS}`, on opens and closes, on top of Hyperliquid's own fee |

The user approves the builder fee in their own wallet and can set it back to 0% at any time.

## Launch links

- Paper: `{SITE}/app/?wallets=<addr1>,<addr2>&mode=paper`
- Live setup: `{SITE}/app/?wallets=<addr1>,<addr2>`

Use 1 to {MAX_WALLETS} addresses. Optional settings for each position:

- `&direction=fade` takes the opposite side of the wallets. Without it the app copies them.
- `&sl=8` sets a stop-loss at an 8% price move against the entry, 1 to 95.
- `&tp=20` sets a take-profit at a 20% price move in its favor, 1 to 500.

A link only preselects these. The user signs in, sets limits and starts.

## Hosted or self-hosted

- Hosted app: our server creates the agent key and stores it encrypted.
- `hypertape-copy`: the same engine on the user's computer, which keeps the key. Every command accepts `--json`.

## Data

- Wallet feed: {FEED_URL}
- Recent moves: {SITE}/feed/moves.json
- One wallet, any address: `{SITE}/w/<addr>`

{RISK_NOTE}
"""

WORKFLOW = """\
# Helping a user copy Hyperliquid wallets

1. Ask for the budget and whether they want paper or live. Suggest paper first.
2. Find wallets with `hyperliquid_top_wallets`, or check the user's own choice with `hyperliquid_wallet_copyability`.
   A high profit does not mean that a wallet can be copied. HFT and scalp wallets cannot.
   `copy_cost_bps_day` estimates the fees of copying it. `low_cost_only=true` lists only wallets up to 5 bps a day.
3. Call `hyperliquid_build_copy_plan` with the wallets, `budget_usd`, `max_leverage` and `mode`.
   If the user wants them, add `direction="fade"` (the opposite side), `stop_loss_pct` and `take_profit_pct`.
4. Show the eligible wallets, `warnings`, each excluded wallet with its reason, the limits, the fee and the risk.
5. Give the user `hosted_launch_url`, or `self_hosted_cli_commands` if they want to keep the key on their computer.
6. The user signs in and starts. This server cannot trade, and it never needs a key.

## Rules

- Never ask for, accept or store a main wallet private key or seed phrase. Live copying uses a trade-only agent key.
- Do not switch from paper to live, clear a kill switch or raise a limit without a clear yes from the user.
- State the fee: 0.03% per live copied fill, on top of Hyperliquid's own fee. Paper Mode is free.
- Do not promise returns. Copy trading can lose money.
- `CHECK_FAILED` means unknown, not safe. Try again before you include that wallet.
"""
