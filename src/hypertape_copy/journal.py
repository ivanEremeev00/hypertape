"""Book the account's own fill and funding history, and prove that nothing is missing.

Each Hyperliquid fill states the position it started from. Linking every fill to the one before
gives an unbroken chain, so a hand trade or liquidation between two reads cannot pass unnoticed.
"""

import logging
from decimal import Decimal

from .api import Account, ApiError, InfoClient, to_decimal
from .constants import BUILDER_FEE_TENTHS_BP, DEFAULT_TAKER_RATE
from .state import CLOID_PREFIX, ZERO, Intent, State, StateError, day_start

log = logging.getLogger("hypertape_copy")
OVERLAP_MS = 120_000
FUNDING_EVERY_MS = 600_000
FUNDING_OVERLAP_MS = 7_200_000
CLOCK_SLACK_MS = 60_000
SETTLE_MS = 120_000  # how long the fill list may lag behind the account
FUNDING_MAX_AGE_MS = 7_200_000


class UnknownBotTrades(StateError):
    """The exchange shows bot orders from today that this database does not know."""


def attribute(owned: Decimal, account: Decimal, change: Decimal) -> Decimal:
    """The bot's part of a fill it did not order. Hand trades use up the manual part first."""
    if owned * change >= 0:
        return ZERO
    manual = abs(account - owned) if (account - owned) * owned > 0 else ZERO
    part = min(abs(owned), max(ZERO, abs(change) - manual))
    return -part if owned > 0 else part


