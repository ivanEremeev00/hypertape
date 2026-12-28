"""The single risk choke point. Executors call RiskGate.check before every order, dry-run included."""

import logging
from dataclasses import dataclass, field
from decimal import Decimal

from .config import Limits
from .constants import MIN_NOTIONAL
from .state import ZERO, State, kill_file

log = logging.getLogger("hypertape_copy")


class RiskRejected(Exception):
    pass


@dataclass(frozen=True)
class Order:
    coin: str
    is_buy: bool
    size: Decimal
    limit_px: Decimal
    reduce_only: bool


@dataclass(frozen=True)
class View:
    """Everything the gate needs, read together just before an order."""

    equity: Decimal
    account_notional: Decimal
    mids: dict[str, Decimal]
    sizes: dict[str, Decimal] = field(default_factory=dict)  # actual account positions
    valid_until_ms: int = 0  # when this data gets too old to trade on. Zero means it already is
    complete: bool = True  # today's PnL is fully known
    frozen: frozenset[str] = frozenset()  # coins whose history does not add up yet


def price_move_pct(size: Decimal, entry_px: Decimal, mark_px: Decimal | None) -> Decimal | None:
    """Price move in a position's favor since its average entry, in percent, before leverage. None if unknown."""
    if mark_px is None or not all(value.is_finite() for value in (size, entry_px, mark_px)):
        return None
    if not size or entry_px <= 0 or mark_px <= 0:
        return None
    return (mark_px - entry_px) * (100 if size > 0 else -100) / entry_px


def stop_reason(move_pct: Decimal | None, stop_loss: Decimal | None, take_profit: Decimal | None) -> str | None:
    """Which stop a price move reached. The stop-loss goes first."""
    if move_pct is None:
        return None
    if stop_loss is not None and move_pct <= -stop_loss:
        return "stop_loss"
    if take_profit is not None and move_pct >= take_profit:
        return "take_profit"
    return None


