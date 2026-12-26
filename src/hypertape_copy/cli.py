"""Command line interface."""

import argparse
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from . import __version__
from .api import ApiError, InfoClient, http_json, to_decimal
from .config import (
    DEFAULT_CONFIG,
    Config,
    ConfigError,
    load_config,
    parse_address,
    permissions_warning,
    render_config,
    replace_agent_key,
    write_private,
)
from .constants import API_URLS, BUILDER_ADDRESS, COPYABLE_STYLES, FEED_URL, WS_URLS, fee_percent
from .engine import Engine, Halted, flatten
from .execution import DryRunExecutor, LiveExecutor
from .feed import Feed, parse_feed
from .preflight import (
    LiveRefused,
    agent_address,
    check_approvals,
    disclosure,
    expiry_warning,
    require_live_approvals,
)
from .redact import Secret, redact, setup_logging
from .risk import RiskGate
from .state import AlreadyRunning, State, StateError, instance_lock

log = logging.getLogger("hypertape_copy")
RISK_NOTE = "You can lose money. Past performance proves nothing. This is not financial advice."
MAX_FAILURES = 10


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def say(text: object = "") -> None:
    print(redact(text), flush=True)


def banner(config: Config, live: bool) -> None:
    say(
        f"HyperTape Copy {__version__} | {'LIVE TRADING' if live else 'DRY-RUN, no orders are sent'} | {config.network}"
    )
    say(disclosure(config))
    if not live:
        say("Dry-run PnL includes this fee and Hyperliquid's taker fee.")
    say(RISK_NOTE)


def state_path(config: Config, live: bool) -> Path:
    return config.state_dir / f"{config.network}-{'live' if live else 'dry-run'}.sqlite"


def open_state(config: Config, live: bool) -> State:
    identity = f"{config.network}:live:{config.account_address}" if live else f"{config.network}:dry-run"
    return State(state_path(config, live), identity)


def locks(config: Config, live: bool) -> list[str]:
    names = [f"state:{state_path(config, live).resolve()}"]
    if live:
        # Independent of state_dir, so two configs cannot trade one account.
        names.append(f"live:{config.network}:{config.account_address}")
    return names


def load(args) -> Config:
    config = load_config(args.config)
    warning = permissions_warning(args.config)
    if warning:
        log.warning("ALERT: %s", warning)
    if config.agent_private_key and config.account_address:
        agent_address(config)  # refuses a main wallet key, in dry-run too
    return config


def build(config: Config, state: State, live: bool, need_builder: bool = True) -> Engine:
    """Wire an engine together. Only the live branch imports or constructs a signer."""
    info = InfoClient(config.network)
    gate = RiskGate(config.limits, state, config.kill_file)
    feed = Feed(config.feed_url)
    if not live:
        return Engine(config, state, gate, DryRunExecutor(config, state, gate), info, feed)

    from .signing import Signer

    check = require_live_approvals if need_builder else check_approvals
    approval = check(config, info, now_ms())
    retired = (state.get("retired_agents") or "").split(",")
    if approval.agent in retired:
        raise LiveRefused("This agent key was retired. Never reuse one: run hypertape-copy init --rotate-agent")
    signer = Signer(config.agent_private_key, config.network == "mainnet")
    executor = LiveExecutor(config, state, gate, info, signer, info.taker_rate(config.account_address))
    executor.builder_ok = approval.builder_ok
    return Engine(config, state, gate, executor, info, feed, approvals=lambda: check_approvals(config, info, now_ms()))


