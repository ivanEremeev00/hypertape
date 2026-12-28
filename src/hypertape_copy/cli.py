"""Command line interface."""

import argparse
import logging
import os
import signal
import sys
import threading
import time
from contextlib import redirect_stdout
from dataclasses import fields
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from . import __version__, state
from .api import CRITICAL, ApiError, InfoClient, http_json, to_decimal
from .config import (
    DEFAULT_CONFIG,
    DIRECTIONS,
    Config,
    ConfigError,
    load_config,
    parse_address,
    parse_config,
    parse_stop,
    permissions_warning,
    read_config,
    render_config,
    with_agent,
    write_private,
)
from .constants import API_URLS, BUILDER_ADDRESS, COPYABLE_STYLES, FEED_URL, WS_URLS
from .engine import Engine, Halted, flatten
from .execution import DryRunExecutor, LiveExecutor
from .feed import Feed, parse_feed
from .journal import Journal, PaperJournal
from .keys import KeyRefused, SignerHistory, load_agent_key, read_private
from .output import REPORT, Text, failure, success
from .preflight import (
    FEE,
    LiveRefused,
    check_approvals,
    disclosure,
    expiry_warning,
    require_builder,
)
from .redact import Secret, redact, setup_logging
from .risk import RiskGate
from .state import AlreadyRunning, State, StateError, file_lock, kill_file

log = logging.getLogger("hypertape_copy")
RISK_NOTE = "You can lose money. Past performance proves nothing. This is not financial advice."
MAX_FAILURES = 10
COMMANDS = ("init", "run", "status", "kill", "resume", "flatten", "feed", "claim-fees", "schema")
ISOLATION = (
    "Use an account that only this bot trades. Hyperliquid merges all trades of an account into one position per coin, "
    "so the bot cannot always tell a trade made by hand from its own, above all at the same or nearly the same price. "
    "In a shared account it may close the wrong one."
)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def say(text: object = "") -> None:
    if REPORT.active:
        if text:
            REPORT.messages.append(redact(text))
        return
    print(redact(text), flush=True)


def trade_settings(config: Config) -> dict:
    return {
        "direction": config.direction, "stop_loss_pct": config.stop_loss_pct,
        "take_profit_pct": config.take_profit_pct,
    }  # fmt: skip


def describe_trading(config: Config) -> str:
    side = "copy, the same side as the wallets" if config.direction == "copy" else "FADE, the opposite side"
    stops = [
        f"{name} {'off' if value is None else f'{sign}{value:f}% price move'}"
        for name, sign, value in (
            ("stop-loss", "-", config.stop_loss_pct), ("take-profit", "+", config.take_profit_pct),
        )
    ]  # fmt: skip
    return f"Direction: {side}. Per position: {', '.join(stops)}"


def banner(config: Config, live: bool) -> None:
    say(
        f"HyperTape Copy {__version__} | {'LIVE TRADING' if live else 'DRY-RUN, no orders are sent'} | {config.network}"
    )
    say(describe_trading(config))
    say(disclosure(config))
    if not live:
        say("Dry-run PnL includes this fee and Hyperliquid's taker fee.")
    else:
        say(ISOLATION)
    say(RISK_NOTE)


def account_name(config: Config, live: bool) -> str:
    return f"{config.network}-live-{config.account_address}" if live else f"{config.network}-dry-run"


def state_path(config: Config, live: bool) -> Path:
    """One fixed place per account, so no setting can start a fresh loss history."""
    return state.DATA_DIR / f"{account_name(config, live)}.sqlite"


def open_state(config: Config, live: bool) -> State:
    return State(state_path(config, live), account_name(config, live))


def load(args) -> Config:
    config = load_config(args.config)
    warning = permissions_warning(args.config)
    if warning:
        log.warning("ALERT: %s", warning)
    return config


def require_live_account(config: Config) -> None:
    if not config.account_address:
        raise LiveRefused("Set account_address in the config to the public address of your trading account")