class Journal:
    """The live journal.

    broken: coins with a bot position or order whose history cannot be explained right now.
    frozen: broken coins, and manual ones whose latest fills are not listed yet. Neither is traded.
    """

    def __init__(self, state: State, info: InfoClient, user: str):
        self.state = state
        self.info = info
        self.user = user
        self.broken: set[str] = set()
        self.frozen: set[str] = set()
        self._since: dict[str, int] = {}

    @property
    def complete(self) -> bool:
        """Today's PnL is fully known. Entries need this. Exits do not."""
        funding_age = self.state.clock_ms() - int(self.state.get("funding_read_ms", "0"))
        return not self.broken and self.state.day_is_current() and funding_age <= FUNDING_MAX_AGE_MS

    def _tracked(self) -> set[str]:
        return set(self.state.owned()) | set(self.state.pending())

    def _start(self, own: Account) -> None:
        """First use of this database: everything open now is manual."""
        with self.state.transaction():
            for coin, position in own.positions.items():
                self.state.set_account_size(coin, position.szi)
            self.state.put("epoch_ms", own.time_ms)
            self.state.put("fills_ms", own.time_ms)
            self.state.put("funding_ms", own.time_ms)
            self.state.open_day(day_start(self.state.clock_ms()), ZERO)

    def sync(self, own: Account, assets, force: bool = False) -> None:
        """Book new history. Afterwards every coin not in broken matches the account snapshot."""
        if self.state.get("epoch_ms") is None:
            self._start(own)
        first = self.state.get("scanned") is None
        new_day = not self.state.day_is_current()
        if first or force or new_day or self.broken or self.state.pending() or self._differs(own):
            self._sync_fills(own, assets, first)
        try:
            if self.state.clock_ms() - int(self.state.get("funding_read_ms", "0")) > FUNDING_EVERY_MS or new_day:
                self._sync_funding()
            if not self.state.day_is_current():
                self._open_day()
        except ApiError as error:  # exits must not wait for this
            log.warning("Today's PnL is not fully known yet (%s). New entries wait", error)

    def _differs(self, own: Account) -> set[str]:
        sizes = self.state.account_sizes()
        return {coin for coin in sizes.keys() | own.positions.keys() if sizes.get(coin, ZERO) != own.size(coin)}

    def _sync_fills(self, own: Account, assets, first: bool) -> None:
        state = self.state
        epoch, cursor = int(state.get("epoch_ms")), int(state.get("fills_ms"))
        midnight = day_start(state.clock_ms())
        since = min(midnight, cursor) if first else cursor
        rows = self.info.fills_since(self.user, max(0, since - OVERLAP_MS))
        broken: set[str] = set()
        with state.transaction():
            for row in rows:
                try:
                    coin, time_ms, key = row["coin"], int(row["time"]), f"{row['tid']}:{row['oid']}"
                    cloid = row.get("cloid")
                    size, price = to_decimal(row["sz"]), to_decimal(row["px"])
                    start, fee = to_decimal(row["startPosition"]), to_decimal(row["fee"])
                    change = {"B": size, "A": -size}[row["side"]]
                except (KeyError, TypeError, ValueError):
                    raise ApiError("Unexpected fill format") from None
                if coin not in assets or state.has_fill(key):
                    continue  # spot, or a market outside the main perps exchange
                if str(cloid).startswith(CLOID_PREFIX) and not state.intent(cloid) and time_ms >= midnight:
                    raise UnknownBotTrades(
                        "Hyperliquid shows bot trades from today that this computer has no record of. Its history was "
                        "reset or restored, or another bot trades this account. Today's loss is unknown"
                    )
                if time_ms <= epoch or coin in broken:
                    continue
                if not self._book(key, coin, time_ms, price, change, fee, start, cloid):
                    broken.add(coin)
                    cursor = min(cursor, time_ms)
                elif not broken:
                    cursor = max(cursor, time_ms)
            state.put("fills_ms", cursor)
            state.put("scanned", 1)
        self._freeze(own, broken)

    def _freeze(self, own: Account, broken: set[str]) -> None:
        """Hold every coin that does not add up. Usually the fill list is only a moment behind."""
        state, now = self.state, self.state.clock_ms()
        frozen = broken | self._differs(own)
        self._since = {coin: self._since.get(coin, now) for coin in frozen}
        tracked = self._tracked()
        for coin in [coin for coin in frozen if now - self._since[coin] > SETTLE_MS]:
            if coin not in tracked:
                state.set_account_size(coin, own.size(coin))  # not ours: accept what the account shows
                frozen.discard(coin)
            elif state.halt("history", f"the {coin} position does not match the account's fill history"):
                log.critical(
                    "ALERT: the %s position does not match the fill history. The bot leaves it alone. Check it by hand, "
                    "then run: hypertape-copy resume --release %s", coin, coin,
                )  # fmt: skip
        self.frozen, self.broken = frozen, frozen & tracked

    def _book(
        self, key: str, coin: str, time_ms: int, price: Decimal, change: Decimal, fee: Decimal, start: Decimal,
        cloid: str | None,
    ) -> bool:  # fmt: skip
        """Book one fill. False means the chain is broken or the fill contradicts our order."""
        state = self.state
        if start != state.account_sizes().get(coin, ZERO) and coin in self._tracked():
            return False
        after, owned = start + change, state.owned_size(coin)
        intent = state.intent(cloid)
        ours = intent is not None and intent.status != "released"
        if ours:
            problem = self._contradiction(intent, coin, time_ms, change)
            if problem:
                self._halt(f"a {coin} fill contradicts our order: {problem}")
                return False
            part = change
        else:
            part = attribute(owned, start, change)
        share = fee * abs(part) / abs(change)
        state.book_fill(key, coin, time_ms, price, change, part, share, after, cloid)
        held = state.owned_size(coin)
        if part and not ours:
            state.shrink_target(coin, held)
            log.warning("ALERT: %s was reduced outside the bot. The bot now owns %s", coin, held)
        # Our order can net against a hand trade made in the same instant. Then nothing of ours is left to manage.
        left = ZERO if held * after <= 0 else (min(abs(held), abs(after)) * (1 if held > 0 else -1))
        if left != held:
            state.book_fill(f"{key}:net", coin, time_ms, price, ZERO, left - held, ZERO, after)
            state.shrink_target(coin, left)
            log.critical("ALERT: a hand trade in %s collided with a bot order. The bot now owns %s", coin, left)
        return True

    @staticmethod
    def _contradiction(intent: Intent, coin: str, time_ms: int, change: Decimal) -> str | None:
        if coin != intent.coin or (change > 0) != intent.is_buy:
            return "wrong market or side"
        if intent.filled + abs(change) > intent.size:
            return "more was filled than ordered"
        if not intent.created_ms - CLOCK_SLACK_MS <= time_ms <= intent.expires_ms + CLOCK_SLACK_MS:
            return "wrong time"
        return None

    def _halt(self, detail: str) -> None:
        if self.state.halt("contradiction", detail):
            log.critical("ALERT: %s. New entries stop. Check your account, then run: hypertape-copy resume", detail)

    def _sync_funding(self) -> None:
        state = self.state
        cursor = int(state.get("funding_ms"))
        start = max(int(state.get("epoch_ms")), cursor - FUNDING_OVERLAP_MS)
        with state.transaction():
            for key, coin, time_ms, amount in self._funding(start):
                if amount:
                    state.book_funding(key, coin, time_ms, amount)
                cursor = max(cursor, time_ms)
            state.put("funding_ms", cursor)
            state.put("funding_read_ms", state.clock_ms())

    def _funding(self, start: int):
        """The bot's share of each payment, by the size it owned at that moment. Negative means paid."""
        for row in self.info.funding_since(self.user, start):
            try:
                delta, time_ms = row["delta"], int(row["time"])
                coin, size, amount = delta["coin"], to_decimal(delta["szi"]), to_decimal(delta["usdc"])
            except (KeyError, TypeError, ValueError):
                raise ApiError("Unexpected funding format") from None
            owned = self.state.last_fill(coin, time_ms)[0]
            share = min(Decimal(1), owned / size) if owned * size > 0 else ZERO
            yield f"{time_ms}:{coin}", coin, time_ms, amount * share

    def _open_day(self) -> None:
        """Value the position held at 00:00 UTC at the price of that minute."""
        state = self.state
        midnight = day_start(state.clock_ms())
        if midnight < int(state.get("day_ms")):
            raise ApiError("This computer's clock went backwards")
        if self.broken:
            return
        state.open_day(midnight, self._value_at(midnight))

    def _value_at(self, time_ms: int) -> Decimal:
        state = self.state
        cash, sizes = ZERO, {}
        for row in state.db.execute("SELECT coin, px, bot_change, bot_fee FROM fills WHERE time_ms < ?", (time_ms,)):
            change = Decimal(row["bot_change"])
            sizes[row["coin"]] = sizes.get(row["coin"], ZERO) + change
            cash -= change * Decimal(row["px"]) + Decimal(row["bot_fee"])
        for row in state.db.execute("SELECT amount FROM funding WHERE time_ms < ?", (time_ms,)):
            cash += Decimal(row["amount"])
        return cash + sum((size * self.info.price_at(coin, time_ms) for coin, size in sizes.items() if size), ZERO)