def cmd_init(args) -> int:
    from .signing import address_from_key, generate_key

    key = generate_key()
    agent = address_from_key(key)
    if args.rotate_agent:
        config = load_config(args.config)
        with instance_lock(*locks(config, bool(config.account_address))):
            old = address_from_key(config.agent_private_key) if config.agent_private_key else None
            replace_agent_key(args.config, key)
            if old and config.account_address:
                state = open_state(config, True)
                state.put("retired_agents", ",".join(filter(None, [state.get("retired_agents"), old])))
                state.close()
        config = load_config(args.config)
        say(f"Replaced the agent key in {args.config}. The old key is gone. Approve the new agent to continue.")
    else:
        account = parse_address(args.account, "--account") if args.account else None
        leaders = tuple(parse_address(item, "--leader") for item in args.leader)
        followed = tuple(parse_address(item, "--follow") for item in args.follow)
        text = render_config(key, account, leaders, followed, "testnet" if args.testnet else "mainnet")
        try:
            write_private(args.config, text)
        except FileExistsError:
            raise ConfigError(
                f"{args.config} already exists and was not changed. To replace its agent key: init --rotate-agent"
            ) from None
        config = load_config(args.config)
        say(f"Created {args.config} (mode 600) in dry-run mode with a new agent key.")
    say(f"Agent address: {agent}")
    say("The agent can trade for your account. It cannot withdraw. Your main wallet key is never needed.")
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
    banner(config, live)
    if config.mode == "live" and not live:
        say('The config says mode = "live", but --live is missing. Running in dry-run.')
    if not config.all_leaders:
        raise ConfigError("No wallets to copy. Add some to feed_leaders or leaders. See: hypertape-copy feed")
    if live and not config.account_address:
        raise LiveRefused("Set account_address in the config to the public address of your trading account")
    if config.kill_file.exists():
        raise StateError(f"The kill switch is on ({config.kill_file}). Clear it with: hypertape-copy resume")

    with instance_lock(*locks(config, live)):
        state = open_state(config, live)
        try:
            engine = build(config, state, live)
            if state.halt_reason():
                log.warning(
                    "ALERT: halted (%s: %s). Only reduce-only orders are allowed until: hypertape-copy resume",
                    state.halt_reason(), state.get("halt_detail"),
                )  # fmt: skip
            log.info("Following %d wallets. Daily PnL so far: %.2f USD", len(config.all_leaders), state.daily_pnl())
            return run_loop(config, engine, once=args.once)
        finally:
            state.close()


def run_loop(config: Config, engine: Engine, once: bool = False) -> int:
    from .ws import LeaderStream

    stop, wake = threading.Event(), threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stop.set())
    stream = None
    if not once:
        stream = LeaderStream(WS_URLS[config.network], config.all_leaders, wake.set)
        stream.start()
    # Keeps bursts of leader fills inside the API weight budget.
    spacing = max(3, len(config.all_leaders))
    failures = 0
    try:
        while not stop.is_set():
            wake.clear()
            started = time.monotonic()
            try:
                engine.tick()
                failures = 0
            except Halted as reason:
                say(f"Stopped: {reason}. Positions stay open. Next: hypertape-copy flatten --confirm, or resume")
                return 0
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
                if elapsed >= config.poll_interval_s or (wake.is_set() and elapsed >= spacing):
                    break
                if config.kill_file.exists():
                    break
                stop.wait(0.5)
        log.info("Stopped. Positions stay open and unmanaged until the next run")
        return 0
    finally:
        if stream:
            stream.stop()


