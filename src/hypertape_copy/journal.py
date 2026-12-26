"""Book the account's own fill and funding history, and prove that nothing is missing.

Each Hyperliquid fill states the position it started from. Linking every fill to the one before
gives an unbroken chain, so a hand trade or liquidation between two reads cannot pass unnoticed.
"""

import logging
from decimal import Decimal

from .api import Account, ApiError, InfoClient, to_decimal
from .constants import BUILDER_FEE_TENTHS_BP, DEFAULT_TAKER_RATE
from .state import CLOID_PREFIX, FUNDING_WINDOW_MS, HOUR_MS, ZERO, Intent, State, day_start

log = logging.getLogger("hypertape_copy")
OVERLAP_MS = 120_000
FUNDING_EVERY_MS = 600_000
FUNDING_OVERLAP_MS = 7_200_000
CLOCK_SLACK_MS = 60_000
SETTLE_MS = 120_000  # how long the fill list may lag behind the account
FUNDING_DELAY_MS = 5_000  # payments appear within a second after the full hour
FUNDING_RETRY_MS = 10_000
SMALLEST_FUNDING = Decimal("0.000001")  # USDC has six decimals, so less than this is never charged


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
        self._assets: dict = {}
        self._now_ms = 0  # the later of this computer's and the exchange's clock
        self._funding_try = 0

    @property
    def complete(self) -> bool:
        """Today's PnL is fully known. Entries need this. Exits do not."""
        state = self.state
        return (
            not self.broken
            and state.day_is_current()
            and not state.get("lost_open")
            and not state.history_lost_today()
            and int(state.get("funding_hour", "0")) >= self._now_ms // HOUR_MS * HOUR_MS
        )

    def _tracked(self) -> set[str]:
        return set(self.state.owned()) | set(self.state.pending())

    def _start(self, own: Account) -> None:
        """First use of this database: everything open now is manual, once the user has confirmed that."""
        with self.state.transaction():  # all or nothing: an interrupted start must begin again
            for coin, position in own.positions.items():
                self.state.set_account_size(coin, position.szi, position.entry_px)
            self.state.put("epoch_ms", own.time_ms)
            self.state.put("fills_ms", own.time_ms)
            self.state.put("funding_ms", own.time_ms)
            self.state.open_day(day_start(self.state.clock_ms()), ZERO)
            if own.positions and not self.state.get("lost_ms"):
                # Fill history is limited, so no search could prove that an earlier run did not open these.
                self._lose_history("This account holds positions, and this computer has no record of who opened them")

    def sync(self, own: Account, assets, force: bool = False) -> None:
        """Book new history. Afterwards every coin not in broken matches the account snapshot."""
        self._assets, self._now_ms = assets, max(self.state.clock_ms(), own.time_ms)
        if self.state.get("lost"):
            self._lose_history(self.state.get("lost"))
        if self.state.get("epoch_ms") is None:
            self._start(own)
        first = self.state.get("scanned") is None
        new_day = not self.state.day_is_current()
        if first or force or new_day or self.broken or self.state.pending() or self._differs(own):
            self._sync_fills(own, assets, first)
        try:
            if self.state.clock_ms() - int(self.state.get("funding_read_ms", "0")) > FUNDING_EVERY_MS or new_day:
                self._sync_funding()
            self._settle_hours()
            if not self.state.day_is_current():
                self._open_day()
        except ApiError as error:  # exits must not wait for this
            log.warning("Today's PnL is not fully known yet (%s). New entries wait", error)

    def _differs(self, own: Account) -> set[str]:
        """Coins where the account does not look the way the booked fills say it should.

        For the bot's coins the average entry price must fit too. A position that was closed and
        opened again by hand can have the same size before its fills are listed.
        """
        sizes, entries = self.state.account_sizes(), self.state.account_entries()
        out = {coin for coin in sizes.keys() | own.positions.keys() if sizes.get(coin, ZERO) != own.size(coin)}
        for coin in self._tracked() & own.positions.keys() - out:
            asset, shown = self._assets.get(coin), own.positions[coin].entry_px
            if asset and abs(shown - entries[coin]) > 2 * asset.price_unit:  # shown is cut off after that digit
                out.add(coin)
        return out

    def _lose_history(self, reason: str) -> None:
        with self.state.transaction():
            self.state.lose_history()
            self.state.halt("lost_history", reason)
        log.critical(
            "ALERT: %s. Today's loss and the origin of open positions are unknown. New entries stop for the rest of the "
            "UTC day, and until you check the account and run: hypertape-copy resume --accept-lost-history", reason
        )  # fmt: skip

    def _sync_fills(self, own: Account, assets, first: bool) -> None:
        state = self.state
        epoch, cursor = int(state.get("epoch_ms")), int(state.get("fills_ms"))
        midnight = day_start(state.clock_ms())
        since = min(midnight, cursor) if first else cursor
        lost_ms, lost = int(state.get("lost_ms", "0")), False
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
                if str(cloid).startswith(CLOID_PREFIX) and time_ms > lost_ms and not state.intent(cloid):
                    lost = lost or time_ms > epoch or time_ms >= midnight
                if time_ms <= epoch or coin in broken:
                    continue
                if not self._book(key, coin, time_ms, price, change, fee, start, cloid):
                    broken.add(coin)
                    cursor = min(cursor, time_ms)
                elif not broken:
                    cursor = max(cursor, time_ms)
            state.put("fills_ms", cursor)
            state.put("scanned", 1)
            if lost:
                self._lose_history(
                    "Hyperliquid shows bot trades that this computer has no record of. The history was reset or "
                    "restored, or another bot trades this account"
                )
        self._freeze(own, broken)

    def _freeze(self, own: Account, broken: set[str]) -> None:
        """Hold every coin that does not add up. Usually the fill list is only a moment behind."""
        state, now = self.state, self.state.clock_ms()
        frozen = broken | self._differs(own)
        self._since = {coin: self._since.get(coin, now) for coin in frozen}
        tracked = self._tracked()
        for coin in [coin for coin in frozen if now - self._since[coin] > SETTLE_MS]:
            if coin not in tracked:
                entry = own.positions[coin].entry_px if coin in own.positions else ZERO
                state.set_account_size(coin, own.size(coin), entry)  # not ours: accept what the account shows
                frozen.discard(coin)
            elif state.halt("history", f"the {coin} position does not match the account's fill history"):
                log.critical(
                    "ALERT: the %s position does not match the fill history. The bot leaves it alone. Check it by hand, "
                    "then run: hypertape-copy resume --release %s", coin, coin,
                )  # fmt: skip
        self.frozen, self.broken = frozen, frozen & tracked
        for coin in own.positions.keys() - frozen:  # start from the shown price again, so rounding cannot add up
            state.set_account_size(coin, own.size(coin), own.positions[coin].entry_px)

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

    def _sync_funding(self, since: int | None = None) -> None:
        state = self.state
        cursor = int(state.get("funding_ms"))
        start = cursor - FUNDING_OVERLAP_MS
        start = max(int(state.get("epoch_ms")), start if since is None else min(start, since))
        with state.transaction():
            for key, coin, time_ms, amount in self._funding(start):
                state.book_funding(key, coin, time_ms, amount)
                cursor = max(cursor, time_ms)
            state.put("funding_ms", cursor)
            state.put("funding_read_ms", state.clock_ms())

    def _settle_hours(self) -> None:
        """Funding is due on the full hour. Entries wait until today's payments for all that the bot held are booked.

        A fill that turns up late moves funding_hour back, so the hours after it are checked again.
        """
        state, now = self.state, self._now_ms
        last = now // HOUR_MS * HOUR_MS
        first = max(int(state.get("funding_hour", "0")) + HOUR_MS, day_start(now))
        due = [(hour, *item) for hour in range(first, last + 1, HOUR_MS) for item in state.funding_due(hour).items()]
        if due:
            if now < max(last + FUNDING_DELAY_MS, self._funding_try + FUNDING_RETRY_MS):
                return
            self._funding_try = now
            self._sync_funding(first)
            for hour, coin, value in due:
                if not state.has_funding(coin, hour) and not self._never_charged(coin, hour, value):
                    log.info("Waiting for a %s funding payment before any new entry", coin)
                    return
        state.put("funding_hour", max(last, first - HOUR_MS))

    def _never_charged(self, coin: str, hour: int, value: Decimal) -> bool:
        """No payment is listed. That is fine only if the public rate says it rounds to nothing."""
        try:
            rates = [
                to_decimal(row["fundingRate"])
                for row in self.info.funding_rates(coin, hour)
                if hour <= int(row["time"]) < hour + HOUR_MS
            ]
        except (KeyError, TypeError, ValueError):
            raise ApiError("Unexpected funding format") from None
        return bool(rates) and abs(value * rates[0]) < SMALLEST_FUNDING

    def _funding(self, start: int):
        """The bot's share of each payment. Negative means paid.

        A fill can carry the same time as the payment. The charged size then tells which of them came first.
        If it does not, the share that is worst for the bot counts.
        """
        for row in self.info.funding_since(self.user, start):
            try:
                delta, time_ms = row["delta"], int(row["time"])
                coin, size, amount = delta["coin"], to_decimal(delta["szi"]), to_decimal(delta["usdc"])
            except (KeyError, TypeError, ValueError):
                raise ApiError("Unexpected funding format") from None
            hour = time_ms // HOUR_MS * HOUR_MS
            held = self.state.held_between(coin, hour, max(time_ms, hour + FUNDING_WINDOW_MS))
            sizes = [owned for owned, account, _ in held if account == size] or [owned for owned, _, _ in held]
            shares = [min(Decimal(1), owned / size) if owned * size > 0 else ZERO for owned in sizes]
            yield f"{time_ms}:{coin}", coin, time_ms, min((amount * share for share in shares), default=ZERO)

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

    def _lose_history(self, reason: str) -> None:
        self.state.put("lost", "")  # paper money: starting over is fine

    def _never_charged(self, coin: str, hour: int, value: Decimal) -> bool:
        return False  # the estimate itself comes from the public rate, so it must be there

    def _funding(self, start: int):
        recent = self.state.db.execute("SELECT DISTINCT coin FROM fills WHERE time_ms >= ?", (start,)).fetchall()
        for coin in sorted(set(self.state.owned()) | {row["coin"] for row in recent}):
            for row in self.info.funding_rates(coin, start):
                try:
                    time_ms, rate = int(row["time"]), to_decimal(row["fundingRate"])
                except (KeyError, TypeError, ValueError):
                    raise ApiError("Unexpected funding format") from None
                held = self.state.held_between(coin, time_ms, time_ms)
                size, _, price = held[-1] if held else (ZERO, ZERO, ZERO)
                yield f"{time_ms}:{coin}", coin, time_ms, -size * price * rate


def paper_fee(size: Decimal, price: Decimal) -> Decimal:
    """Hyperliquid's base taker fee plus the builder fee."""
    return size * price * (DEFAULT_TAKER_RATE + Decimal(BUILDER_FEE_TENTHS_BP) / 100_000)