def require_live(config: Config) -> None:
    require_live_account(config)
    warning = permissions_warning(config.path)
    if warning:
        raise ConfigError(f"Live trading needs a private config. {warning}")


def build(config: Config, db: State, live: bool, exits_only: bool = False) -> Engine:
    """Wire an engine together. Only the live branch reads a key or constructs a signer."""
    info = InfoClient(config.network)
    gate = RiskGate(config.limits, db)
    feed = Feed(config.feed_url)
    if not live:
        return Engine(config, db, gate, DryRunExecutor(config, db, gate), info, PaperJournal(db, info), feed)

    from .signing import Signer

    key, _ = load_agent_key(config)
    with info.priority(CRITICAL):
        approval = check_approvals(config, info, now_ms(), live=True)
    if not approval.builder_ok and not exits_only:
        if not db.owned() and not db.pending():
            require_builder(config, approval)
        log.critical("ALERT: the builder fee approval is missing or unreadable. Starting for exits only")
    executor = LiveExecutor(config, db, gate, info, Signer(key, config.network == "mainnet"))
    executor.valid_until_ms = approval.valid_until_ms
    executor.builder_ok = bool(approval.builder_ok)
    return Engine(
        config, db, gate, executor, info, Journal(db, info, config.account_address), feed,
        approvals=lambda: check_approvals(config, info, now_ms(), live=True),
    )  # fmt: skip


def require_history(config: Config, db: State | None = None) -> None:
    """Without its own records the bot cannot say which orders and positions are its own, or that none are left."""
    if db is None and not state_path(config, True).exists():
        problem = "There is no live trading history for this account on this computer"
    elif db is not None and (db.get("lost") or db.get("lost_open")):
        problem = "Part of the live trading history for this account is missing"
    else:
        return
    raise StateError(
        f"{problem}, so nothing can be confirmed. If the bot ever traded live here, check your account by hand for open "
        "orders and positions. The bot leaves alone what it cannot prove to be its own"
    )


def cmd_init(args) -> int:
    from .signing import address_from_key, generate_key

    key = generate_key()
    agent = address_from_key(key)
    if args.rotate_agent:
        old = load_config(args.config)
        with file_lock(account_name(old, bool(old.account_address))):
            text = read_config(args.config)
            old = parse_config(text, args.config)
            # A new file, never the configured one: that path may hold a key that is still needed elsewhere.
            key_file = args.config.parent / f"agent-{agent[2:10]}.key"
            text = with_agent(text, args.config, agent, key_file)
            write_private(key_file, key.reveal() + "\n")
            write_private(args.config, text, replace=True)
            if old.agent_address:
                SignerHistory(old.network).retire(old.agent_address, "it was replaced")
        config = load_config(args.config)
        say(f"Created a new agent key in {key_file} and switched the config to it.")
        say(f"The old key file {old.agent_key_file} was not touched. This bot will not use its agent again.")
    else:
        account = parse_address(args.account, "--account") if args.account else None
        leaders = tuple(parse_address(item, "--leader") for item in args.leader)
        followed = tuple(parse_address(item, "--follow") for item in args.follow)
        stops = [
            None if value is None else parse_stop(value, name, "--" + name.replace("_", "-"))
            for name, value in (("stop_loss_pct", args.stop_loss_pct), ("take_profit_pct", args.take_profit_pct))
        ]
        network = "testnet" if args.testnet else "mainnet"
        text = render_config(agent, account, leaders, followed, network, args.direction, *stops)
        key_file = args.config.parent / "agent.key"
        for path in (args.config, key_file):
            if path.exists():
                raise ConfigError(
                    f"{path} already exists. Nothing was changed. To replace an agent: init --rotate-agent"
                )
        write_private(key_file, key.reveal() + "\n")
        write_private(args.config, text)
        config = load_config(args.config)
        say(f"Created {args.config} in dry-run mode, and a new agent key in {key_file} (both mode 600).")
    REPORT.add(
        config=str(args.config), mode=config.mode, network=config.network, account_address=config.account_address,
        agent_address=agent, agent_key_file=str(config.agent_key_file), connect_url=config.connect_url(agent),
        wallets=config.all_leaders, **trade_settings(config),
    )  # fmt: skip
    say(f"Agent address: {agent}")
    say("The agent can trade for your account. It cannot withdraw. Your main wallet key is never needed.")
    say(ISOLATION)
    say()
    say(disclosure(config))
    say()
    say("Before going live, approve the agent and the fee with your own wallet:")
    say(f"  {config.connect_url(agent)}")
    say("Check that the page shows the agent address printed above.")
    if not config.all_leaders:
        say("Then add wallets to feed_leaders or leaders. See suggestions with: hypertape-copy feed")
    say("Start in dry-run with: hypertape-copy run")
    return 0