def _time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def cmd_status(args) -> int:
    config = load(args)
    live = config.mode == "live"
    limits = config.limits
    say(f"Mode: {config.mode} on {config.network}")
    say(f"Account: {config.account_address or 'not set'}")
    fee = fee_percent(config.builder_fee_tenths_bp)
    say(f"Builder fee: {fee} per fill, on top of Hyperliquid's fee, to {config.builder_address}")
    say(
        f"Limits: {limits.max_order_usd} USD/order, {limits.max_coin_usd} USD/coin, {limits.max_total_usd} USD total, "
        f"{limits.max_leverage}x leverage, {limits.max_daily_loss_usd} USD daily loss, "
        f"{limits.max_orders_per_min} orders/min, {limits.max_slippage_bps} bps slippage"
    )
    say(f"Kill switch: {'ON' if config.kill_file.exists() else 'off'}")
    if state_path(config, live).exists():
        state = open_state(config, live)
        halt = state.halt_reason()
        say(f"Halt: {halt} ({state.get('halt_detail')})" if halt else "Halt: none")
        marked = int(state.get("last_mark_ms", "0"))
        realized, fees = state.totals()
        say(f"PnL today (UTC): {state.daily_pnl():.2f} USD as of {_time(marked) if marked else 'never'}")
        say(f"All time: realized {realized:.2f} USD, fees {fees:.2f} USD (builder fee included)")
        owned = state.owned()
        say("Bot-owned positions:" if owned else "Bot-owned positions: none")
        for coin, item in owned.items():
            say(f"  {coin}: {item.szi} @ {item.entry_px:.6g}")
        for coin in state.pending():
            say(f"  {coin}: one order is unresolved")
        state.close()
    else:
        say("No trading state yet.")
    if not live:
        _warn_live_leftovers(config)
    _agent_status(config)
    return 0


def _warn_live_leftovers(config: Config) -> None:
    if state_path(config, True).exists():
        state = State(state_path(config, True))
        if state.owned() or state.pending():
            say('ALERT: live positions from an earlier run are still open. Set mode = "live" to manage them.')
        state.close()


def _agent_status(config: Config) -> None:
    if not config.agent_private_key:
        say("Agent: no key")
        return
    agent = agent_address(config)
    if not config.account_address:
        say(f"Agent: {agent} (set account_address to check its approval)")
        return
    try:
        approval = check_approvals(config, InfoClient(config.network), now_ms())
    except LiveRefused as error:
        say(f"Agent: {error}")
        return
    except ApiError as error:
        say(f"Agent: {agent}, approval unknown ({error})")
        return
    left = (approval.valid_until_ms - now_ms()) / 86_400_000
    say(f"Agent: {agent}, valid until {_time(approval.valid_until_ms)} ({left:.1f} days)")
    warning = expiry_warning(approval.valid_until_ms, now_ms())
    if warning:
        say(f"ALERT: {warning[1]}")
    say(f"Builder fee approval: {'yes' if approval.builder_ok else 'missing, approve at ' + config.connect_url(agent)}")


def cmd_kill(args) -> int:
    config = load(args)
    config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    config.kill_file.write_text(f"{_time(now_ms())}\n", encoding="utf-8")
    say(f"Kill switch is ON ({config.kill_file}). A running bot stops before its next order.")
    if config.mode != "live":
        _warn_live_leftovers(config)
        say("Dry-run mode: there are no exchange orders to cancel.")
        return 0
    if not config.account_address or not state_path(config, True).exists():
        say("No live orders were ever placed.")
        return 0
    # Cancel from here as well, in case the running bot is stuck.
    state = open_state(config, True)
    try:
        engine = build(config, state, True, need_builder=False)
        engine.on_kill()
    except Halted as reason:
        if "could not" in str(reason):
            raise StateError(str(reason)) from None
    finally:
        state.close()
    say("Bot orders are cancelled. Positions stay open. Close them with: hypertape-copy flatten --confirm")
    return 0


def cmd_resume(args) -> int:
    config = load(args)
    live = config.mode == "live"
    if state_path(config, live).exists():
        state = open_state(config, live)
        try:
            pnl = state.daily_pnl()
            if state.halt_reason() == "daily_loss" and pnl <= -config.limits.max_daily_loss_usd:
                raise StateError(
                    f"Today's PnL is {pnl:.2f} USD, still beyond the daily loss limit. "
                    "Resume after 00:00 UTC, or raise max_daily_loss_usd in the config first"
                )
            if state.halt_reason():
                say(f"Cleared halt: {state.halt_reason()} ({state.get('halt_detail')})")
            state.clear_halt()
        finally:
            state.close()
    config.kill_file.unlink(missing_ok=True)
    say("Resumed. A stopped bot must be started again. Leader trades made while halted are not copied.")
    return 0