class RiskGate:
    def __init__(self, limits: Limits, state: State):
        self.limits = limits
        self.state = state

    def exposure(self, mids: dict[str, Decimal]) -> dict[str, Decimal] | None:
        """Bot notional per coin. An unresolved entry counts in full. None means a price is missing."""
        out: dict[str, Decimal] = {}
        for coin, item in self.state.owned().items():
            if coin not in mids:
                return None
            out[coin] = abs(item.szi) * mids[coin]
        for coin, intent in self.state.pending().items():
            if not intent.reduce_only:
                left = intent.size - intent.filled
                out[coin] = out.get(coin, ZERO) + left * max(intent.limit_px, mids.get(coin, ZERO))
        return out

    def gross(self, view: View) -> Decimal:
        """Everything the account holds, manual positions included, plus entries still in flight."""
        pending = [i for i in self.state.pending().values() if not i.reduce_only]
        flight = sum(((i.size - i.filled) * max(i.limit_px, view.mids.get(i.coin, ZERO)) for i in pending), ZERO)
        held = sum((abs(o.szi) * view.mids.get(c, o.entry_px) for c, o in self.state.owned().items()), ZERO)
        return max(view.account_notional, held) + flight

    def update_breaches(self, view: View) -> None:
        """Latch a halt on a daily-loss, exposure or leverage breach. Only a manual resume clears it."""
        limits = self.limits
        pnl = self.state.mark(view.mids)
        if pnl is not None and pnl <= -limits.max_daily_loss_usd:
            self._halt("daily_loss", f"UTC-day PnL {pnl:.2f} USD reached the -{limits.max_daily_loss_usd} USD limit")
        if self.state.owned() and self.gross(view) > limits.max_leverage * view.equity:
            self._halt(
                "leverage",
                f"account exposure {self.gross(view):.2f} USD is above {limits.max_leverage}x equity "
                f"of {view.equity:.2f} USD",
            )
        exposure = self.exposure(view.mids)
        if exposure is None:
            return
        for coin, value in exposure.items():
            if value > limits.max_coin_usd:
                self._halt("exposure", f"{coin} exposure {value:.2f} USD is above {limits.max_coin_usd} USD")
        total = sum(exposure.values(), ZERO)
        if total > limits.max_total_usd:
            self._halt("exposure", f"total exposure {total:.2f} USD is above {limits.max_total_usd} USD")

    def _halt(self, reason: str, detail: str) -> None:
        if self.state.halt(reason, detail):
            log.critical(
                "ALERT: %s. New exposure is blocked and only reduce-only orders are allowed. "
                "Review your account, then run: hypertape-copy resume", detail
            )  # fmt: skip

    def check_switch(self, reduce_only: bool = False, allow_killed: bool = False) -> None:
        """The kill switch alone. Executors ask again immediately before anything is sent."""
        if kill_file().exists() and not (allow_killed and reduce_only):
            raise RiskRejected("the kill switch is on")

    def check_fresh(self, view: View) -> None:
        """Time passes while the network answers. Executors ask again immediately before sending."""
        if self.state.clock_ms() > view.valid_until_ms:
            raise RiskRejected("the data behind this order is too old by now")

    def check(self, order: Order, view: View, allow_killed: bool = False) -> None:
        """Raise RiskRejected unless the order passes every limit."""
        limits, state = self.limits, self.state

        def require(condition: bool, reason: str) -> None:
            if not condition:
                raise RiskRejected(reason)

        self.check_switch(order.reduce_only, allow_killed)
        self.check_fresh(view)
        mid = view.mids.get(order.coin)
        require(mid is not None and mid > 0, "no current price")
        require(order.size > 0 and order.limit_px > 0, "size and price must be positive")
        drift = (order.limit_px - mid) if order.is_buy else (mid - order.limit_px)
        require(drift * 10_000 <= limits.max_slippage_bps * mid, "the price is outside the slippage limit")
        pending = state.pending()
        require(order.coin not in pending, "an earlier order is unresolved")
        require(order.coin not in view.frozen, "the position does not match the account's fill history yet")
        recent = state.actions_since(state.clock_ms() - 60_000)
        require(recent < limits.max_orders_per_min, "the order rate limit is reached")

        self.update_breaches(view)
        owned = state.owned_size(order.coin)
        direction = 1 if order.is_buy else -1
        low_notional = order.size * min(order.limit_px, mid)

        if order.reduce_only:
            actual = view.sizes.get(order.coin, ZERO)
            require(owned * direction < 0, "a reduce-only order must shrink a bot-owned position")
            require(order.size <= abs(owned), "the order is larger than the bot-owned position")
            require(actual * owned > 0 and order.size <= abs(actual), "the account no longer holds this position")
            require(
                low_notional >= MIN_NOTIONAL or order.size == abs(owned), "a partial close is under the $10 minimum"
            )
            return

        reserve = min(2, limits.max_orders_per_min - 1)  # leave room for exits
        require(recent < limits.max_orders_per_min - reserve, "the remaining order rate is reserved for exits")
        latch = state.triggered_exit(order.coin)
        require(latch is None or latch.sign != direction, "a stop closed this side, and the leaders still hold it")
        halt = state.halt_reason()
        require(halt is None, f"trading is halted ({halt})")
        require(not pending, "another order is unresolved")
        exposure = self.exposure(view.mids)
        require(exposure is not None, "a price is missing for an open position")
        require(view.complete and state.daily_pnl() is not None, "today's PnL is not fully known")
        require(owned * direction >= 0, "close the opposite position first")
        require(view.sizes.get(order.coin, ZERO) == owned, "the account has its own position in this coin")
        notional = order.size * max(order.limit_px, mid)
        require(low_notional >= MIN_NOTIONAL, "the order is under the $10 minimum")
        require(notional <= limits.max_order_usd, "the order is above max_order_usd")
        require(exposure.get(order.coin, ZERO) + notional <= limits.max_coin_usd, "it would exceed max_coin_usd")
        require(sum(exposure.values(), ZERO) + notional <= limits.max_total_usd, "it would exceed max_total_usd")
        require(view.equity > 0, "account equity is not positive")
        require(self.gross(view) + notional <= limits.max_leverage * view.equity, "it would exceed max_leverage")