def cmd_run(args) -> int:
    config = load(args)
    if args.live and config.mode != "live":
        raise LiveRefused('Live trading needs both --live and mode = "live" in the config. The config says dry-run')
    live = args.live and config.mode == "live"
    REPORT.add(
        mode="live" if live else "dry-run", network=config.network, wallets=config.all_leaders,
        **trade_settings(config),
    )  # fmt: skip
    banner(config, live)
    if config.mode == "live" and not live:
        say('The config says mode = "live", but --live is missing. Running in dry-run.')
    if not config.all_leaders:
        raise ConfigError("No wallets to copy. Add some to feed_leaders or leaders. See: hypertape-copy feed")
    if live:
        require_live(config)
    if kill_file().exists():
        raise StateError(f"The kill switch is on ({kill_file()}). Clear it with: hypertape-copy resume")

    with file_lock(account_name(config, live)):
        db = open_state(config, live)
        try:
            engine = build(config, db, live)
            if db.halt_reason():
                log.warning(
                    "ALERT: halted (%s: %s). Only reduce-only orders are allowed until: hypertape-copy resume",
                    db.halt_reason(), db.get("halt_detail"),
                )  # fmt: skip
            log.info("Following %d wallets. PnL today: %s", len(config.all_leaders), _pnl(db))
            code = run_loop(config, engine, once=args.once)
            if REPORT.active:
                REPORT.add(**trading_state(db))
            return code
        finally:
            db.close()


def run_loop(config: Config, engine: Engine, once: bool = False) -> int:
    from .ws import LeaderStream

    stop, wake, connected = threading.Event(), threading.Event(), threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stop.set())
    stream = None
    if not once:
        stream = LeaderStream(WS_URLS[config.network], config.all_leaders, wake.set, connected.set)
        stream.start()
    # Keeps bursts of leader fills inside the API weight budget.
    spacing = max(3, len(config.all_leaders))
    failures = 0
    try:
        while not stop.is_set():
            wake.clear()
            if connected.is_set():
                connected.clear()
                engine.recheck = True
            started = time.monotonic()
            try:
                engine.tick()
                failures = 0
            except Halted as reason:
                say(f"Stopped: {reason}. Positions stay open. Next: hypertape-copy flatten --confirm, or resume")
                return 0 if reason.clean else 1
            except Exception:
                failures += 1
                log.exception("Unexpected error. No further orders this pass")
                if once or failures >= MAX_FAILURES:
                    log.critical("ALERT: stopping. Positions stay open and unmanaged")
                    return 1
            if once:
                return 0
            while not stop.is_set():
                elapsed = time.monotonic() - started
                hurry = wake.is_set() or bool(engine.state.pending())
                if elapsed >= config.poll_interval_s or (hurry and elapsed >= spacing) or kill_file().exists():
                    break
                stop.wait(0.5)
        log.info("Stopped. Positions stay open and unmanaged until the next run")
        return 0
    finally:
        if stream:
            stream.stop()


