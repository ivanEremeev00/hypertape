"""Order execution. place() is the only way to send an order, and it always asks the risk gate."""

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .api import CRITICAL, Account, ApiError, Asset, InfoClient, Position, http_json, to_decimal, wire
from .config import Config
from .constants import API_URLS, BUILDER_ADDRESS, BUILDER_FEE_TENTHS_BP
from .journal import CLOCK_SLACK_MS, SETTLE_MS, Journal, paper_fee
from .risk import Order, RiskGate, RiskRejected, View
from .state import CLOID_PREFIX, ZERO, Intent, State

log = logging.getLogger("hypertape_copy")
ORDER_TTL_MS = 15_000
RESOLVE_GRACE_MS = 10_000
# https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint, "Query order status"
RESTING = {"open", "triggered"}
CANCELED = {
    "canceled", "marginCanceled", "vaultWithdrawalCanceled", "openInterestCapCanceled", "selfTradeCanceled",
    "reduceOnlyCanceled", "siblingFilledCanceled", "delistedCanceled", "liquidatedCanceled", "scheduledCancel",
}  # fmt: skip
REJECTED = {
    "rejected", "tickRejected", "minTradeNtlRejected", "perpMarginRejected", "reduceOnlyRejected", "badAloPxRejected",
    "iocCancelRejected", "badTriggerPxRejected", "marketOrderNoLiquidityRejected",
    "positionIncreaseAtOpenInterestCapRejected", "positionFlipAtOpenInterestCapRejected",
    "tooAggressiveAtOpenInterestCapRejected", "openInterestIncreaseRejected", "insufficientSpotBalanceRejected",
    "oracleRejected", "perpMaxPositionRejected",
}  # fmt: skip
CONFIRM_MS = 5_000  # an order counts as never executed only after two checks this far apart


@dataclass(frozen=True)
class Outcome:
    """The exchange's answer. It never changes a live position: only booked fills do."""

    status: str  # filled, rejected or unknown
    filled: Decimal = ZERO
    avg_px: Decimal = ZERO
    note: str = ""


class Executor:
    live = False

    def __init__(self, config: Config, state: State, gate: RiskGate):
        self.config = config
        self.state = state
        self.gate = gate
        self.builder_ok = True
        self.refused: str | None = None  # why this agent may never sign again

    def signing_problem(self) -> str | None:
        """Why nothing may be signed any more, or None."""
        return self.refused

    def place(self, order: Order, view: View, asset: Asset, allow_killed: bool = False) -> Outcome:
        self.gate.check(order, view, allow_killed)
        intent = self.state.create_intent(
            order.coin, order.is_buy, order.size, order.limit_px, order.reduce_only, ORDER_TTL_MS
        )
        outcome = self._send(intent, asset, view, allow_killed)
        if outcome.status == "rejected":
            self.state.expect(intent.cloid, ZERO)
            self._finish(intent.cloid, outcome.note)
        elif outcome.status == "unknown":
            log.warning(
                "%s order outcome is unknown (%s). Checking its status before anything else", order.coin, outcome.note
            )
        return outcome

    def _finish(self, cloid: str, note: str = "") -> None:
        self.state.finish(cloid, note)
        intent = self.state.intent(cloid)
        text = f"{'LIVE' if self.live else 'DRY-RUN'} {'BUY' if intent.is_buy else 'SELL'}"
        text += " reduce-only" if intent.reduce_only else ""
        if intent.filled:
            log.info("%s %s %s @ %.6g", text, intent.filled, intent.coin, self.state.average_price(cloid))
        else:
            log.warning("%s %s %s did not fill: %s", text, intent.size, intent.coin, note or "no match")

    def _send(self, intent: Intent, asset: Asset, view: View, allow_killed: bool) -> Outcome:
        raise NotImplementedError

    def account(self, mids: dict[str, Decimal], verify: bool = False) -> Account:
        raise NotImplementedError

    def settle(self, own: Account, journal: Journal) -> None:
        """Close the books on orders whose fills are all in the journal."""
        raise NotImplementedError

    def open_orders(self) -> list[dict]:
        return []

    def cancel_open(self, assets: dict[str, Asset]) -> tuple[int, list[str]]:
        """Cancel resting orders of this bot. Return how many are still open afterwards.

        The coins listed next to it hold orders that look like the bot's but are not in its records.
        """
        return 0, []

    def prepare_entry(self, order: Order, view: View, asset: Asset) -> None:
        """Apply the leverage setting before the first entry in a coin."""


