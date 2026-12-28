"""Position-diff engine.

Each tick reads the leaders and the account, turns leader position changes into bot targets, and
trades the difference between targets and bot-owned positions. Fills are never replayed. Missing,
stale or zero-equity data means HOLD: nothing is closed because of what could not be read.

Every order is planned twice: once from the data of this pass, and again from a fresh read of
prices, account and fill history made just before it is sent.
"""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal

from .api import CRITICAL, MANAGE, ROUTINE, Account, ApiError, Asset, InfoClient
from .config import Config
from .constants import MIN_NOTIONAL
from .execution import Executor, Outcome
from .feed import Feed
from .journal import HOUR_MS, Journal
from .preflight import Approval, LiveRefused, expiry_warning
from .risk import Order, RiskGate, RiskRejected, View, price_move_pct, stop_reason
from .state import ZERO, LeaderRow, State, kill_file

log = logging.getLogger("hypertape_copy")

STALE_MS = 60_000
READ_MS = 3_000  # an order is planned on account data no older than this
SEND_MS = 6_000  # and sent on data no older than this, by our clock and by the exchange's
SYNC_MS = 300_000  # read the fill history at least this often, even if nothing seems to have changed
GAP_MS = 300_000  # after this long without a good read, a leader is treated as after a restart
MIN_LEADER_EQUITY = Decimal(1000)
META_S = 600
MARKS_MS = 10_000  # request mark prices, or look at mid prices instead, at most this often
APPROVAL_S = 3600
RETRY_S = 60
HEADROOM = Decimal("0.9")  # fill caps to 90%, so an ordinary price move does not trip the breach halt
ENTRY_COOLDOWN_MS = 30_000
DUST_COOLDOWN_MS = 3_600_000
NEVER = float("-inf")


class Halted(Exception):
    """The kill switch stopped the engine. clean means no order of the bot is open or unresolved."""

    def __init__(self, reason: str, clean: bool = True):
        super().__init__(reason)
        self.clean = clean


def copied_size(szi: Decimal, baseline: Decimal) -> tuple[Decimal, Decimal]:
    """Split a leader's position into the part to mirror and the baseline that is ignored.

    The baseline only shrinks. A leader who cuts below it and adds again has made a new change.
    """
    if szi * baseline <= 0:
        return szi, ZERO
    if abs(szi) <= abs(baseline):
        return ZERO, szi
    return szi - baseline, baseline


def advance(row: LeaderRow, szi: Decimal, scale: Decimal, allow_growth: bool, now_ms: int) -> LeaderRow:
    """Apply one observed leader size. Growth moves to the baseline when it may not be copied.

    The target changes only when the leader's size changes, never because prices or equity moved.
    """
    before = row.szi - row.baseline
    after, baseline = copied_size(szi, row.baseline)
    row = replace(row, szi=szi, baseline=baseline)
    if after == before:
        return row
    same_side = before * after > 0
    if after == 0:
        return replace(row, target=ZERO, changed_ms=now_ms)
    if same_side and abs(after) < abs(before):
        return replace(row, target=row.target * after / before, changed_ms=now_ms)
    kept, target = (before, row.target) if same_side else (ZERO, ZERO)
    if not allow_growth:
        return replace(row, baseline=szi - kept, target=target, changed_ms=now_ms if not same_side else row.changed_ms)
    return replace(row, target=target + (after - kept) * scale, changed_ms=now_ms)


def grew(old: LeaderRow, new: LeaderRow) -> bool:
    """Whether the copied part of a leader's position opened, increased or flipped."""
    before, after = old.szi - old.baseline, new.szi - new.baseline
    return abs(after) > abs(before) or before * after < 0