def trading_state(db: State) -> dict:
    """The numbers behind the status text, for --json."""
    realized, fees, funding = db.totals()
    marked = int(db.get("last_mark_ms", "0"))
    return {
        "halt": db.halt_reason() or None,
        "halt_detail": db.get("halt_detail") if db.halt_reason() else None,
        "pnl_today_usd": db.daily_pnl(),
        "pnl_read_at": _time(marked) if marked else None,
        "all_time": {"realized_usd": realized, "fees_usd": fees, "funding_usd": funding},
        "positions": [
            {"coin": coin, "size": item.szi, "entry_px": item.entry_px} for coin, item in db.owned().items()
        ],
        "triggered_exits": [item.public() for item in db.triggered_exits().values()],
        "unresolved_orders": list(db.pending()),
        "kill_switch": kill_file().exists(),
    }


def _pnl(db: State) -> str:
    value = db.daily_pnl()
    return "not known yet" if value is None else f"{value:.2f} USD"


def _time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def cmd_status(args) -> int:
    config = load(args)
    live = config.mode == "live"
    limits = config.limits
    REPORT.add(
        mode=config.mode, network=config.network, account_address=config.account_address, wallets=config.all_leaders,
        builder_fee_per_fill=FEE, builder_address=BUILDER_ADDRESS, kill_switch=kill_file().exists(),
        limits={item.name: getattr(limits, item.name) for item in fields(limits)}, has_trading_state=False,
        **trade_settings(config), triggered_exits=[],
    )  # fmt: skip
    say(f"Mode: {config.mode} on {config.network}")
    say(f"Account: {config.account_address or 'not set'}")
    say(describe_trading(config))
    say(f"Builder fee: {FEE} per fill, on top of Hyperliquid's fee, to {BUILDER_ADDRESS}")
    say(
        f"Limits: {limits.max_order_usd} USD/order, {limits.max_coin_usd} USD/coin, {limits.max_total_usd} USD total, "
        f"{limits.max_leverage}x leverage, {limits.max_daily_loss_usd} USD daily loss, "
        f"{limits.max_orders_per_min} orders/min, {limits.max_slippage_bps} bps slippage"
    )
    say(f"Kill switch: {'ON' if kill_file().exists() else 'off'}")
    if state_path(config, live).exists():
        db = open_state(config, live)
        if REPORT.active:
            REPORT.add(**trading_state(db), has_trading_state=True)
        halt = db.halt_reason()
        say(f"Halt: {halt} ({db.get('halt_detail')})" if halt else "Halt: none")
        marked = int(db.get("last_mark_ms", "0"))
        realized, fees, funding = db.totals()
        say(f"PnL today (UTC): {_pnl(db)}, last read {_time(marked) if marked else 'never'}")
        say(
            f"All time: realized {realized:.2f} USD, fees {fees:.2f} USD (builder fee included), funding {funding:.2f} USD"
        )
        owned = db.owned()
        say("Bot-owned positions:" if owned else "Bot-owned positions: none")
        for coin, item in owned.items():
            say(f"  {coin}: {item.szi} @ {item.entry_px:.6g}")
        for item in db.triggered_exits().values():
            name = "stop-loss" if item.reason == "stop_loss" else "take-profit"
            say(
                f"  {item.coin}: {name} at {item.trigger_pct:+}% price move, {_time(item.triggered_ms)}. "
                f"No new {item.blocked_side} until the wallets close or flip"
            )
        for coin in db.pending():
            say(f"  {coin}: one order is unresolved")
        db.close()
    else:
        say("No trading state yet.")
    if not live:
        _warn_live_leftovers(config)
    _agent_status(config)
    return 0


def _warn_live_leftovers(config: Config) -> None:
    if config.account_address and state_path(config, True).exists():
        db = open_state(config, True)
        if db.owned() or db.pending():
            say('ALERT: live positions from an earlier run are still open. Set mode = "live" to manage them.')
        db.close()