class DryRunExecutor(Executor):
    """Paper trading on real prices. This class has no key, no signer and no exchange URL."""

    ASSUMED_SLIPPAGE_BPS = Decimal(5)

    def _send(self, intent: Intent, asset: Asset, view: View, allow_killed: bool) -> Outcome:
        shift = self.ASSUMED_SLIPPAGE_BPS / 10_000 * (1 if intent.is_buy else -1)
        price = view.mids[intent.coin] * (1 + shift)
        price = min(price, intent.limit_px) if intent.is_buy else max(price, intent.limit_px)
        change = intent.size if intent.is_buy else -intent.size
        state = self.state
        with state.transaction():
            state.book_fill(
                intent.cloid, intent.coin, state.clock_ms(), price, change, change, paper_fee(intent.size, price),
                state.owned_size(intent.coin) + change, intent.cloid,
            )  # fmt: skip
            state.expect(intent.cloid, intent.size)
            self._finish(intent.cloid)
        return Outcome("filled", intent.size, price)

    def account(self, mids: dict[str, Decimal], verify: bool = False) -> Account:
        owned = self.state.owned()
        price = {coin: mids.get(coin, item.entry_px) for coin, item in owned.items()}
        equity = self.config.dry_run_equity_usd + (self.state.value(price) or ZERO)
        notional = sum((abs(o.szi) * price[c] for c, o in owned.items()), ZERO)
        positions = {c: Position(o.szi, o.entry_px, Decimal(1)) for c, o in owned.items()}
        return Account(self.state.clock_ms(), equity, equity, notional, positions)

    def settle(self, own: Account, journal: Journal) -> None:
        # Only a crash between two local writes leaves one of these. Nothing was ever sent.
        for intent in self.state.pending().values():
            self.state.expect(intent.cloid, ZERO)
            self._finish(intent.cloid, "interrupted")


