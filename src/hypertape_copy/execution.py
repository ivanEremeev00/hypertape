"""Order execution. place() is the only way to send an order, and it always asks the risk gate."""

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .api import Account, ApiError, Asset, InfoClient, http_json, to_decimal, wire
from .config import Config
from .constants import API_URLS, DEFAULT_TAKER_RATE
from .risk import Order, RiskGate, View
from .state import ZERO, Intent, State

log = logging.getLogger("hypertape_copy")
ORDER_TTL_MS = 15_000
RESOLVE_GRACE_MS = 10_000
FILL_WAIT_MS = 60_000


@dataclass(frozen=True)
class Outcome:
    status: str  # filled, rejected or unknown
    filled: Decimal = ZERO
    avg_px: Decimal = ZERO
    note: str = ""


class Executor:
    live = False

    def __init__(self, config: Config, state: State, gate: RiskGate, taker_rate: Decimal = DEFAULT_TAKER_RATE):
        self.config = config
        self.state = state
        self.gate = gate
        self.taker_rate = taker_rate
        self.builder_ok = True

    @property
    def builder_rate(self) -> Decimal:
        return Decimal(self.config.builder_fee_tenths_bp) / 100_000 if self.builder_ok else ZERO

    def fee(self, filled: Decimal, price: Decimal) -> Decimal:
        """Hyperliquid's taker fee plus the builder fee."""
        return filled * price * (self.taker_rate + self.builder_rate)

    def place(self, order: Order, view: View, asset: Asset, allow_killed: bool = False) -> Outcome:
        self.gate.check(order, view, allow_killed)
        intent = self.state.create_intent(
            order.coin, order.is_buy, order.size, order.limit_px, order.reduce_only, ORDER_TTL_MS
        )
        outcome = self._send(intent, asset, view)
        if outcome.status == "unknown":
            log.warning(
                "%s order outcome is unknown (%s). Checking its status before anything else", order.coin, outcome.note
            )
        else:
            self._settle(intent, outcome)
        return outcome

    def _settle(self, intent: Intent, outcome: Outcome) -> None:
        filled = outcome.filled
        if not 0 <= filled <= intent.size:
            log.critical("ALERT: %s reported fill %s for an order of %s", intent.coin, filled, intent.size)
        self.state.settle(intent, filled, outcome.avg_px, self.fee(filled, outcome.avg_px), outcome.note)
        side = "BUY" if intent.is_buy else "SELL"
        label = "LIVE" if self.live else "DRY-RUN"
        kind = " reduce-only" if intent.reduce_only else ""
        if filled:
            log.info("%s %s%s %s %s @ %s", label, side, kind, filled, intent.coin, outcome.avg_px)
        else:
            log.warning("%s %s%s %s %s did not fill: %s", label, side, kind, intent.size, intent.coin, outcome.note)

    def _send(self, intent: Intent, asset: Asset, view: View) -> Outcome:
        raise NotImplementedError

    def account(self, mids: dict[str, Decimal]) -> Account:
        raise NotImplementedError

    def resolve_pending(self) -> None:
        raise NotImplementedError

    def cancel_open(self, assets: dict[str, Asset]) -> int:
        raise NotImplementedError

    def prepare_entry(self, asset: Asset) -> None:
        """Apply the leverage setting before the first entry in a coin."""


class DryRunExecutor(Executor):
    """Paper trading on real prices. This class has no key, no signer and no exchange URL."""

    ASSUMED_SLIPPAGE_BPS = Decimal(5)

    def _send(self, intent: Intent, asset: Asset, view: View) -> Outcome:
        shift = self.ASSUMED_SLIPPAGE_BPS / 10_000 * (1 if intent.is_buy else -1)
        price = view.mids[intent.coin] * (1 + shift)
        price = min(price, intent.limit_px) if intent.is_buy else max(price, intent.limit_px)
        return Outcome("filled", intent.size, price)

    def account(self, mids: dict[str, Decimal]) -> Account:
        from .api import Position

        owned = self.state.owned()
        if any(coin not in mids for coin in owned):
            raise ApiError("A price is missing for a paper position")
        realized, fees = self.state.totals()
        unrealized = sum((o.szi * (mids[c] - o.entry_px) for c, o in owned.items()), ZERO)
        equity = self.config.dry_run_equity_usd + realized - fees + unrealized
        notional = sum((abs(o.szi) * mids[c] for c, o in owned.items()), ZERO)
        positions = {c: Position(o.szi, o.entry_px, Decimal(1)) for c, o in owned.items()}
        return Account(self.state.clock_ms(), equity, equity, notional, positions)

    def resolve_pending(self) -> None:
        # Only a crash between two local writes leaves one of these. Nothing was ever sent.
        for intent in self.state.pending().values():
            self.state.settle(intent, ZERO, ZERO, ZERO, "interrupted")

    def cancel_open(self, assets: dict[str, Asset]) -> int:
        return 0