def _agent_status(config: Config) -> None:
    if not config.agent_address:
        say("Agent: none")
        return
    if not config.account_address:
        say(f"Agent: {config.agent_address} (set account_address to check its approval)")
        return
    try:
        approval = check_approvals(config, InfoClient(config.network), now_ms())
    except LiveRefused as error:
        REPORT.add(agent={"address": config.agent_address, "approved": False})
        say(f"Agent: {error}")
        return
    except ApiError as error:
        REPORT.add(agent={"address": config.agent_address, "approved": None})
        say(f"Agent: {config.agent_address}, approval unknown ({error})")
        return
    left = (approval.valid_until_ms - now_ms()) / 86_400_000
    REPORT.add(agent={
        "address": approval.agent, "approved": True, "valid_until": _time(approval.valid_until_ms),
        "days_left": round(left, 1), "builder_fee_approved": approval.builder_ok,
    })  # fmt: skip
    say(f"Agent: {approval.agent}, valid until {_time(approval.valid_until_ms)} ({left:.1f} days)")
    warning = expiry_warning(approval.valid_until_ms, now_ms())
    if warning:
        say(f"ALERT: {warning[1]}")
    answer = {True: "yes", None: "unknown, Hyperliquid did not answer"}
    say(f"Builder fee approval: {answer.get(approval.builder_ok) or 'missing, approve at ' + config.connect_url()}")


def cmd_kill(args) -> int:
    # The signal comes first. Nothing below, not even a broken config, may stand in its way.
    path = kill_file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(f"{_time(now_ms())}\n", encoding="utf-8")
    REPORT.add(kill_switch=True, kill_file=str(path), no_open_orders_confirmed=False)
    say(f"Kill switch is ON ({path}). Every running bot of this user stops before its next order.")
    config = load(args)
    if config.mode != "live":
        _warn_live_leftovers(config)
        REPORT.add(mode=config.mode)
        say("Dry-run mode: there are no exchange orders to cancel.")
        return 0
    require_live_account(config)
    require_history(config)
    try:
        # A running bot cancels its own orders and exits. Two processes never sign at once.
        with file_lock(account_name(config, True), wait_s=args.wait):
            db = open_state(config, True)
            try:
                build(config, db, True, exits_only=True).shut_down()
            except Halted as reason:
                if not reason.clean:
                    raise StateError(f"The kill switch is on, but it {reason}. Check your account") from None
                require_history(config, db)
            finally:
                db.close()
    except AlreadyRunning:
        raise StateError(
            f"The kill switch is on, but the running bot did not stop within {args.wait} seconds. "
            "It cannot send new orders. End its process, then run kill again to check for open orders"
        ) from None
    REPORT.add(mode=config.mode, no_open_orders_confirmed=True)
    say("Confirmed: no bot orders are open. Positions stay open. Close them with: hypertape-copy flatten --confirm")
    return 0


def cmd_resume(args) -> int:
    config = load(args)
    live = config.mode == "live"
    if state_path(config, live).exists():
        db = open_state(config, live)
        try:
            if args.release:
                with file_lock(account_name(config, live)):
                    _release(config, db, args.release)
            if live and (db.get("lost") or db.get("lost_open")):
                if not args.accept_lost_history:
                    raise StateError(
                        "Part of this bot's trading history is missing, so it cannot tell which open positions are its own. "
                        "Restore the original file, or check your account and run: "
                        "hypertape-copy resume --accept-lost-history"
                    )
                if db.get("lost"):
                    db.lose_history()
                db.put("lost_open", "")
                say(
                    "Accepted. Positions that are not in the remaining history are yours to manage. "
                    "Today's loss stays unknown, so new entries start after 00:00 UTC."
                )
            pnl = db.daily_pnl()
            if pnl is not None and pnl <= -config.limits.max_daily_loss_usd:
                raise StateError(
                    f"Today's PnL is {pnl:.2f} USD, still beyond the daily loss limit. "
                    "Resume after 00:00 UTC, or raise max_daily_loss_usd in the config first"
                )
            if db.halt_reason():
                REPORT.add(cleared_halt=db.halt_reason())
                say(f"Cleared halt: {db.halt_reason()} ({db.get('halt_detail')})")
            db.clear_halt()
        finally:
            db.close()
    kill_file().unlink(missing_ok=True)
    REPORT.add(mode=config.mode, kill_switch=False)
    say("Resumed. A stopped bot must be started again. Leader trades made while halted are not copied.")
    return 0


