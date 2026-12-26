"""The single risk choke point. Executors call RiskGate.check before every order, dry-run included."""

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from .config import Limits
from .constants import MIN_NOTIONAL
from .state import ZERO, State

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
    """Everything the gate needs, read fresh for the current pass."""

    equity: Decimal
    account_notional: Decimal
    mids: dict[str, Decimal]
    sizes: dict[str, Decimal] = field(default_factory=dict)  # actual account positions


class RiskGate:
    def __init__(self, limits: Limits, state: State, kill_file: Path):
        self.limits = limits
        self.state = state
        self.kill_file = kill_file

    def exposure(self, mids: dict[str, Decimal]) -> dict[str, Decimal] | None:
        """Bot notional per coin. An unresolved entry counts in full. None means a price is missing."""
        out: dict[str, Decimal] = {}
        for coin, item in self.state.owned().items():
            if coin not in mids:
                return None
            out[coin] = abs(item.szi) * mids[coin]
        for coin, intent in self.state.pending().items():
            if not intent.reduce_only:
                out[coin] = out.get(coin, ZERO) + intent.size * max(intent.limit_px, mids.get(coin, ZERO))
        return out

    def update_breaches(self, mids: dict[str, Decimal]) -> None:
        """Latch a halt on a daily-loss or exposure breach. Only a manual resume clears it."""
        limits = self.limits
        pnl = self.state.mark(mids)
        if pnl is not None and pnl <= -limits.max_daily_loss_usd:
            self._halt("daily_loss", f"UTC-day PnL {pnl:.2f} USD reached the -{limits.max_daily_loss_usd} USD limit")
        exposure = self.exposure(mids)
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

    def check(self, order: Order, view: View, allow_killed: bool = False) -> None:
        """Raise RiskRejected unless the order passes every limit."""
        limits, state = self.limits, self.state

        def require(condition: bool, reason: str) -> None:
            if not condition:
                raise RiskRejected(reason)

        require(not self.kill_file.exists() or (allow_killed and order.reduce_only), "the kill switch is on")
        mid = view.mids.get(order.coin)
        require(mid is not None and mid > 0, "no current price")
        require(order.size > 0 and order.limit_px > 0, "size and price must be positive")
        drift = (order.limit_px - mid) if order.is_buy else (mid - order.limit_px)
        require(drift * 10_000 <= limits.max_slippage_bps * mid, "the price is outside the slippage limit")
        require(order.coin not in state.pending(), "an earlier order is unresolved")
        recent = state.orders_since(state.clock_ms() - 60_000)
        require(recent < limits.max_orders_per_min, "the order rate limit is reached")

        self.update_breaches(view.mids)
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
        halt = state.halt_reason()
        require(halt is None, f"trading is halted ({halt})")
        exposure = self.exposure(view.mids)
        require(exposure is not None, "a price is missing for an open position")
        require(owned * direction >= 0, "close the opposite position first")
        notional = order.size * max(order.limit_px, mid)
        total = sum(exposure.values(), ZERO)
        require(low_notional >= MIN_NOTIONAL, "the order is under the $10 minimum")
        require(notional <= limits.max_order_usd, "the order is above max_order_usd")
        require(exposure.get(order.coin, ZERO) + notional <= limits.max_coin_usd, "it would exceed max_coin_usd")
        require(total + notional <= limits.max_total_usd, "it would exceed max_total_usd")
        require(view.equity > 0, "account equity is not positive")
        gross = max(view.account_notional, total) + notional
        require(gross <= limits.max_leverage * view.equity, "it would exceed max_leverage")