def cmd_flatten(args) -> int:
    config = load(args)
    if not args.confirm:
        say("This closes every bot-owned position at market. Run again with --confirm. Nothing was sent.")
        return 2
    live = config.mode == "live"
    if not state_path(config, live).exists():
        say("No bot-owned positions.")
        return 0
    try:
        with instance_lock(*locks(config, live)):
            state = open_state(config, live)
            try:
                engine = build(config, state, live, need_builder=False)
                left = flatten(engine)
                if left or state.pending():
                    names = ", ".join(sorted(set(left) | set(state.pending())))
                    raise StateError(f"Not everything is closed: {names}. Check your account and run flatten again")
            finally:
                state.close()
    except AlreadyRunning:
        raise StateError("The bot is running. Stop it first with: hypertape-copy kill") from None
    say("All bot-owned positions are closed. Manual positions were not touched.")
    return 0


def cmd_feed(args) -> int:
    url = load(args).feed_url if args.config.exists() else FEED_URL
    data_ts, wallets = parse_feed(http_json(url))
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
    try:
        warning = permissions_warning(path)
        if warning:
            raise ConfigError(warning)
        return Secret(path.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeError):
        raise ConfigError(f"Cannot read {path}") from None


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
    say(f"Builder {expected} on {network}: {unclaimed} USDC unclaimed")
    if unclaimed <= Decimal(1):
        say("Hyperliquid pays out only above 1 USDC. Nothing was sent.")
        return 0
    answer = post(API_URLS[network] + "/exchange", signer.request(claim_rewards_action()))
    if not isinstance(answer, dict) or answer.get("status") != "ok":
        raise ApiError(
            f"Claim refused: {answer.get('response') if isinstance(answer, dict) else 'unexpected response'}"
        )
    say("Claimed. The USDC is in the builder's spot balance.")
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="hypertape-copy",
        description="Self-hosted Hyperliquid copy trading. Dry-run by default.",
        epilog=f"Fee: 0.03% builder fee per fill, on top of Hyperliquid's fee, to {BUILDER_ADDRESS}. {RISK_NOTE}",
    )
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)

    def command(name: str, run, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help=f"default: {DEFAULT_CONFIG}")
        sub.add_argument("--verbose", action="store_true", help="more logging")
        sub.set_defaults(run=run)
        return sub

    init = command("init", cmd_init, "Create a config with a new agent key and print the connect link")
    init.add_argument("--account", help="public address of your trading account")
    init.add_argument("--leader", action="append", default=[], help="wallet to copy, any address (repeatable)")
    init.add_argument("--follow", action="append", default=[], help="wallet from the HyperTape feed (repeatable)")
    init.add_argument("--testnet", action="store_true")
    init.add_argument("--rotate-agent", action="store_true", help="replace only the agent key in an existing config")
    run = command("run", cmd_run, "Run the copy engine")
    run.add_argument("--live", action="store_true", help='trade for real. Also needs mode = "live" in the config')
    run.add_argument("--once", action="store_true", help="do one pass and exit")
    command("status", cmd_status, "Show mode, limits, today's PnL, positions and agent expiry")
    command("kill", cmd_kill, "Cancel bot orders and halt. Positions stay open")
    command("resume", cmd_resume, "Clear the kill switch and any halt")
    close = command("flatten", cmd_flatten, "Close all bot-owned positions with reduce-only orders")
    close.add_argument("--confirm", action="store_true")
    command("feed", cmd_feed, "List copyable wallets from the public feed")
    claim = command("claim-fees", cmd_claim_fees, "Operator only: claim accrued builder fees")
    claim.add_argument(
        "--key-file", type=Path, help="file with the builder key, mode 600. Default: HYPERTAPE_BUILDER_KEY"
    )
    claim.add_argument("--builder", default=BUILDER_ADDRESS)
    claim.add_argument("--testnet", action="store_true")
    return root


def main(argv: list[str] | None = None) -> int:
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