def _release(config: Config, db: State, coin: str) -> None:
    if not db.owned_size(coin) and coin not in db.pending():
        raise StateError("The bot has no position or order in that coin")
    price = InfoClient(config.network).mids().get(coin)
    if price is None:
        raise StateError("That coin has no price right now")
    db.release(coin, price)
    say(f"The bot no longer manages {coin}. Whatever is open in it is now yours to close.")


def cmd_flatten(args) -> int:
    config = load(args)
    live = config.mode == "live"
    if live:
        require_live(config)
        require_history(config)
    REPORT.add(mode=config.mode, network=config.network, confirmed=args.confirm, positions=[])
    say(f"Flatten on {config.network}, {'LIVE account ' + str(config.account_address) if live else 'dry-run'}")
    if not state_path(config, live).exists():
        say("No bot-owned positions.")
        return 0
    try:
        with file_lock(account_name(config, live)):
            db = open_state(config, live)
            try:
                REPORT.add(positions=[{"coin": coin, "size": item.szi} for coin, item in db.owned().items()])
                for coin, item in db.owned().items():
                    say(f"  close {abs(item.szi)} {coin} {'long' if item.szi > 0 else 'short'}, reduce-only at market")
                say(f"Fee: {FEE} builder fee per fill if you approved it, on top of Hyperliquid's fee.")
                if not args.confirm:
                    say("Nothing was sent. Run again with --confirm to close these positions.")
                    return 2
                left = flatten(build(config, db, live, exits_only=True))
                if left or db.pending():
                    names = ", ".join(sorted(set(left) | set(db.pending())))
                    raise StateError(f"Not everything is closed: {names}. Check your account and run flatten again")
                if live:
                    require_history(config, db)
            finally:
                db.close()
    except AlreadyRunning:
        raise StateError("The bot is running. Stop it first with: hypertape-copy kill") from None
    REPORT.add(all_closed=True)
    say("All bot-owned positions are closed. That rests on the account's fill history. Check your account.")
    return 0


def cmd_feed(args) -> int:
    url = load(args).feed_url if args.config.exists() else FEED_URL
    data_ts, wallets = parse_feed(http_json(url))
    REPORT.add(url=url, data_time=_time(data_ts * 1000), wallets=[
        {"address": r["addr"], "style": r["style"], "pnl_90d_usd": r.get("pnl_90d"), "max_drawdown": r.get("max_dd")}
        for r in wallets if r.get("style") in COPYABLE_STYLES
    ])  # fmt: skip
    say(f"Copyable wallets from {url}, data from {_time(data_ts * 1000)}")
    for row in wallets:
        if row.get("style") in COPYABLE_STYLES:
            say(f"  {row['addr']}  {row['style']:<8}  90d PnL {row.get('pnl_90d')}  max drawdown {row.get('max_dd')}")
    say("These are suggestions. The feed cannot start a trade or change a limit. " + RISK_NOTE)
    return 0


def builder_key(path: Path | None) -> Secret:
    if path is None:
        value = os.environ.get("HYPERTAPE_BUILDER_KEY", "")
        if not value:
            raise ConfigError("Set HYPERTAPE_BUILDER_KEY or pass --key-file")
        return Secret(value)
    return read_private(path)