class Engine:
    def __init__(
        self,
        config: Config,
        state: State,
        gate: RiskGate,
        executor: Executor,
        info: InfoClient,
        journal: Journal,
        feed: Feed | None = None,
        approvals: Callable[[], Approval] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.config = config
        self.state = state
        self.gate = gate
        self.executor = executor
        self.info = info
        self.journal = journal
        self.feed = feed
        self.approvals = approvals
        self.sleep = sleep
        self.recheck = True  # look for open bot orders and new fills: at the start and after a reconnect
        self.assets: dict[str, Asset] = {}
        self._assets_at = self._approve_at = NEVER
        self._entry_block: str | None = None  # an approval problem that stops entries
        self._own = Account(0, ZERO, ZERO, ZERO)
        self._view = View(ZERO, ZERO, {})
        self._read = (0, False, False)  # start of the last account read, and whether it was full and verified
        self._synced_ms = 0
        self._leader_ms: dict[str, int] = {}  # snapshot time of the last good read of each leader
        self._blocked: dict[str, str] = {}  # leaders that may not open anything now
        self._held: set[str] = set()  # leaders that could not be read: nothing they touched may trade
        self._exit_after: dict[str, int] = {}
        self._entry_after: dict[str, int] = {}
        self._leverage_set: set[str] = set()
        self._marks_ms = 0  # when mark prices were last requested, or mid prices used instead
        self._mid_hits: dict[str, tuple[str, str]] = {}  # side and stop that the mid price reached last time
        self._said: dict[str, str] = {}

    # Logging that does not repeat every tick

    def _say(self, key: str, text: str, level: int = logging.WARNING) -> None:
        if self._said.get(key) != text:
            self._said[key] = text
            log.log(level, text)

    def _unsay(self, key: str) -> None:
        self._said.pop(key, None)

    # One pass

    def tick(self) -> None:
        if kill_file().exists():
            self.shut_down()
        try:
            self._refresh_assets()
            self._refresh_approvals()
            recheck, self.recheck = self.recheck, False
            if recheck:
                self.recheck = self._bot_orders_open()
            # Open growth needs a confirmed equity, before it is netted with new signals.
            growing = any(row.additions for row in self.state.leader_rows().values())
            self._refresh(full=recheck, verify=growing)
        except ApiError as error:
            self._say("hold", f"HOLD: {error}. No orders this pass")
            return
        self._unsay("hold")
        if self.executor.signing_problem():
            return  # nothing can be signed. Leader changes stay unread, so a new agent can catch up on exits
        self._adopt_settings()
        stopped = self._run_stops()  # first: they need no leader data
        self._follow_leaders()
        self._clear_exits()
        for coin in self.state.owned():
            if coin not in stopped:
                self._guarded(self._exit, coin)
        for coin in sorted({row.coin for row in self.state.leader_rows().values() if row.target}):
            self._guarded(self._enter, coin)
        self._settle_targets()
        self._clear_exits()

    def _guarded(self, step: Callable[[str], None], coin: str) -> None:
        """Trouble with one coin must not stop the others."""
        try:
            step(coin)
        except ApiError as error:
            self._say(f"hold:{coin}", f"HOLD {coin}: {error}")
        else:
            self._unsay(f"hold:{coin}")

    def _bot_orders_open(self) -> bool:
        """Cancel leftovers. Normally there are none, because orders are immediate-or-cancel."""
        try:
            with self.info.priority(CRITICAL):
                left, unknown = self.executor.cancel_open(self.assets)
        except ApiError as error:
            self._say("orders", f"Cannot check for open bot orders ({error}). New entries wait")
            return True
        if left:
            self._say("orders", f"ALERT: {left} bot orders are still open. New entries wait", logging.CRITICAL)
        else:
            self._unsay("orders")
        if unknown:
            self._say("unknown", f"ALERT: {self._unknown_orders(unknown)}", logging.CRITICAL)
        return left > 0

    @staticmethod
    def _unknown_orders(coins: list[str]) -> str:
        return (
            f"open orders in {', '.join(coins)} carry a HyperTape Copy ID, but are not in this bot's records. "
            "The bot leaves them alone and opens nothing there. Check them, and cancel them yourself if needed"
        )

    def shut_down(self, attempts: int = 20) -> None:
        """Kill switch: resolve what was sent, cancel what is open, and prove it by reading again."""
        self.state.halt("kill", "the kill switch is on")
        problem = ""
        for attempt in range(attempts):
            if attempt:
                self.sleep(3)
            try:
                with self.info.priority(CRITICAL):
                    self._refresh_assets()
                    left, unknown = self.executor.cancel_open(self.assets)
                    if self.state.pending():
                        self._refresh(full=True)
            except ApiError as error:
                problem = str(error)
                continue
            pending = sorted(self.state.pending())
            if not left and not pending:
                if unknown:
                    problem = self._unknown_orders(unknown)
                    break  # only the user can clear this up
                log.critical("ALERT: kill switch. No bot orders are open. Positions stay open")
                raise Halted("kill switch")
            problem = f"{left} orders are still open" if left else f"unresolved orders in {', '.join(pending)}"
        log.critical("ALERT: the kill switch is on, but this is not confirmed as stopped: %s", problem)
        raise Halted(f"could not confirm that every order is closed: {problem}", clean=False)

    # Reading the account

    def _refresh_assets(self) -> None:
        if time.monotonic() - self._assets_at > META_S:
            try:
                self.assets = self.info.assets()
            except ApiError:
                if not self.assets:
                    raise
            else:
                self._assets_at = time.monotonic()

    def _refresh_approvals(self) -> None:
        if not self.approvals or time.monotonic() < self._approve_at:
            return
        now = time.monotonic()
        self._approve_at = now + RETRY_S
        try:
            approval = self.approvals()
        except LiveRefused as error:
            self._entry_block = self.executor.refused = "the agent approval ended"
            text = "This agent signs nothing more, exits included. Manage open positions by hand until a new agent runs"
            self._say("approval", f"ALERT: {error}. {text}", logging.CRITICAL)
            return
        except ApiError as error:
            self._say("approval", f"Cannot read the approvals ({error}). The last known state stays in force")
            return
        self.executor.valid_until_ms = approval.valid_until_ms
        self.executor.builder_ok = bool(approval.builder_ok)
        self._entry_block = None if approval.builder_ok else "the builder fee approval is missing or unreadable"
        if approval.builder_ok:
            self._approve_at = now + APPROVAL_S
            self._unsay("approval")
        else:
            self._say("approval", f"ALERT: {self._entry_block}. New entries stop. Exits continue", logging.CRITICAL)
        self._approve_at = min(self._approve_at, now + (approval.valid_until_ms - self.state.clock_ms()) / 1000)
        warning = expiry_warning(approval.valid_until_ms, self.state.clock_ms())
        if warning:  # keyed by agent and threshold, so 14, 7 and 1 days each warn once per run
            self._say(f"expiry:{approval.agent}:{warning[0]}", f"ALERT: {warning[1]}")

    def _refresh(self, full: bool = False, verify: bool = False, entry: bool = False) -> None:
        """Read prices and the account, book new fills and settle orders.

        full also reads the fill history when the position looks unchanged. A position closed and
        opened again by hand can have the same size. verify confirms the account mode, for sizing.
        entry marks a read that only serves new entries, which may not use the reserved budget.
        """
        state = self.state
        started = state.clock_ms()
        full = full or started - self._synced_ms > SYNC_MS
        with self.info.priority(MANAGE if not entry and (state.owned() or state.pending()) else ROUTINE):
            mids = self.info.mids()
            own = self.executor.account(mids, verify)
            now = state.clock_ms()
            if abs(now - own.time_ms) > SEND_MS:
                raise ApiError("Account data is stale, or this computer's clock is wrong")
            if not state.accept_time("own", own.time_ms):
                raise ApiError("Account data is older than what was already used")
            self.journal.sync(own, self.assets, full)
            self.executor.settle(own, self.journal)
        self._own, self._read = own, (started, full, verify)
        self._synced_ms = now if full else self._synced_ms
        self._view = View(
            own.equity_low, own.notional, mids, {c: p.szi for c, p in own.positions.items()},
            # Funding is due on the hour, so what was read before it does not describe the account after it.
            min(min(started, own.time_ms) + SEND_MS, (now // HOUR_MS + 1) * HOUR_MS - 1),
            self.journal.complete, frozenset(self.journal.frozen),
        )  # fmt: skip
        self.gate.update_breaches(self._view)
        if verify:
            self._fit_equity()

    def _ready(self, coin: str, entry: bool) -> bool:
        """Read everything again right before an order in a coin, unless that was just done.

        The view then expires with the oldest data behind the order, that of its leaders included.
        """
        now = self.state.clock_ms()
        read_ms, full, verified = self._read
        if now - read_ms > READ_MS or now > self._view.valid_until_ms or not full or (entry and not verified):
            self._refresh(full=True, verify=entry, entry=entry)
            now = self.state.clock_ms()
        for row in self.state.contributors(coin) if not self._stopped(coin) else ():
            if row.leader in self.config.all_leaders:
                until = self._leader_ms.get(row.leader, 0) + STALE_MS
                if now > until:
                    raise ApiError(f"the data of {row.leader} is too old by now")
                self._view = replace(self._view, valid_until_ms=min(self._view.valid_until_ms, until))
        return coin not in self._view.frozen and coin not in self.state.pending()

    # Direction, stop-loss and take-profit

    def _adopt_settings(self) -> None:
        """Notice a new direction or other leaders since the last pass, also across a restart."""
        state, config = self.state, self.config
        before, leaders = state.get("direction", "copy"), sorted(config.all_leaders)
        known = state.get("leaders")
        if before == config.direction and known == json.dumps(leaders):
            return
        with state.transaction():
            if before != config.direction:
                state.forget_targets()  # targets of the old direction are void, so its positions close
                if state.owned() or state.pending():
                    log.warning(
                        "ALERT: the direction changed from %s to %s. Copied positions are closed, and only new leader "
                        "changes are traded", before, config.direction,
                    )  # fmt: skip
            elif known is not None:
                # A leader that no longer stands behind anything can go without touching the latches.
                behind = {row.leader for row in state.leader_rows().values() if row.target or row.changed_ms}
                old = set(json.loads(known))
                if set(leaders) - old or (old - set(leaders)) & behind:
                    state.drop_exits()
            state.put("direction", config.direction)
            state.put("leaders", json.dumps(leaders))

    def _run_stops(self) -> set[str]:
        """Close what reached its stop-loss or take-profit. Return the coins that were tried."""
        state = self.state
        self._find_stops()
        stopped = {coin for coin in state.owned() if self._stopped(coin)}
        for coin in sorted(stopped):
            with self.info.priority(CRITICAL):
                self._guarded(self._exit, coin)
        return stopped

    def _find_stops(self) -> None:
        """Latch every position whose mark price reached a stop.

        A live account's positions come with it, so it costs nothing. Paper positions need a request for it.
        Without a mark price the mid price decides, but only if it reached the same stop twice in a row. One
        order can move the mid price of a thin book.
        """
        config, state, now = self.config, self.state, self.state.clock_ms()
        if config.stop_loss_pct is None and config.take_profit_pct is None:
            return
        # Not those that are already closing, have no certain entry price, or cannot be traded without a price.
        watched = {
            coin: item for coin, item in state.owned().items()
            if not self._stopped(coin) and coin not in self._view.frozen and coin in self._view.mids
        }  # fmt: skip
        own = self._own.positions
        marks = {coin: own[coin].mark_px for coin in watched if coin in own and own[coin].mark_px}
        unmarked = watched.keys() - marks.keys()
        before, self._mid_hits = self._mid_hits, {}
        if unmarked and 0 <= now - self._marks_ms < MARKS_MS:
            self._mid_hits = {coin: hit for coin, hit in before.items() if coin in unmarked}
            watched = {coin: item for coin, item in watched.items() if coin in marks}
        elif unmarked:
            self._marks_ms = now
            if not self.executor.live:
                marks |= self._read_marks()
        for coin, item in watched.items():
            move = price_move_pct(item.szi, item.entry_px, marks.get(coin, self._view.mids[coin]))
            reason = stop_reason(move, config.stop_loss_pct, config.take_profit_pct)
            if not reason:
                continue
            side = "long" if item.szi > 0 else "short"
            if coin not in marks and before.get(coin) != (side, reason):
                self._mid_hits[coin] = (side, reason)
                log.warning("%s has no mark price, and its mid price reached a stop. Checking once more", coin)
                continue
            state.latch_exit(coin, side, reason, move)
            log.warning(
                "ALERT: %s %+.1f%% hit on %s. Closing the bot's %s. It opens no new %s there until the leaders "
                "close or flip", "Stop-Loss" if reason == "stop_loss" else "Take-Profit", move, coin, side, side,
            )  # fmt: skip

    def _read_marks(self) -> dict[str, Decimal]:
        """All mark prices. The same answer has the asset list, so that needs no request of its own."""
        try:
            with self.info.priority(MANAGE):
                self.assets, marks = self.info.markets()
        except ApiError as error:
            self._say("marks", f"Cannot read mark prices ({error}). Stops use the mid price, confirmed twice")
            return {}
        self._assets_at = time.monotonic()
        self._unsay("marks")
        return marks

    def _stopped(self, coin: str) -> bool:
        """Whether a stop is still closing the bot's position. That does not depend on any leader."""
        latch = self.state.triggered_exit(coin)
        return latch is not None and self.state.owned_size(coin) * latch.sign > 0

    def _clear_exits(self) -> None:
        """Lift a latch once the leaders are flat or on the other side. Unread leaders keep their last target."""
        for coin, latch in self.state.triggered_exits().items():
            desired = self.state.desired(coin) * latch.sign
            if desired < 0 or (not desired and not self._stopped(coin)):
                self.state.clear_exit(coin)
                log.info("The leaders left their %s in %s. New entries are possible again", latch.blocked_side, coin)

    # Leaders to targets

    def _follow_leaders(self) -> None:
        """Read every leader, then apply all changes at once, so their order cannot matter."""
        self._blocked, self._held = {}, set()
        if self.feed and self.config.feed_leaders:
            self.feed.refresh()
        leaders = self.config.all_leaders
        rows = self.state.leader_rows()
        copied = {who for (who, _), row in rows.items() if row.target or row.changed_ms}
        reads: list[tuple[str, Account, bool, int]] = []
        for leader in sorted(leaders, key=lambda who: who not in copied):  # open positions come first
            try:
                with self.info.priority(MANAGE if leader in copied else ROUTINE):
                    account = self._read_leader(leader, rows)
            except ApiError as error:
                self._blocked[leader] = f"HOLD ({error})"
                self._held.add(leader)
                self._say(leader, f"HOLD {leader}: {error}. Its copied positions stay as they are")
                continue
            now = self.state.clock_ms()
            last = self._leader_ms.get(leader)
            resumed = last is None or account.time_ms - last > GAP_MS
            self._leader_ms[leader] = account.time_ms
            reason = self._growth_block(leader, account)
            if reason:
                self._blocked[leader] = reason
                self._say(leader, f"No new entries from {leader}: {reason}. Exits still work")
            else:
                self._unsay(leader)
            allow = not reason and (not resumed or self.config.copy_existing_on_start)
            reads.append((leader, account, allow, now))
        changed = self._changes(reads)
        with self.state.transaction():
            before = {coin: self.state.net(coin) for coin in {row.coin for row in changed}}
            for coin in before:
                self.state.share_fills(coin)
            current = self.state.leader_rows()
            for row in changed:
                old = current.get((row.leader, row.coin), LeaderRow(row.leader, row.coin))
                if row.target * old.target <= 0:
                    additions = ((row.target, self._own.equity_low),) if row.target else ()
                elif abs(row.target) > abs(old.target):
                    additions = (*old.additions, (row.target - old.target, self._own.equity_low))
                else:
                    additions = tuple((size * row.target / old.target, sized) for size, sized in old.additions)
                self.state.save_leader_row(replace(row, filled=old.filled, additions=additions))
            for coin, net in before.items():
                self._cap(coin, net)
        for leader in {row.leader for row in rows.values() if row.target} - set(leaders):
            self._blocked[leader] = "it is no longer in the config"
            self._say(
                leader, f"ALERT: {leader} left the config, but its copied positions are still open. They are held"
            )

    def _read_leader(self, leader: str, rows: dict[tuple[str, str], LeaderRow]) -> Account:
        account = self.info.account(leader)
        known = {coin: row.szi for (who, coin), row in rows.items() if who == leader}
        if any(account.size(coin) != known.get(coin, ZERO) for coin in known.keys() | account.positions.keys()) or (
            account.equity_high <= 0
        ):
            # Equity decides how much to copy, and whether an empty account is real. It depends on the account mode.
            account = self.info.account(leader, verify=True)
        if abs(self.state.clock_ms() - account.time_ms) > STALE_MS:
            raise ApiError("data is stale")
        if account.equity_high <= 0:
            raise ApiError(account.problem or "equity is zero")
        if not self.state.accept_time(leader, account.time_ms):
            raise ApiError("data is older than what was already used")
        return account

    def _growth_block(self, leader: str, account: Account) -> str | None:
        halt = self.state.halt_reason()
        if halt:
            return f"trading is halted ({halt})"
        if self._entry_block:
            return self._entry_block
        if account.equity_high < MIN_LEADER_EQUITY:
            return f"its equity is under {MIN_LEADER_EQUITY} USD, too small to scale from"
        if leader not in self.config.leaders:
            return self.feed.entry_block(leader) if self.feed else "the wallet feed is not configured"
        return None

    def _changes(self, reads: list[tuple[str, Account, bool, int]]) -> list[LeaderRow]:
        """Turn the leader reads into new rows. Growth is sized only from an equity that was just confirmed."""
        pairs = self._leader_changes(reads)
        if not any(grew(old, new) for old, new in pairs):
            return [new for _, new in pairs]
        try:
            self._refresh(verify=True, entry=True)
        except ApiError as error:
            self._say("equity", f"Cannot confirm this account's equity ({error}). New entries wait, exits go on")
            # A flip still closes the old side. All other growth is seen again next pass, as if it were new.
            now, pairs = self.state.clock_ms(), self._leader_changes(reads)
            flips = [(o, n) for o, n in pairs if (o.szi - o.baseline) * (n.szi - n.baseline) < 0]
            return [new for old, new in pairs if not grew(old, new)] + [
                advance(old, ZERO, ZERO, False, now) for old, _ in flips
            ]
        self._unsay("equity")
        return [new for _, new in self._leader_changes(reads)]  # again: the refresh may have booked trades

    def _leader_changes(self, reads: list[tuple[str, Account, bool, int]]) -> list[tuple[LeaderRow, LeaderRow]]:
        out, rows = [], self.state.leader_rows()
        for leader, account, allow, now in reads:
            share = self.config.size_multiplier / len(self.config.all_leaders)
            scale = max(self._own.equity_low, ZERO) * share / account.equity_high
            scale = -scale if self.config.direction == "fade" else scale
            for coin in sorted({coin for who, coin in rows if who == leader} | account.positions.keys()):
                asset = self.assets.get(coin)
                usable = asset is not None and not asset.delisted and coin in self._view.mids
                old = rows.get((leader, coin), LeaderRow(leader, coin))
                new = advance(old, account.size(coin), scale, allow and usable, now)
                if new != old:
                    out.append((old, new))
        return out

    def _fit_equity(self) -> None:
        """Shrink the open additions that were sized from more equity than there is now. What is filled stays."""
        equity = max(self._own.equity_low, ZERO)
        rows = self.state.leader_rows().values()
        for coin in {row.coin for row in rows if any(sized > equity for _, sized in row.additions)}:
            with self.state.transaction():
                before = self.state.net(coin)
                self.state.fit_growth(coin, equity)
                self._cap(coin, before)

    def _cap(self, coin: str, before: Decimal) -> None:
        """Fit the combined target of all leaders into the coin cap.

        The factor moves only when the combined size grows or flips. It stays put on the way down,
        so partial exits remain proportional.
        """
        net, factor = self.state.net(coin), self.state.factor(coin)
        if not net:
            self.state.set_factor(coin, Decimal(1))
        elif net * before <= 0 or abs(net) > abs(before):
            mid = self._view.mids.get(coin)
            if mid is None:
                return
            size = min(abs(net), self.config.limits.max_coin_usd * HEADROOM / mid)
            if net * before > 0:
                size = max(size, min(abs(net), abs(before) * factor))  # growth never shrinks what is open
            self.state.set_factor(coin, size / abs(net))

    # Targets to orders

    def _tradable(self, size: Decimal, coin: str) -> bool:
        """Whether an order of this size clears the exchange minimum at the worst allowed price.

        Entries, exits and what an exit leaves behind all use this one rule.
        """
        slip = self.config.limits.max_slippage_bps / 10_000
        return size * self._view.mids[coin] * (1 - slip) >= MIN_NOTIONAL

    def _untouchable(self, coin: str) -> bool:
        """A coin waits while anything behind its target or its position is not known."""
        return (
            coin in self._view.frozen
            or coin in self.state.pending()
            or (any(row.leader in self._held for row in self.state.contributors(coin)) and not self._stopped(coin))
        )

    def _market(self, coin: str) -> tuple[Asset, Decimal] | None:
        asset, mid = self.assets.get(coin), self._view.mids.get(coin)
        if asset is None or mid is None or asset.delisted:
            self._say(f"market:{coin}", f"ALERT: {coin} has no price or was delisted. The bot cannot trade it now")
            return None
        self._unsay(f"market:{coin}")
        return asset, mid

    def _plan_exit(self, coin: str) -> tuple[Order, Asset, bool] | None:
        """Plan the shrink of a position above its target. The flag marks a close of an untradable rest."""
        owned, target = self.state.owned_size(coin), self.state.target(coin)
        held, wanted = abs(owned), abs(target) if target * owned > 0 else ZERO
        if wanted >= held or self._untouchable(coin) or self._exit_after.get(coin, 0) > self.state.clock_ms():
            return None
        market = self._market(coin)
        if not market:
            return None
        asset, mid = market
        size = asset.round_size(held - wanted) if wanted else held
        dust = bool(wanted) and not self._tradable(held - size, coin)
        if dust:
            size = held
        if size <= 0 or (size < held and not self._tradable(size, coin)):
            return None  # too small on its own: later reductions add up
        price = asset.limit_price(mid, owned < 0, self.config.limits.max_slippage_bps)
        return Order(coin, owned < 0, size, price, True), asset, dust

    def _exit(self, coin: str) -> None:
        if not self._plan_exit(coin) or not self._ready(coin, entry=False):
            return
        plan = self._plan_exit(coin)
        if not plan:
            return
        order, asset, dust = plan
        if dust:
            self.state.shrink_target(coin, ZERO)  # otherwise the next pass would buy the rest back
        outcome = self._place(order, asset)
        if outcome and outcome.status == "rejected" and "minimum value" in outcome.note:
            self._exit_after[coin] = self.state.clock_ms() + DUST_COOLDOWN_MS
            log.warning("ALERT: %s %s is below the exchange minimum. The bot retries hourly", order.size, coin)

    def _plan_entry(self, coin: str) -> tuple[Order, Asset] | None:
        state, now = self.state, self.state.clock_ms()
        owned, target = state.owned_size(coin), state.target(coin)
        if owned * target < 0 or abs(target) <= abs(owned) or self._untouchable(coin):
            return None
        rows = state.contributors(coin)
        reason = self._entry_reason(coin, rows, owned)
        if reason or now - max(row.changed_ms for row in rows) > self.config.entry_ttl_s * 1000:
            # Do not chase: what is not open by now is dropped, and only new changes count.
            self._say(f"enter:{coin}", f"Skipping the rest of the {coin} entry: {reason or 'it took too long'}")
            state.shrink_target(coin, owned)
            return None
        if state.pending() or self.recheck or not self._view.complete:
            return None  # these clear up by themselves, and entry_ttl_s limits the wait
        market = self._market(coin)
        if not market or self._entry_after.get(coin, 0) > now:
            return None
        asset, mid = market
        price = asset.limit_price(mid, target > 0, self.config.limits.max_slippage_bps)
        size = asset.round_size(min(abs(target) - abs(owned), self._room(coin) / max(price, mid)))
        if not self._tradable(size, coin):
            self._say(f"enter:{coin}", f"{coin}: the entry is under $10 after limits, so it waits", logging.INFO)
            return None
        self._unsay(f"enter:{coin}")
        return Order(coin, target > 0, size, price, False), asset

    def _enter(self, coin: str) -> None:
        if not self._plan_entry(coin):
            return
        if any(o.get("coin") == coin for o in self.executor.open_orders()):
            self._say(f"enter:{coin}", f"Skipping the {coin} entry: the account has its own open orders in this coin")
            self.state.shrink_target(coin, self.state.owned_size(coin))
            return
        for _ in range(2):  # every slow request comes before the read and the plan that the order is based on
            if not self._ready(coin, entry=True):
                return
            plan = self._plan_entry(coin)
            if not plan:
                return
            order, asset = plan
            if self._own.size(coin) or coin in self._leverage_set:
                break
            try:
                self.executor.prepare_entry(order, self._view, asset)
            except RiskRejected as error:
                self._say(f"risk:{coin}", f"Risk check blocked {coin}: {error}")
                return
            except ApiError as error:
                log.warning("Skipping %s for now: %s", coin, error)
                self._entry_after[coin] = self.state.clock_ms() + ENTRY_COOLDOWN_MS
                return
            self._leverage_set.add(coin)
            self._read = (0, False, False)
        outcome = self._place(order, asset)
        if outcome:
            self._leverage_set.discard(coin)
            if outcome.status == "rejected":
                self._entry_after[coin] = self.state.clock_ms() + ENTRY_COOLDOWN_MS

    def _entry_reason(self, coin: str, rows: list[LeaderRow], owned: Decimal) -> str | None:
        halt = self.state.halt_reason()
        if halt:
            return f"trading is halted ({halt})"
        if self._entry_block or not self.executor.builder_ok:
            return self._entry_block or "the builder fee was refused"
        for row in rows:
            if row.leader in self._blocked:
                return f"{self._blocked[row.leader]} [{row.leader}]"
        if self._own.size(coin) != owned:
            return "the account has its own position in this coin, and the bot does not mix with manual trades"
        position = self._own.positions.get(coin)
        if position and position.leverage > self.config.limits.max_leverage:
            return f"the coin is set to {position.leverage}x, above max_leverage"
        return None

    def _room(self, coin: str) -> Decimal:
        """USD that a new entry may use under every cap, with headroom."""
        limits, view = self.config.limits, self._view
        exposure = self.gate.exposure(view.mids)
        if exposure is None:
            return ZERO
        return max(
            ZERO,
            min(
                limits.max_order_usd,
                limits.max_coin_usd * HEADROOM - exposure.get(coin, ZERO),
                limits.max_total_usd * HEADROOM - sum(exposure.values(), ZERO),
                limits.max_leverage * HEADROOM * view.equity - self.gate.gross(view),
            ),
        )

    def _place(self, order: Order, asset: Asset, allow_killed: bool = False) -> Outcome | None:
        """Send an order, then read the account and its fills again. Return None if the gate refused."""
        try:
            outcome = self.executor.place(order, self._view, asset, allow_killed)
        except RiskRejected as error:
            self._say(f"risk:{order.coin}", f"Risk check blocked {order.coin}: {error}")
            return None
        self._unsay(f"risk:{order.coin}")
        self._read = (0, False, False)
        if outcome.status == "rejected":
            if any(word in outcome.note.lower() for word in ("tick", "invalid size")):
                self._assets_at = NEVER  # tick or size rules changed: reload them
            return outcome
        try:
            self._refresh(full=True, verify=not order.reduce_only)
        except ApiError as error:
            log.warning("Cannot read the account after an order (%s). The next pass settles it", error)
        return outcome

    def _settle_targets(self) -> None:
        """Note what is done: fills belong to their leaders, and a finished exit no longer depends on its leader."""
        for coin in {row.coin for row in self.state.leader_rows().values() if row.changed_ms}:
            gap = abs(self.state.target(coin) - self.state.owned_size(coin))
            asset = self.assets.get(coin)
            if coin not in self.state.pending() and (not gap or asset and not asset.round_size(gap)):
                self.state.settle_target(coin)


def flatten(engine: Engine, attempts: int = 60) -> dict[str, Decimal]:
    """Close every bot-owned position with reduce-only orders. Return what could not be closed."""
    state = engine.state
    state.forget_targets()
    refused: set[str] = set()
    for attempt in range(attempts):
        if attempt:
            engine.sleep(3)
        try:
            engine._refresh_assets()
            engine._refresh(full=True)
        except ApiError as error:
            log.warning("Cannot read the account (%s). Retrying", error)
            continue
        if not state.owned() and not state.pending():
            return {}
        if engine.executor.signing_problem() or refused and refused == set(state.owned()):
            break
        for coin in state.owned():
            if coin in refused or not engine._market(coin):
                continue
            try:
                if not engine._ready(coin, entry=False):
                    continue
            except ApiError as error:
                log.warning("Cannot close %s yet: %s", coin, error)
                continue
            owned, market = state.owned_size(coin), engine._market(coin)
            if not owned or not market:
                continue
            asset, mid = market
            price = asset.limit_price(mid, owned < 0, engine.config.limits.max_slippage_bps)
            outcome = engine._place(Order(coin, owned < 0, abs(owned), price, True), asset, allow_killed=True)
            if outcome and outcome.status == "rejected" and "minimum value" in outcome.note:
                refused.add(coin)
    return {coin: item.szi for coin, item in state.owned().items()}