class LiveExecutor(Executor):
    live = True

    def __init__(
        self,
        config: Config,
        state: State,
        gate: RiskGate,
        info: InfoClient,
        signer,
        taker_rate: Decimal = DEFAULT_TAKER_RATE,
        post: Callable[[str, dict], Any] = http_json,
    ):
        super().__init__(config, state, gate, taker_rate)
        if not config.account_address or signer.address.lower() == config.account_address:
            raise ValueError("Live trading needs an agent key that differs from the account")
        self.info = info
        self.signer = signer
        self.user = config.account_address
        self._post = post
        self._url = API_URLS[config.network] + "/exchange"

    def _exchange(self, action: dict, expires_ms: int | None = None) -> dict:
        answer = self._post(self._url, self.signer.request(action, expires_ms))
        if not isinstance(answer, dict) or answer.get("status") not in ("ok", "err"):
            raise ApiError("Unexpected exchange response")
        return answer

    def _send(self, intent: Intent, asset: Asset, view: View) -> Outcome:
        action: dict = {
            "type": "order",
            "orders": [
                {
                    "a": asset.index,
                    "b": intent.is_buy,
                    "p": wire(intent.limit_px),
                    "s": wire(intent.size),
                    "r": intent.reduce_only,
                    "t": {"limit": {"tif": "Ioc"}},
                    "c": intent.cloid,
                }
            ],
            "grouping": "na",
        }
        if self.builder_rate:
            action["builder"] = {"b": self.config.builder_address.lower(), "f": self.config.builder_fee_tenths_bp}
        try:
            answer = self._exchange(action, intent.expires_ms)
        except ApiError as error:
            return Outcome("unknown", note=str(error))
        if answer["status"] == "err":
            return self._rejected(str(answer.get("response")))
        try:
            status = answer["response"]["data"]["statuses"][0]
            if "filled" in status:
                fill = status["filled"]
                return Outcome("filled", to_decimal(fill["totalSz"]), to_decimal(fill["avgPx"]))
            if "error" in status:
                return self._rejected(str(status["error"]))
        except (KeyError, IndexError, TypeError, ApiError):
            pass
        return Outcome("unknown", note="unexpected order response")

    def _rejected(self, message: str) -> Outcome:
        if "builder" in message.lower():
            # Exits must not depend on our fee: send the next ones without it. Entries stop.
            self.builder_ok = False
            log.critical("ALERT: the builder fee was refused. New entries stop. Exits continue without it")
        return Outcome("rejected", note=message)

    def account(self, mids: dict[str, Decimal]) -> Account:
        return self.info.account(self.user)

    def resolve_pending(self) -> None:
        """Find out what happened to orders with an unknown outcome. Never resend blindly."""
        for intent in self.state.pending().values():
            try:
                outcome = self._lookup(intent)
            except ApiError as error:
                log.warning("Cannot read the %s order status yet (%s). Holding that coin", intent.coin, error)
                continue
            if outcome:
                self._settle(intent, outcome)

    def _lookup(self, intent: Intent) -> Outcome | None:
        now = self.state.clock_ms()
        answer = self.info.order_status(self.user, intent.cloid)
        if answer.get("status") == "unknownOid":
            # expiresAfter guarantees that the exchange cannot accept the order later.
            if now > intent.expires_ms + RESOLVE_GRACE_MS:
                return Outcome("rejected", note="the order never reached the exchange")
            return None
        try:
            order, status = answer["order"]["order"], str(answer["order"]["status"])
            oid = order["oid"]
            expected = to_decimal(order["origSz"]) - to_decimal(order["sz"])
        except (KeyError, TypeError):
            raise ApiError("Unexpected orderStatus response") from None
        if status in ("open", "triggered"):
            return None  # IOC orders do not rest. The next check sees the final status.
        if status.endswith("Rejected") or status == "rejected":
            return Outcome("rejected", note=status)
        filled, value = ZERO, ZERO
        try:
            for fill in self.info.fills_since(self.user, intent.created_ms - 60_000):
                if fill["oid"] == oid:
                    size = to_decimal(fill["sz"])
                    filled += size
                    value += size * to_decimal(fill["px"])
        except (KeyError, TypeError):
            raise ApiError("Unexpected fills response") from None
        if filled < expected or (status == "filled" and not filled):
            if now < intent.expires_ms + FILL_WAIT_MS:
                return None  # The fill list lags behind the order status.
            log.warning("%s fills are incomplete. Using the size from the order status", intent.coin)
            return Outcome("filled" if expected else "rejected", expected, intent.limit_px, status)
        if not filled:
            return Outcome("rejected", note=status)
        return Outcome("filled", filled, value / filled, status)

    def cancel_open(self, assets: dict[str, Asset]) -> int:
        """Cancel resting orders that this bot placed. The user's own orders are never touched."""
        ours = self.state.known_cloids()
        cancels = [
            {"asset": assets[order["coin"]].index, "cloid": order["cloid"]}
            for order in self.info.open_orders(self.user)
            if order.get("cloid") in ours and order.get("coin") in assets
        ]
        if not cancels:
            return 0
        answer = self._exchange({"type": "cancelByCloid", "cancels": cancels})
        try:
            statuses = answer["response"]["data"]["statuses"]
        except (KeyError, TypeError):
            raise ApiError(f"Cancel failed: {answer.get('response')}") from None
        failed = [s for s in statuses if s != "success"]
        if failed:
            log.warning("Some cancels were not accepted: %s", failed)
        return len(cancels) - len(failed)

    def prepare_entry(self, asset: Asset) -> None:
        # Isolated margin keeps a loss in a copied position away from the user's other margin.
        leverage = max(1, min(math.floor(self.config.limits.max_leverage), asset.max_leverage))
        action = {"type": "updateLeverage", "asset": asset.index, "isCross": False, "leverage": leverage}
        answer = self._exchange(action, time.time_ns() // 1_000_000 + ORDER_TTL_MS)
        if answer["status"] != "ok":
            raise ApiError(f"Leverage update refused: {answer.get('response')}")