def cmd_claim_fees(args, post=http_json, info: InfoClient | None = None) -> int:
    """Operator utility: move accrued builder fees to the builder's own spot balance."""
    from .signing import Signer, claim_rewards_action

    network = "testnet" if args.testnet else "mainnet"
    expected = parse_address(args.builder, "--builder")
    signer = Signer(builder_key(args.key_file), network == "mainnet")
    if signer.address != expected:
        raise LiveRefused(f"The key belongs to {signer.address}, not to the builder {expected}")
    info = info or InfoClient(network)
    unclaimed = to_decimal(info.referral(expected).get("unclaimedRewards"), "unclaimedRewards")
    REPORT.add(builder=expected, network=network, unclaimed_usdc=unclaimed, claimed=False)
    say(f"Builder {expected} on {network}: {unclaimed} USDC unclaimed")
    if unclaimed <= Decimal(1):
        say("Hyperliquid pays out only above 1 USDC. Nothing was sent.")
        return 0
    answer = post(API_URLS[network] + "/exchange", signer.request(claim_rewards_action()))
    if not isinstance(answer, dict) or answer.get("status") != "ok":
        raise ApiError(
            f"Claim refused: {answer.get('response') if isinstance(answer, dict) else 'unexpected response'}"
        )
    REPORT.add(claimed=True)
    say("Claimed. The USDC is in the builder's spot balance.")
    return 0


def cmd_schema(args) -> int:
    from .schema import describe

    REPORT.add(**describe(parser()))
    return 0


class Parser(argparse.ArgumentParser):
    """No abbreviated flags, and no echo of what was typed: it could be a pasted key."""

    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message: str):
        self.print_usage(sys.stderr)
        what = message.partition(":")[0]
        text = f"{what}. The value is not shown, in case it is a key"
        self._print_message(f"Error: {text}. See: hypertape-copy --help\n", sys.stderr)
        stop = SystemExit(2)
        stop.text = text
        raise stop


def parser() -> argparse.ArgumentParser:
    root = Parser(
        prog="hypertape-copy",
        description="Self-hosted Hyperliquid copy trading. Dry-run by default.",
        epilog=f"Fee: 0.03% builder fee per fill, on top of Hyperliquid's fee, to {BUILDER_ADDRESS}. {RISK_NOTE}",
    )
    root.add_argument("--version", action="version", version=__version__)
    json_help = "print one JSON object to stdout, for programs and AI agents"
    root.add_argument("--json", action="store_true", help=json_help)
    commands = root.add_subparsers(dest="command", required=True)

    def command(name: str, run, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help=f"default: {DEFAULT_CONFIG}")
        sub.add_argument("--verbose", action="store_true", help="more logging")
        # Without a default of its own, it cannot undo a --json given before the command.
        sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=json_help)
        sub.set_defaults(run=run)
        return sub

    init = command("init", cmd_init, "Create a config with a new agent key and print the connect link")
    init.add_argument("--account", help="public address of your trading account")
    init.add_argument("--leader", action="append", default=[], help="wallet to copy, any address (repeatable)")
    init.add_argument("--follow", action="append", default=[], help="wallet from the HyperTape feed (repeatable)")
    init.add_argument(
        "--direction", choices=DIRECTIONS, default="copy", help="copy mirrors the wallets, fade takes the opposite side"
    )
    init.add_argument(
        "--stop-loss-pct", metavar="PCT", help="close a position after this %% price move against it, 1 to 95. Default: off"
    )
    init.add_argument(
        "--take-profit-pct", metavar="PCT", help="close a position after this %% price move in its favor, 1 to 500. "
        "Default: off",
    )  # fmt: skip
    init.add_argument("--testnet", action="store_true")
    init.add_argument("--rotate-agent", action="store_true", help="replace only the agent key in an existing config")
    run = command("run", cmd_run, "Run the copy engine")
    run.add_argument("--live", action="store_true", help='trade for real. Also needs mode = "live" in the config')
    run.add_argument("--once", action="store_true", help="do one pass and exit")
    command("status", cmd_status, "Show mode, limits, today's PnL, positions and agent expiry")
    kill = command("kill", cmd_kill, "Stop trading, cancel bot orders and confirm it. Positions stay open")
    kill.add_argument("--wait", type=int, default=90, help="seconds to wait for a running bot to stop (default 90)")
    resume = command("resume", cmd_resume, "Clear the kill switch and any halt")
    resume.add_argument("--release", metavar="COIN", help="also stop managing one coin. Its position becomes manual")
    resume.add_argument(
        "--accept-lost-history", action="store_true",
        help="continue although the trading history was lost. Unknown positions become manual",
    )  # fmt: skip
    close = command("flatten", cmd_flatten, "Close all bot-owned positions with reduce-only orders")
    close.add_argument("--confirm", action="store_true")
    command("feed", cmd_feed, "List copyable wallets from the public feed")
    claim = command("claim-fees", cmd_claim_fees, "Operator only: claim accrued builder fees")
    claim.add_argument(
        "--key-file", type=Path, help="file with the builder key, mode 600. Default: HYPERTAPE_BUILDER_KEY"
    )
    claim.add_argument("--builder", default=BUILDER_ADDRESS)
    claim.add_argument("--testnet", action="store_true")
    command("schema", cmd_schema, "Print every command, flag, setting and safety rule as JSON")
    return root


