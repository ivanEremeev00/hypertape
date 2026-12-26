"""Position-diff engine.

Each tick reads leaders and the account, turns leader position changes into bot targets, and
trades the difference between targets and bot-owned positions. Fills are never replayed. Missing,
stale or zero-equity data means HOLD: nothing is closed because of what could not be read.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal

from .api import Account, ApiError, Asset, InfoClient
from .config import Config
from .constants import MIN_NOTIONAL
from .execution import Executor, Outcome
from .feed import Feed
from .preflight import Approval, LiveRefused, expiry_warning
from .risk import Order, RiskGate, RiskRejected, View
from .state import ZERO, LeaderRow, State

log = logging.getLogger("hypertape_copy")

STALE_MS = 60_000
GAP_MS = 300_000  # after this long without a good read, a leader is treated as after a restart
MIN_LEADER_EQUITY = Decimal(1000)
META_S = 600
APPROVAL_S = 3600
HEADROOM = Decimal("0.9")  # fill caps to 90%, so an ordinary price move does not trip the breach halt
ENTRY_COOLDOWN_MS = 30_000
DUST_COOLDOWN_MS = 3_600_000


class Halted(Exception):
    """The kill switch stopped the engine."""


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


class Engine:
    def __init__(
        self,
        config: Config,
        state: State,
        gate: RiskGate,
        executor: Executor,
        info: InfoClient,
        feed: Feed | None = None,
        approvals: Callable[[], Approval] | None = None,
    ):
        self.config = config
        self.state = state
        self.gate = gate
        self.executor = executor
        self.info = info
        self.feed = feed
        self.approvals = approvals
        self.assets: dict[str, Asset] = {}
        self._assets_at = float("-inf")
        self._approved_at = float("-inf")
        self._entry_block: str | None = None  # an approval problem that stops entries
        self._last_good: dict[str, int] = {}
        self._mismatch: dict[str, int] = {}
        self._cooldown: dict[str, int] = {}
        self._said: dict[str, str] = {}
        self._opening_checked = False

    # Logging that does not repeat every tick

    def _say(self, key: str, text: str, level: int = logging.WARNING) -> None:
        if self._said.get(key) != text:
            self._said[key] = text
            log.log(level, text)

    def _unsay(self, key: str) -> None:
        self._said.pop(key, None)

    # One pass

    def tick(self) -> None:
        if self.config.kill_file.exists():
            self.on_kill()
        now = self.state.clock_ms()
        try:
            self._refresh_assets()
            if not self._opening_checked:
                self.executor.cancel_open(self.assets)  # normally none: orders are immediate-or-cancel
                self._opening_checked = True
            self._refresh_approvals(now)
            self.executor.resolve_pending()
            mids = self.info.mids()
            own = self._read_own(mids)
        except ApiError as error:
            self._say("hold", f"HOLD: {error}. No orders this pass")
            return
        self._unsay("hold")

        unsettled = self._reconcile(own, mids)
        self.gate.update_breaches(mids)
        blocked = self._follow_leaders(own, mids, now)

        view = self._view(own, mids)
        closed = [self._exit(coin, view) for coin in self.state.owned() if coin not in unsettled]
        if any(closed):
            try:
                own = self._read_own(mids)
            except ApiError as error:
                self._say("hold", f"HOLD: {error}. Entries wait for the next pass")
                return
            unsettled |= self._reconcile(own, mids)
            view = self._view(own, mids)
        for coin in sorted({row.coin for row in self.state.leader_rows().values() if row.target}):
            if coin not in unsettled:
                self._enter(coin, view, own, blocked, now)
        self.gate.update_breaches(mids)

    def on_kill(self) -> None:
        self.state.halt("kill", "the kill switch is on")
        try:
            self._refresh_assets()
            count = self.executor.cancel_open(self.assets)
        except ApiError as error:
            log.critical("ALERT: kill switch is on, but open orders could not be cancelled: %s", error)
            raise Halted("open orders could not be cancelled. Run hypertape-copy kill again") from None
        log.critical("ALERT: kill switch. Cancelled %d bot orders. Positions stay open", count)
        raise Halted("kill switch")

    def _view(self, own: Account, mids: dict[str, Decimal]) -> View:
        return View(own.equity_low, own.notional, mids, {c: p.szi for c, p in own.positions.items()})

    def _refresh_assets(self) -> None:
        if time.monotonic() - self._assets_at > META_S:
            self.assets = self.info.assets()
            self._assets_at = time.monotonic()

    def _refresh_approvals(self, now: int) -> None:
        if not self.approvals or time.monotonic() - self._approved_at < APPROVAL_S:
            return
        try:
            approval = self.approvals()
        except LiveRefused as error:
            self._entry_block = "the agent approval is missing or expired"
            log.critical("ALERT: %s", error)
        else:
            self.executor.builder_ok = approval.builder_ok
            self._entry_block = None if approval.builder_ok else "the builder fee approval is missing"
            if not approval.builder_ok:
                log.critical("ALERT: the builder fee approval was revoked. New entries stop. Exits continue")
            warning = expiry_warning(approval.valid_until_ms, now)
            if warning:
                # Keyed by agent and threshold, so 14, 7 and 1 days each warn once per run.
                self._warn_expiry(approval, *warning)
        self._approved_at = time.monotonic()

    def _warn_expiry(self, approval: Approval, days: int, text: str) -> None:
        key = f"expiry:{approval.agent}:{days}"
        if key not in self._said:
            self._said[key] = text
            log.warning("ALERT: %s", text)

    def _read_own(self, mids: dict[str, Decimal]) -> Account:
        own = self.executor.account(mids)
        if abs(self.state.clock_ms() - own.time_ms) > STALE_MS:
            raise ApiError("Account data is stale, or this computer's clock is wrong")
        return own

    # Ownership

    def _reconcile(self, own: Account, mids: dict[str, Decimal]) -> set[str]:
        """Give up ownership of size the account no longer holds. Return coins to leave alone.

        This happens when the user closes a copied position by hand, or on a liquidation. Two
        reads must agree, because one read can be older than our last fill.
        """
        pending = self.state.pending()
        skip = set(pending)
        for coin, item in self.state.owned().items():
            if coin in pending:
                continue
            actual = own.size(coin)
            if actual * item.szi > 0 and abs(actual) >= abs(item.szi):
                self._mismatch.pop(coin, None)
                continue
            skip.add(coin)
            first_seen = self._mismatch.setdefault(coin, own.time_ms)
            newer = own.time_ms > int(self.state.get("last_fill_ms", "0"))
            if own.time_ms <= first_seen or not newer or coin not in mids:
                continue
            remaining = actual if actual * item.szi > 0 else ZERO
            with self.state.transaction():
                self.state.apply_fill(coin, remaining - item.szi, mids[coin], ZERO)
                self.state.shrink_target(coin, remaining)
            self._mismatch.pop(coin)
            log.warning(
                "ALERT: %s was reduced outside the bot. Bot-owned size changes from %s to %s", coin, item.szi, remaining
            )
        return skip

    # Leaders to targets

    def _follow_leaders(self, own: Account, mids: dict[str, Decimal], now: int) -> dict[str, str]:
        """Update targets. Return the leaders that may not open new exposure, with the reason."""
        blocked: dict[str, str] = {}
        if self.feed and self.config.feed_leaders:
            self.feed.refresh()
        leaders = self.config.all_leaders
        for leader in leaders:
            try:
                account = self.info.account(leader)
                if abs(now - account.time_ms) > STALE_MS:
                    raise ApiError("data is stale")
                if account.equity_high <= 0:
                    raise ApiError("equity is zero")
            except ApiError as error:
                blocked[leader] = f"HOLD ({error})"
                self._say(leader, f"HOLD {leader}: {error}. Its copied positions stay as they are")
                continue
            last = self._last_good.get(leader)
            resumed = last is None or now - last > GAP_MS
            self._last_good[leader] = now
            reason = self._growth_block(leader, account)
            if reason:
                blocked[leader] = reason
                self._say(leader, f"No new entries from {leader}: {reason}. Exits still work", logging.WARNING)
            else:
                self._unsay(leader)
            allow = not reason and (not resumed or self.config.copy_existing_on_start)
            scale = max(own.equity_low, ZERO) * self.config.size_multiplier / len(leaders) / account.equity_high
            self._apply_leader(leader, account, scale, allow, mids, now)
        for leader in {row.leader for row in self.state.leader_rows().values() if row.target} - set(leaders):
            blocked[leader] = "it is no longer in the config"
            self._say(
                leader, f"ALERT: {leader} left the config, but its copied positions are still open. They are held"
            )
        return blocked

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

    def _apply_leader(
        self, leader: str, account: Account, scale: Decimal, allow: bool, mids: dict[str, Decimal], now: int
    ) -> None:
        with self.state.transaction():
            rows = {coin: row for (who, coin), row in self.state.leader_rows().items() if who == leader}
            for coin in sorted(rows.keys() | account.positions.keys()):
                asset = self.assets.get(coin)
                usable = asset is not None and not asset.delisted and coin in mids
                old = rows.get(coin, LeaderRow(leader, coin))
                new = advance(old, account.size(coin), scale, allow and usable, now)
                if new == old:
                    continue
                self.state.save_leader_row(new)
                if abs(new.target) > abs(old.target) and coin in mids:
                    # Clip to the coin cap once, so later partial exits stay proportional.
                    self.state.shrink_target(
                        coin, self._signed(self.config.limits.max_coin_usd * HEADROOM / mids[coin], coin)
                    )

    def _signed(self, size: Decimal, coin: str) -> Decimal:
        return size if self.state.target(coin) >= 0 else -size

    # Targets to orders

    def _exit(self, coin: str, view: View) -> bool:
        """Shrink a position that is larger than its target. Return True if an order was sent."""
        owned, target = self.state.owned_size(coin), self.state.target(coin)
        held, wanted = abs(owned), abs(target) if target * owned > 0 else ZERO
        asset, mid = self.assets.get(coin), view.mids.get(coin)
        if wanted >= held or self._cooldown.get(coin, 0) > self.state.clock_ms():
            return False
        if asset is None or mid is None:
            self._say(f"exit:{coin}", f"ALERT: cannot close {coin}: no market data")
            return False
        is_buy = owned < 0
        price = asset.limit_price(mid, is_buy, self.config.limits.max_slippage_bps)
        floor = min(price, mid)
        size = asset.round_size(held - wanted) if wanted else held
        if wanted and (held - size) * floor < MIN_NOTIONAL:
            size = held  # do not leave an unsellable remainder
        if size <= 0 or (size < held and size * floor < MIN_NOTIONAL):
            return False  # too small on its own: later reductions add up
        outcome = self._place(Order(coin, is_buy, size, price, True), view, asset)
        if outcome and outcome.status == "rejected" and "minimum value" in outcome.note:
            self._cooldown[coin] = self.state.clock_ms() + DUST_COOLDOWN_MS
            log.warning("ALERT: %s %s is below the exchange minimum. The bot retries hourly", size, coin)
        return outcome is not None

    def _enter(self, coin: str, view: View, own: Account, blocked: dict[str, str], now: int) -> None:
        owned, target = self.state.owned_size(coin), self.state.target(coin)
        if owned * target < 0 or abs(target) <= abs(owned):
            return
        if own.time_ms <= int(self.state.get("last_fill_ms", "0")):
            return  # this read may predate our last fill
        rows = [row for row in self.state.leader_rows().values() if row.coin == coin and row.target]
        reason = self._entry_reason(coin, rows, own, owned, blocked)
        if reason and reason.startswith("HOLD"):
            return  # a short outage only delays the entry; entry_ttl_s still limits it
        if reason or now - max(row.changed_ms for row in rows) > self.config.entry_ttl_s * 1000:
            # Do not chase: what is not open by now is dropped, and only new changes count.
            self._say(f"enter:{coin}", f"Skipping the rest of the {coin} entry: {reason or 'it took too long'}")
            self.state.shrink_target(coin, owned)
            return
        if self._cooldown.get(coin, 0) > self.state.clock_ms():
            return
        asset, mid = self.assets[coin], view.mids[coin]
        is_buy = target > 0
        price = asset.limit_price(mid, is_buy, self.config.limits.max_slippage_bps)
        room = self._room(coin, view)
        size = asset.round_size(min(abs(target) - abs(owned), room / max(price, mid)))
        if size * min(price, mid) < MIN_NOTIONAL:
            self._say(f"enter:{coin}", f"{coin}: the entry is under $10 after limits, so it waits", logging.INFO)
            return
        self._unsay(f"enter:{coin}")
        if owned == 0:
            try:
                self.executor.prepare_entry(asset)
            except ApiError as error:
                log.warning("Skipping %s for now: %s", coin, error)
                self._cooldown[coin] = self.state.clock_ms() + ENTRY_COOLDOWN_MS
                return
        outcome = self._place(Order(coin, is_buy, size, price, False), view, asset)
        if outcome and outcome.status == "rejected":
            self._cooldown[coin] = self.state.clock_ms() + ENTRY_COOLDOWN_MS

    def _entry_reason(
        self, coin: str, rows: list[LeaderRow], own: Account, owned: Decimal, blocked: dict[str, str]
    ) -> str | None:
        halt = self.state.halt_reason()
        if halt:
            return f"trading is halted ({halt})"
        if self._entry_block or not self.executor.builder_ok:
            return self._entry_block or "the builder fee was refused"
        for row in rows:
            if row.leader in blocked:
                return f"{blocked[row.leader]} [{row.leader}]"
        if own.size(coin) != owned:
            return "the account has its own position in this coin, and the bot does not mix with manual trades"
        position = own.positions.get(coin)
        if position and position.leverage > self.config.limits.max_leverage:
            return f"the coin is set to {position.leverage}x, above max_leverage"
        return None

    def _room(self, coin: str, view: View) -> Decimal:
        """USD that a new entry may use under every cap, with headroom."""
        limits = self.config.limits
        exposure = self.gate.exposure(view.mids)
        if exposure is None:
            return ZERO
        total = sum(exposure.values(), ZERO)
        return max(
            ZERO,
            min(
                limits.max_order_usd,
                limits.max_coin_usd * HEADROOM - exposure.get(coin, ZERO),
                limits.max_total_usd * HEADROOM - total,
                limits.max_leverage * HEADROOM * view.equity - max(view.account_notional, total),
            ),
        )

    def _place(self, order: Order, view: View, asset: Asset) -> Outcome | None:
        try:
            outcome = self.executor.place(order, view, asset)
        except RiskRejected as error:
            self._say(f"risk:{order.coin}", f"Risk check blocked {order.coin}: {error}")
            return None
        self._unsay(f"risk:{order.coin}")
        if outcome.status == "rejected" and any(word in outcome.note.lower() for word in ("tick", "invalid size")):
            self._assets_at = float("-inf")  # tick or size rules changed: reload them
        return outcome


def flatten(engine: Engine, sleep: Callable[[float], None] = time.sleep, attempts: int = 60) -> dict[str, Decimal]:
    """Close every bot-owned position with reduce-only orders. Return what could not be closed."""
    state = engine.state
    state.forget_targets()
    engine._refresh_assets()
    refused: set[str] = set()
    for attempt in range(attempts):
        if attempt:
            sleep(3)
        try:
            engine.executor.resolve_pending()
            mids = engine.info.mids()
            own = engine._read_own(mids)
        except ApiError as error:
            log.warning("Cannot read the account (%s). Retrying", error)
            continue
        unsettled = engine._reconcile(own, mids)
        if not state.owned() and not state.pending():
            return {}
        if refused and refused == set(state.owned()):
            break
        view = engine._view(own, mids)
        for coin, item in state.owned().items():
            asset, mid = engine.assets.get(coin), mids.get(coin)
            if coin in unsettled | refused or asset is None or mid is None:
                continue
            is_buy = item.szi < 0
            price = asset.limit_price(mid, is_buy, engine.config.limits.max_slippage_bps)
            try:
                order = Order(coin, is_buy, abs(item.szi), price, True)
                outcome = engine.executor.place(order, view, asset, allow_killed=True)
                if outcome.status == "rejected" and "minimum value" in outcome.note:
                    refused.add(coin)
            except RiskRejected as error:
                log.info("Waiting to close %s: %s", coin, error)
    return {coin: item.szi for coin, item in state.owned().items()}