class LiveExecutor(Executor):
    live = True

    def __init__(
        self,
        config: Config,
        state: State,
        gate: RiskGate,
        info: InfoClient,
        signer,
        post: Callable[[str, dict], Any] = http_json,
    ):
        super().__init__(config, state, gate)
        if not config.account_address or signer.address.lower() == config.account_address:
            raise ValueError("Live trading needs an agent key that differs from the account")
        self.info = info
        self.signer = signer
        self.valid_until_ms = 0  # end of the agent approval. Nothing is signed until it is set, or after it
        self.user = config.account_address
        self._post = post
        self._url = API_URLS[config.network] + "/exchange"
        self._unseen: dict[str, int] = {}  # when an order was first found to be unknown to the exchange

    def signing_problem(self) -> str | None:
        if not self.refused and self.state.clock_ms() >= self.valid_until_ms:
            self.refused = "the agent approval expired"
            log.critical("ALERT: the agent approval expired. Nothing more is signed. Manage open positions by hand")
        return self.refused

    def _exchange(self, action: dict, expires_ms: int | None = None) -> dict:
        """The only place that signs."""
        if self.signing_problem():
            raise ApiError(f"signing is off: {self.refused}")
        self.info.budget.charge(1)
        answer = self._post(self._url, self.signer.request(action, expires_ms))
        if not isinstance(answer, dict) or answer.get("status") not in ("ok", "err"):
            raise ApiError("Unexpected exchange response")
        return answer

    def _send(self, intent: Intent, asset: Asset, view: View, allow_killed: bool) -> Outcome:
        if self.signing_problem():
            return Outcome("rejected", note=f"not sent, {self.refused}")
        if not intent.reduce_only and not self.builder_ok:
            return Outcome("rejected", note="the builder fee is not approved")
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
        if self.builder_ok:
            action["builder"] = {"b": BUILDER_ADDRESS.lower(), "f": BUILDER_FEE_TENTHS_BP}
        try:
            self.gate.check_switch(intent.reduce_only, allow_killed)
            self.gate.check_fresh(view)
        except RiskRejected as error:
            return Outcome("rejected", note=f"not sent, {error}")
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
                filled, price = to_decimal(fill["totalSz"]), to_decimal(fill["avgPx"])
                self._expect(intent, filled)
                return Outcome("filled", filled, price)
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

    def _expect(self, intent: Intent, filled: Decimal) -> None:
        if 0 <= filled <= intent.size:
            self.state.expect(intent.cloid, filled)
        else:
            self._contradiction(intent, f"it reports {filled} filled for an order of {intent.size}")

    def _contradiction(self, intent: Intent, detail: str) -> None:
        """Leave the order unresolved, which freezes the coin and all entries, and halt."""
        if self.state.halt("contradiction", f"{intent.coin} order: {detail}"):
            log.critical(
                "ALERT: the exchange contradicts our %s order: %s. The bot leaves that coin alone. Check your account, "
                "then run: hypertape-copy resume --release %s", intent.coin, detail, intent.coin,
            )  # fmt: skip

    def account(self, mids: dict[str, Decimal], verify: bool = False) -> Account:
        return self.info.account(self.user, verify)

    def settle(self, own: Account, journal: Journal) -> None:
        for intent in self.state.pending().values():
            if intent.expected is None and intent.filled == intent.size:
                self.state.expect(intent.cloid, intent.size)  # the fills alone prove it
            elif intent.expected is None:
                try:
                    self._look_up(intent, own, journal)
                except ApiError as error:
                    log.warning("Cannot read the %s order status yet (%s). Holding that coin", intent.coin, error)
            intent = self.state.intent(intent.cloid)
            if intent.expected is None or intent.coin in journal.broken:
                continue
            if intent.filled == intent.expected:
                self._unseen.pop(intent.cloid, None)
                self._finish(intent.cloid)
            elif intent.filled > intent.expected:
                self._contradiction(intent, f"{intent.filled} was filled, but it reports {intent.expected}")
            elif self.state.clock_ms() > intent.expires_ms + SETTLE_MS:
                self._contradiction(intent, f"only {intent.filled} of {intent.expected} appears in the fill history")

    def _look_up(self, intent: Intent, own: Account, journal: Journal) -> None:
        """Find out what happened to an order with an unknown outcome. Never resend blindly."""
        now = self.state.clock_ms()
        with self.info.priority(CRITICAL):
            answer = self.info.order_status(self.user, intent.cloid)
        if answer.get("status") == "unknownOid":
            # expiresAfter rules out a late acceptance, but not an earlier fill that is not listed yet.
            # So account, fills and status must all agree, twice, on data from after the expiry.
            settled = min(now - RESOLVE_GRACE_MS, own.time_ms) > intent.expires_ms and intent.coin not in journal.frozen
            if not settled:
                self._unseen.pop(intent.cloid, None)
            elif now - self._unseen.setdefault(intent.cloid, now) >= CONFIRM_MS:
                self.state.expect(intent.cloid, intent.filled)
            return
        self._unseen.pop(intent.cloid, None)
        if answer.get("status") != "order":
            raise ApiError("Unexpected orderStatus response")
        try:
            order, status = answer["order"]["order"], str(answer["order"]["status"])
            size, left = to_decimal(order["origSz"]), to_decimal(order["sz"])
            same = (order["cloid"], order["coin"], order["side"], size) == (
                intent.cloid, intent.coin, "B" if intent.is_buy else "A", intent.size,
            )  # fmt: skip
            on_time = -CLOCK_SLACK_MS <= int(order["timestamp"]) - intent.created_ms <= ORDER_TTL_MS + CLOCK_SLACK_MS
        except (KeyError, TypeError, ValueError):
            raise ApiError("Unexpected orderStatus response") from None
        if not same or not on_time:
            self._contradiction(intent, "the order stored under its ID is a different one")
        elif status in RESTING:
            return
        elif (
            (status == "filled" and 0 <= left < size)
            or (status in CANCELED and 0 <= left <= size)
            or (status in REJECTED and left == size)
        ):
            self._expect(intent, size - left)
        else:  # guessing "not filled" here could buy the same thing twice
            self._contradiction(intent, f"status {status[:40]!r} does not fit {size - left} of {size} filled")

    def open_orders(self) -> list[dict]:
        return self.info.open_orders(self.user)

    def cancel_open(self, assets: dict[str, Asset]) -> tuple[int, list[str]]:
        """Cancel resting orders that are in this bot's records. Nobody else's order is touched.

        The ID prefix alone proves nothing: every installation of this bot uses it.
        """

        def split() -> tuple[list[dict], list[str]]:
            ours, unknown = [], set()
            for order in self.open_orders():
                intent = self.state.intent(order.get("cloid"))
                if intent and intent.coin == order.get("coin"):
                    ours.append(order)
                elif str(order.get("cloid")).startswith(CLOID_PREFIX):
                    unknown.add(str(order.get("coin")))
            return ours, sorted(unknown)

        found, unknown = split()
        cancels = [{"asset": assets[o["coin"]].index, "cloid": o["cloid"]} for o in found if o.get("coin") in assets]
        if not cancels:
            return len(found), unknown
        answer = self._exchange({"type": "cancelByCloid", "cancels": cancels})
        if answer["status"] != "ok":
            log.warning("Cancel refused: %s", answer.get("response"))
        found, unknown = split()  # the open orders themselves are the only proof
        return len(found), unknown

    def prepare_entry(self, order: Order, view: View, asset: Asset) -> None:
        # Isolated margin keeps a loss in a copied position away from the user's other margin.
        self.gate.check(order, view)
        self.state.count_action()
        leverage = max(1, min(math.floor(self.config.limits.max_leverage), asset.max_leverage))
        action = {"type": "updateLeverage", "asset": asset.index, "isCross": False, "leverage": leverage}
        self.gate.check_switch()
        self.gate.check_fresh(view)
        answer = self._exchange(action, self.state.clock_ms() + ORDER_TTL_MS)
        if answer["status"] != "ok":
            raise ApiError(f"Leverage update refused: {answer.get('response')}")