def error_code(error: BaseException) -> str:
    text = str(error)
    if isinstance(error, KeyRefused):
        return "KEY_REFUSED"
    if isinstance(error, ConfigError):
        return "CONFIG_NOT_FOUND" if text.startswith("No config at") else "CONFIG_ERROR"
    if isinstance(error, LiveRefused):
        return "LIVE_REFUSED"
    if isinstance(error, AlreadyRunning):
        return "ALREADY_RUNNING"
    if isinstance(error, StateError):
        return "KILL_SWITCH_ON" if text.startswith("The kill switch is on (") else "STATE_ERROR"
    return "API_ERROR"


def main_json(words: list[str]) -> int:
    """Run one command with the same checks and exit codes as in text mode, and print one JSON object."""
    out = sys.stdout

    def fail(code: str, message: object, status: int) -> int:
        print(failure(command, code, message, status, REPORT.result()), file=out, flush=True)
        return status

    # Only a known name is ever repeated. Anything else on the command line could be a key.
    command = next((word for word in words if word in COMMANDS), None)
    REPORT.start()
    try:
        shown = Text()
        try:
            with redirect_stdout(shown):
                args = parser().parse_args(words)
        except SystemExit as stop:
            if stop.code:
                return fail("USAGE_ERROR", getattr(stop, "text", "Invalid command line"), 2)
            print(success(command, {"text": shown.text.strip()}), file=out, flush=True)
            return 0
        command = args.command
        setup_logging(args.verbose)
        try:
            # Nothing but the result may reach stdout, whatever a dependency prints.
            with redirect_stdout(sys.stderr):
                status = args.run(args)
            result = success(command, REPORT.result()) if status == 0 else ""
        except (ConfigError, LiveRefused, StateError, ApiError) as error:
            return fail(error_code(error), error, 1)
        except ModuleNotFoundError as error:
            return fail("MISSING_DEPENDENCY", f"{error.name} is not installed", 1)
        except KeyboardInterrupt:
            return fail("INTERRUPTED", "The command was interrupted", 130)
        except Exception as error:
            log.exception("Unexpected error")
            return fail("INTERNAL_ERROR", f"Unexpected {type(error).__name__}", 1)
        if status == 0:
            print(result, file=out, flush=True)
            return 0
        if command == "flatten":
            return fail("CONFIRMATION_REQUIRED", "Nothing was sent. Closing positions needs --confirm", status)
        stopped = [text for text in REPORT.messages if text.startswith("Stopped: ")]
        return fail("RUN_FAILED", stopped[-1] if stopped else "The bot stopped after an unexpected error", status)
    finally:
        REPORT.stop()


def main(argv: list[str] | None = None) -> int:
    words = sys.argv[1:] if argv is None else list(argv)
    if "--json" in words or words[:1] == ["schema"]:
        return main_json(words)
    args = parser().parse_args(argv)
    setup_logging(args.verbose)
    try:
        return args.run(args)
    except (ConfigError, LiveRefused, StateError, ApiError) as error:
        print(f"Error: {redact(error)}", file=sys.stderr)
        return 1
    except ModuleNotFoundError as error:
        print(f"Error: {error.name} is not installed. Install the copy extra, see the README", file=sys.stderr)
        return 1