class PaperJournal(Journal):
    """Dry-run: fills are booked by the paper executor, and funding is estimated from public rates."""

    def __init__(self, state: State, info: InfoClient):
        super().__init__(state, info, "")

    def _differs(self, own: Account) -> set[str]:
        return set()

    def _sync_fills(self, own: Account, assets, first: bool) -> None:
        self.state.put("scanned", 1)

    def _funding(self, start: int):
        recent = self.state.db.execute("SELECT DISTINCT coin FROM fills WHERE time_ms >= ?", (start,)).fetchall()
        for coin in sorted(set(self.state.owned()) | {row["coin"] for row in recent}):
            for row in self.info.funding_rates(coin, start):
                try:
                    time_ms, rate = int(row["time"]), to_decimal(row["fundingRate"])
                except (KeyError, TypeError, ValueError):
                    raise ApiError("Unexpected funding format") from None
                size, price = self.state.last_fill(coin, time_ms)
                yield f"{time_ms}:{coin}", coin, time_ms, -size * price * rate


def paper_fee(size: Decimal, price: Decimal) -> Decimal:
    """Hyperliquid's base taker fee plus the builder fee."""
    return size * price * (DEFAULT_TAKER_RATE + Decimal(BUILDER_FEE_TENTHS_BP) / 100_000)
