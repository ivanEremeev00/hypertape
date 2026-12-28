"""Durable state in SQLite, plus the process locks.

Every fill of the account is booked once, in exchange order. Bot-owned size, PnL and fees are
derived from those booked fills only, never from an order reply or a position snapshot.
"""

import hashlib
import json
import os
import pwd
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .config import write_private

ZERO = Decimal(0)
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
FUNDING_WINDOW_MS = 1_000  # funding is charged within this time after the full hour
VERSION = 7
# Client order IDs start with "HTPC". The bot can recognize its own orders even without its database.
CLOID_PREFIX = "0x48545043"
# Fixed per OS user. It is not configurable, so another config cannot start with a clean loss history.
DATA_DIR = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "hypertape-copy"

TRIGGERED_EXITS = """CREATE TABLE triggered_exits (
  coin TEXT PRIMARY KEY, blocked_side TEXT NOT NULL, reason TEXT NOT NULL, trigger_pct TEXT NOT NULL,
  triggered_ms INTEGER NOT NULL)"""
SCHEMA = f"""{TRIGGERED_EXITS};
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE owned (coin TEXT PRIMARY KEY, szi TEXT NOT NULL, entry_px TEXT NOT NULL);
CREATE TABLE account_positions (coin TEXT PRIMARY KEY, szi TEXT NOT NULL, entry_px TEXT NOT NULL);
CREATE TABLE coin_factors (coin TEXT PRIMARY KEY, factor TEXT NOT NULL);
CREATE TABLE leader_positions (
  leader TEXT NOT NULL, coin TEXT NOT NULL, szi TEXT NOT NULL, baseline TEXT NOT NULL,
  target TEXT NOT NULL, changed_ms INTEGER NOT NULL, filled TEXT NOT NULL, additions TEXT NOT NULL,
  PRIMARY KEY (leader, coin));
CREATE TABLE fills (
  key TEXT PRIMARY KEY, seq INTEGER NOT NULL, coin TEXT NOT NULL, time_ms INTEGER NOT NULL, px TEXT NOT NULL,
  change TEXT NOT NULL, bot_change TEXT NOT NULL, bot_fee TEXT NOT NULL, owned_after TEXT NOT NULL,
  account_after TEXT NOT NULL, cloid TEXT);
CREATE INDEX fills_coin ON fills (coin, seq);
CREATE TABLE funding (key TEXT PRIMARY KEY, coin TEXT NOT NULL, time_ms INTEGER NOT NULL, amount TEXT NOT NULL);
CREATE TABLE intents (
  cloid TEXT PRIMARY KEY, seq INTEGER NOT NULL, coin TEXT NOT NULL, is_buy INTEGER NOT NULL,
  size TEXT NOT NULL, limit_px TEXT NOT NULL, reduce_only INTEGER NOT NULL, created_ms INTEGER NOT NULL,
  expires_ms INTEGER NOT NULL, status TEXT NOT NULL, expected TEXT, filled TEXT NOT NULL DEFAULT '0',
  note TEXT NOT NULL DEFAULT '');
CREATE UNIQUE INDEX one_pending_per_coin ON intents (coin) WHERE status = 'pending';
CREATE TABLE actions (created_ms INTEGER NOT NULL);
CREATE INDEX actions_created ON actions (created_ms);
"""


class StateError(RuntimeError):
    pass


class AlreadyRunning(StateError):
    pass


def kill_file() -> Path:
    """One stop signal for every bot of this OS user. It needs no config to find or write."""
    return DATA_DIR / "KILL"


@contextmanager
def file_lock(*names: str, wait_s: float = 0):
    """Hold exclusive locks. The OS drops them when the process ends or crashes."""
    import fcntl

    folder = DATA_DIR / "locks"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.monotonic() + wait_s
    handles = []
    try:
        for name in sorted(set(names)):
            path = folder / (hashlib.sha256(name.encode()).hexdigest()[:32] + ".lock")
            handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            handles.append(handle)
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise AlreadyRunning("Another hypertape-copy process already uses this account") from None
                    time.sleep(0.1)
        yield
    finally:
        for handle in handles:
            os.close(handle)


@dataclass(frozen=True)
class Owned:
    szi: Decimal
    entry_px: Decimal


@dataclass(frozen=True)
class LeaderRow:
    """One leader's size, the part we do not copy, and the size it contributes to our position."""

    leader: str
    coin: str
    szi: Decimal = ZERO
    baseline: Decimal = ZERO
    target: Decimal = ZERO
    changed_ms: int = 0  # last change that we copied. Zero for a position that is only a baseline
    filled: Decimal = ZERO  # its part of the bot's real position, see State.share_fills
    # What was added since the target was last reached, oldest first: (size, our equity when it was sized).
    additions: tuple[tuple[Decimal, Decimal], ...] = ()


@dataclass(frozen=True)
class Intent:
    cloid: str
    coin: str
    is_buy: bool
    size: Decimal
    limit_px: Decimal
    reduce_only: bool
    created_ms: int
    expires_ms: int
    status: str = "pending"
    expected: Decimal | None = None  # final filled size according to the exchange, once known
    filled: Decimal = ZERO  # size booked from the fill history


@dataclass(frozen=True)
class TriggeredExit:
    """A stop-loss or take-profit that closed a coin. That side stays closed while the leaders still hold it."""

    coin: str
    blocked_side: str  # long or short, the side of the bot's own position
    reason: str  # stop_loss or take_profit
    trigger_pct: Decimal
    triggered_ms: int

    @property
    def sign(self) -> int:
        return 1 if self.blocked_side == "long" else -1

    def public(self) -> dict:
        at = datetime.fromtimestamp(self.triggered_ms / 1000, timezone.utc)
        return {
            "coin": self.coin, "blocked_side": self.blocked_side, "reason": self.reason,
            "trigger_pct": self.trigger_pct, "triggered_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }  # fmt: skip


def utc_day(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def day_start(now_ms: int) -> int:
    return now_ms // DAY_MS * DAY_MS


def average_entry(size: Decimal, entry_px: Decimal, change: Decimal, px: Decimal) -> Decimal:
    """Hyperliquid's average entry price: it moves when a position grows and stays when it shrinks."""
    after = size + change
    if not after:
        return ZERO
    if size * after <= 0:
        return px
    return (entry_px * size + px * change) / after if abs(after) > abs(size) else entry_px


class State:
    def __init__(self, path: Path, identity: str = "", clock_ms=lambda: time.time_ns() // 1_000_000):
        self.path = path
        self.clock_ms = clock_ms
        self._unsaved = False
        name = hashlib.sha256(identity.encode()).hexdigest()[:32]
        self.checkpoint = DATA_DIR / "checkpoints" / f"{name}.json" if identity else None
        saved = self._read_checkpoint()  # before the database, which a running bot always writes first
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        with self.transaction():
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if not self.db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]:
                for statement in SCHEMA.split(";\n"):
                    self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version = {VERSION}")
                self.put("state_id", secrets.token_hex(16))
                self.put("identity", identity)
            elif version == 6:  # 7 only added this table
                self.db.execute(TRIGGERED_EXITS)
                self.db.execute(f"PRAGMA user_version = {VERSION}")
            elif version != VERSION:
                raise StateError(f"{path} was written by another version of the bot")
        if identity and self.get("identity") != identity:
            self.close()
            raise StateError(f"{path} belongs to another account")
        if saved and (saved.get("state_id") != self.get("state_id") or saved.get("revision", 0) > self.revision()):
            if saved.get("revision") != 0:
                self.put("lost", "the trading history was deleted, replaced or restored from an older copy")
            saved = None
        if saved is None:
            self._write_checkpoint()

    # A small file outside the database. It shows when the database was deleted or rolled back.

    def revision(self) -> int:
        """Grows with every order and every booked fill."""
        query = "SELECT (SELECT COALESCE(MAX(seq), 0) FROM fills) + (SELECT COUNT(*) FROM intents)"
        return self.db.execute(query).fetchone()[0]

    def _read_checkpoint(self) -> dict | None:
        if self.checkpoint is None:
            return None
        try:
            saved = json.loads(self.checkpoint.read_text(encoding="utf-8"))
            return {"state_id": str(saved["state_id"]), "revision": int(saved["revision"])}
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            return {"state_id": "unreadable"}

    def _write_checkpoint(self) -> None:
        if self.checkpoint is not None:
            data = {"state_id": self.get("state_id"), "revision": self.revision()}
            write_private(self.checkpoint, json.dumps(data), replace=True)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self):
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")
        if self._unsaved:  # after the commit, so a crash in between leaves the database ahead, never behind
            self._unsaved = False
            self._write_checkpoint()

    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def put(self, key: str, value: object) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(value)))

    def _number(self, key: str) -> Decimal:
        return Decimal(self.get(key, "0"))

    def _add(self, key: str, amount: Decimal) -> None:
        self.put(key, self._number(key) + amount)

    def accept_time(self, user: str, time_ms: int) -> bool:
        """Record the time of an account snapshot. False means it is older than one already used."""
        with self.transaction():
            if time_ms < int(self.get(f"seen:{user}", "0")):
                return False
            self.put(f"seen:{user}", time_ms)
            return True

    # Bot-owned positions and PnL

    def owned(self) -> dict[str, Owned]:
        return {
            r["coin"]: Owned(Decimal(r["szi"]), Decimal(r["entry_px"]))
            for r in self.db.execute("SELECT * FROM owned ORDER BY coin")
        }

    def owned_size(self, coin: str) -> Decimal:
        row = self.db.execute("SELECT szi FROM owned WHERE coin = ?", (coin,)).fetchone()
        return Decimal(row[0]) if row else ZERO

    def account_sizes(self) -> dict[str, Decimal]:
        """Account position per coin after the last booked fill, manual trades included."""
        return {r["coin"]: Decimal(r["szi"]) for r in self.db.execute("SELECT * FROM account_positions")}

    def account_entries(self) -> dict[str, Decimal]:
        """Average entry price of the whole account position, as the booked fills imply it."""
        return {r["coin"]: Decimal(r["entry_px"]) for r in self.db.execute("SELECT * FROM account_positions")}

    def set_account_size(self, coin: str, size: Decimal, entry_px: Decimal) -> None:
        if size:
            values = (coin, str(size), str(entry_px))
            self.db.execute("INSERT OR REPLACE INTO account_positions VALUES (?, ?, ?)", values)
        else:
            self.db.execute("DELETE FROM account_positions WHERE coin = ?", (coin,))

    def has_fill(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM fills WHERE key = ?", (key,)).fetchone() is not None

    def book_fill(
        self, key: str, coin: str, time_ms: int, px: Decimal, change: Decimal, bot_change: Decimal,
        bot_fee: Decimal, account_after: Decimal, cloid: str | None = None,
    ) -> None:  # fmt: skip
        """Book one account fill and the part of it that belongs to the bot. Booking twice does nothing."""
        with self.transaction():
            if self.has_fill(key):
                return
            old = self.owned().get(coin, Owned(ZERO, ZERO))
            new = old.szi + bot_change
            closed = ZERO
            if old.szi * bot_change < 0:
                closed = min(abs(bot_change), abs(old.szi)) * (1 if old.szi > 0 else -1)
            realized = closed * (px - old.entry_px)
            entry = average_entry(old.szi, old.entry_px, bot_change, px)
            self._add("realized", realized)
            self._add("fees", bot_fee)
            if time_ms < int(self.get("day_ms", "0")):
                self.put("day_ms", 0)  # it belongs to an earlier day, so today's start must be computed again
            charged_ms = time_ms - FUNDING_WINDOW_MS
            if bot_change and charged_ms < int(self.get("funding_hour", "0")):
                self.put("funding_hour", charged_ms // HOUR_MS * HOUR_MS)  # check the funding after it again
            if new:
                self.db.execute("INSERT OR REPLACE INTO owned VALUES (?, ?, ?)", (coin, str(new), str(entry)))
            else:
                self.db.execute("DELETE FROM owned WHERE coin = ?", (coin,))
            before = self.account_entries().get(coin, ZERO)
            self.set_account_size(coin, account_after, average_entry(account_after - change, before, change, px))
            self._unsaved = True
            seq = self.db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM fills").fetchone()[0]
            row = (key, seq, coin, time_ms, *map(str, (px, change, bot_change, bot_fee, new, account_after)), cloid)
            self.db.execute("INSERT INTO fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
            if cloid:
                filled = self.db.execute("SELECT filled FROM intents WHERE cloid = ?", (cloid,)).fetchone()
                if filled:
                    total = Decimal(filled[0]) + abs(change)
                    self.db.execute("UPDATE intents SET filled = ? WHERE cloid = ?", (str(total), cloid))

    def held_between(self, coin: str, start_ms: int, end_ms: int) -> list[tuple[Decimal, Decimal, Decimal]]:
        """Every (bot-owned size, account size, last fill price) in a period, the one it began with first."""
        query = "SELECT owned_after, account_after, px FROM fills WHERE coin = ? AND "
        rows = self.db.execute(query + "time_ms < ? ORDER BY seq DESC LIMIT 1", (coin, start_ms)).fetchall()
        rows += self.db.execute(query + "time_ms BETWEEN ? AND ? ORDER BY seq", (coin, start_ms, end_ms)).fetchall()
        return [tuple(map(Decimal, row)) for row in rows]

    def funding_due(self, hour: int) -> dict[str, Decimal]:
        """Coins that the bot may have held when an hour's funding was charged, and the largest value held."""
        out = {}
        later = self.db.execute("SELECT DISTINCT coin FROM fills WHERE time_ms >= ?", (hour,))
        for coin in set(self.owned()) | {row["coin"] for row in later}:
            held = self.held_between(coin, hour, hour + FUNDING_WINDOW_MS)
            value = max((abs(size) * price for size, _, price in held), default=ZERO)
            if value:
                out[coin] = value
        return out

    def has_funding(self, coin: str, hour: int) -> bool:
        query = "SELECT 1 FROM funding WHERE coin = ? AND time_ms >= ? AND time_ms < ?"
        return self.db.execute(query, (coin, hour, hour + HOUR_MS)).fetchone() is not None

    def book_funding(self, key: str, coin: str, time_ms: int, amount: Decimal) -> None:
        """Book the bot's share of a payment. Booking it again corrects the share, once late fills are known."""
        with self.transaction():
            old = self.db.execute("SELECT amount FROM funding WHERE key = ?", (key,)).fetchone()
            change = amount - (Decimal(old[0]) if old else ZERO)
            if old and not change:
                return
            self.db.execute("INSERT OR REPLACE INTO funding VALUES (?, ?, ?, ?)", (key, coin, time_ms, str(amount)))
            self._add("funding", change)
            if time_ms < int(self.get("day_ms", "0")):
                self._add("day_value", change)

    def totals(self) -> tuple[Decimal, Decimal, Decimal]:
        """All-time realized PnL, fees paid and funding received."""
        return self._number("realized"), self._number("fees"), self._number("funding")

    def value(self, prices: dict[str, Decimal]) -> Decimal | None:
        owned = self.owned()
        if any(coin not in prices for coin in owned):
            return None
        realized, fees, funding = self.totals()
        return realized - fees + funding + sum((o.szi * (prices[c] - o.entry_px) for c, o in owned.items()), ZERO)

    def day_is_current(self) -> bool:
        return self.get("day_ms") == str(day_start(self.clock_ms()))

    def lose_history(self) -> None:
        """Part of the bot's past is missing. Entries stay off until the user accepts that, and all of today."""
        with self.transaction():
            now = self.clock_ms()
            self.put("lost", "")
            self.put("lost_ms", now)
            self.put("lost_open", 1)
            self.put("lost_day", day_start(now))

    def history_lost_today(self) -> bool:
        return self.get("lost_day") == str(day_start(self.clock_ms()))

    def open_day(self, day_ms: int, value: Decimal) -> None:
        """Set the value at 00:00 UTC, from which today's PnL is measured."""
        with self.transaction():
            self.put("day_ms", day_ms)
            self.put("day_value", value)
            self.put("last_value", value)

    def mark(self, mids: dict[str, Decimal]) -> Decimal | None:
        """Today's PnL with unrealized PnL, fees and funding. None means it cannot be known now."""
        with self.transaction():
            value = self.value(mids) if self.day_is_current() else None
            if value is None:
                return None
            self.put("last_value", value)
            self.put("last_mark_ms", self.clock_ms())
            return value - self._number("day_value")

    def daily_pnl(self) -> Decimal | None:
        """Today's PnL as of the last mark, or None if it is not known."""
        if self.history_lost_today():
            return None
        return self._number("last_value") - self._number("day_value") if self.day_is_current() else None

    # Halt latch

    def halt_reason(self) -> str | None:
        return self.get("halt") or None

    def halt(self, reason: str, detail: str) -> bool:
        """Latch a halt until a manual resume. Return True only when it is new."""
        with self.transaction():
            if self.halt_reason():
                return False
            self.put("halt", reason)
            self.put("halt_detail", detail)
            return True

    def clear_halt(self) -> None:
        self.put("halt", "")

    # Leader contributions and the combined target

    def leader_rows(self) -> dict[tuple[str, str], LeaderRow]:
        return {
            (r["leader"], r["coin"]): LeaderRow(
                r["leader"],
                r["coin"],
                *(Decimal(r[k]) for k in ("szi", "baseline", "target")),
                r["changed_ms"],
                Decimal(r["filled"]),
                tuple((Decimal(size), Decimal(equity)) for size, equity in json.loads(r["additions"])),
            )
            for r in self.db.execute("SELECT * FROM leader_positions ORDER BY leader, coin")
        }

    def contributors(self, coin: str) -> list[LeaderRow]:
        """Leaders behind the current target, and those whose copied exit is still being worked."""
        return [r for r in self.leader_rows().values() if r.coin == coin and (r.target or r.changed_ms)]

    def save_leader_row(self, row: LeaderRow) -> None:
        if not row.szi and not row.target and not row.changed_ms:
            self.db.execute("DELETE FROM leader_positions WHERE leader = ? AND coin = ?", (row.leader, row.coin))
            return
        self.db.execute(
            "INSERT OR REPLACE INTO leader_positions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                *(row.leader, row.coin, *map(str, (row.szi, row.baseline, row.target)), row.changed_ms),
                *(str(row.filled), json.dumps([[str(size), str(equity)] for size, equity in row.additions])),
            ),
        )

    def net(self, coin: str) -> Decimal:
        """The plain sum of what every leader contributes. Order cannot matter."""
        return sum((row.target for row in self.leader_rows().values() if row.coin == coin), ZERO)

    def factor(self, coin: str) -> Decimal:
        row = self.db.execute("SELECT factor FROM coin_factors WHERE coin = ?", (coin,)).fetchone()
        return Decimal(row[0]) if row else Decimal(1)

    def set_factor(self, coin: str, factor: Decimal) -> None:
        self.db.execute("INSERT OR REPLACE INTO coin_factors VALUES (?, ?)", (coin, str(factor)))

    def desired(self, coin: str) -> Decimal:
        """What the leaders ask for, also while a stop keeps the coin closed."""
        return self.net(coin) * self.factor(coin)

    def target(self, coin: str) -> Decimal:
        """The size the bot should hold. Zero while a stop blocks the side that the leaders ask for."""
        desired, latch = self.desired(coin), self.triggered_exit(coin)
        return ZERO if latch and desired * latch.sign > 0 else desired

    # Stop-loss and take-profit latches

    def triggered_exits(self) -> dict[str, TriggeredExit]:
        return {
            r["coin"]: TriggeredExit(
                r["coin"], r["blocked_side"], r["reason"], Decimal(r["trigger_pct"]), r["triggered_ms"]
            )
            for r in self.db.execute("SELECT * FROM triggered_exits ORDER BY coin")
        }

    def triggered_exit(self, coin: str) -> TriggeredExit | None:
        return self.triggered_exits().get(coin)

    def latch_exit(self, coin: str, side: str, reason: str, trigger_pct: Decimal) -> None:
        """Block a side of a coin, before its close is sent. So a crash in between cannot open it again."""
        with self.transaction():
            self.db.execute(
                "INSERT OR REPLACE INTO triggered_exits VALUES (?, ?, ?, ?, ?)",
                (coin, side, reason, str(round(trigger_pct, 2)), self.clock_ms()),
            )
            # Nothing is waiting to be filled any more, so a change of equity must not shrink the target. It would
            # look as if the leaders had left.
            for row in self.leader_rows().values():
                if row.coin == coin and row.additions:
                    self.save_leader_row(replace(row, additions=()))

    def clear_exit(self, coin: str) -> None:
        self.db.execute("DELETE FROM triggered_exits WHERE coin = ?", (coin,))

    def drop_exits(self) -> None:
        """Clear every latch after the user changed the leaders. What they hold now is not entered late."""
        with self.transaction():
            for coin in self.triggered_exits():
                self.shrink_target(coin, ZERO)
                self.clear_exit(coin)

    def share_fills(self, coin: str) -> list[tuple[LeaderRow, Decimal, Decimal]]:
        """Divide the bot's position among the leaders behind it. Call this before any target changes.

        Fills move every leader's part toward its target by the same fraction. Returns each leader's row, its
        target after the coin cap, and its open growth: the part of that target that is still to be filled.
        """
        factor, owned = self.factor(coin), self.owned_size(coin)
        rows = [(row, row.target * factor) for row in self.leader_rows().values() if row.coin == coin]
        filled = sum((row.filled for row, _ in rows), ZERO)
        gap, moved = sum((target for _, target in rows), ZERO) - filled, owned - filled
        if gap * moved < 0:
            moved = ZERO
        elif abs(moved) >= abs(gap):
            moved = gap = Decimal(1)
        parts = [row.filled + (target - row.filled) * moved / gap for row, target in rows]
        rest, weight = owned - sum(parts, ZERO), sum(map(abs, parts), ZERO)  # a hand trade, or less than one lot
        parts = [part + rest * abs(part) / weight if weight else part for part in parts]
        out = []
        with self.transaction():
            for (row, target), part in zip(rows, parts):
                row = replace(row, filled=part)
                self.save_leader_row(row)
                kept = ZERO if part * target <= 0 else min(part, target, key=abs)
                out.append((row, target, target - kept))
        return out

    def fit_growth(self, coin: str, equity: Decimal) -> None:
        """Shrink every open addition that was sized from more equity. What is filled stays, and so do reductions.

        The oldest addition fills first, so what is still open belongs to the newest ones.
        """
        with self.transaction():
            factor = self.factor(coin)
            for row, _, growth in self.share_fills(coin):
                left, target, additions = growth / factor, row.target, []
                for size, sized in reversed(row.additions):
                    part = min(size, left, key=abs)
                    fitted = part * equity / sized if sized > equity else part
                    left, target = left - part, target - part + fitted
                    additions = [(size - part, sized), (fitted, min(sized, equity)), *additions]
                self.save_leader_row(replace(row, target=target, additions=tuple(a for a in additions if a[0])))

    def shrink_target(self, coin: str, size: Decimal) -> None:
        """Lower the target to a size. Open growth goes first, then filled parts. Never raises or flips it."""
        with self.transaction():
            shared, total = self.share_fills(coin), self.desired(coin)
            if size * total <= 0:
                for row, _, _ in shared:
                    self.save_leader_row(replace(row, target=ZERO, additions=()))
                return
            excess = abs(total) - abs(size)
            if excess <= 0:
                return
            shared = [item for item in shared if item[1] * total > 0]  # leaders on the other side are not cut
            growth = sum((abs(open_part) for _, _, open_part in shared), ZERO)
            kept = sum((abs(target) for _, target, _ in shared), ZERO) - growth
            cut = min(Decimal(1), excess / growth) if growth else ZERO
            rest = max(ZERO, excess - growth) / kept if kept else ZERO
            for row, target, open_part in shared:
                target -= open_part * cut + (target - open_part) * rest
                additions = tuple((part * (1 - cut), sized) for part, sized in row.additions) if cut < 1 else ()
                self.save_leader_row(replace(row, target=target / self.factor(coin), additions=additions))

    def settle_target(self, coin: str) -> None:
        """The position matches the target. Nothing is open, and leaders that already left stop counting."""
        with self.transaction():
            factor = self.factor(coin)
            for row in self.contributors(coin):
                self.save_leader_row(
                    replace(
                        row, filled=row.target * factor, additions=(), changed_ms=row.changed_ms if row.target else 0
                    )
                )

    def forget_targets(self) -> None:
        """Stop mirroring everything open now. Later leader changes count as new."""
        with self.transaction():
            self.db.execute("DELETE FROM triggered_exits")
            for row in self.leader_rows().values():
                self.save_leader_row(replace(row, target=ZERO, baseline=row.szi, changed_ms=0, additions=()))

    # Order intents

    def create_intent(self, coin: str, is_buy: bool, size: Decimal, limit_px: Decimal, reduce_only: bool, ttl_ms: int):
        """Save an order before it is sent. The ID is a pure function of the saved intent.

        It includes the creation time, so restoring an old database cannot repeat an earlier ID.
        """
        with self.transaction():
            if coin in self.pending():
                raise StateError(f"{coin} already has an unresolved order")
            seq = self.db.execute("SELECT COUNT(*) FROM intents").fetchone()[0]
            now = self.clock_ms()
            cloid = self.cloid(coin, seq, is_buy, size, reduce_only, now)
            self.db.execute(
                "INSERT INTO intents (cloid, seq, coin, is_buy, size, limit_px, reduce_only, created_ms, expires_ms,"
                " status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (cloid, seq, coin, is_buy, str(size), str(limit_px), reduce_only, now, now + ttl_ms),
            )
            self.count_action()
            self._unsaved = True
        return self.intent(cloid)

    def cloid(self, coin: str, seq: int, is_buy: bool, size: Decimal, reduce_only: bool, created_ms: int) -> str:
        parts = [self.get("state_id"), coin, seq, is_buy, f"{size.normalize():f}", reduce_only, created_ms]
        return CLOID_PREFIX + hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:24]

    @staticmethod
    def _intent(r: sqlite3.Row) -> Intent:
        return Intent(
            r["cloid"], r["coin"], bool(r["is_buy"]), Decimal(r["size"]), Decimal(r["limit_px"]),
            bool(r["reduce_only"]), r["created_ms"], r["expires_ms"], r["status"],
            None if r["expected"] is None else Decimal(r["expected"]), Decimal(r["filled"]),
        )  # fmt: skip

    def intent(self, cloid: str | None) -> Intent | None:
        row = self.db.execute("SELECT * FROM intents WHERE cloid = ?", (cloid,)).fetchone()
        return self._intent(row) if row else None

    def pending(self) -> dict[str, Intent]:
        rows = self.db.execute("SELECT * FROM intents WHERE status = 'pending' ORDER BY seq")
        return {r["coin"]: self._intent(r) for r in rows}

    def expect(self, cloid: str, filled: Decimal) -> None:
        """Record the final filled size that the exchange reported. The fills still have to be booked."""
        self.db.execute("UPDATE intents SET expected = ? WHERE cloid = ? AND status = 'pending'", (str(filled), cloid))

    def finish(self, cloid: str, note: str = "") -> None:
        self.db.execute(
            "UPDATE intents SET status = 'done', note = ? WHERE cloid = ? AND status = 'pending'", (note[:200], cloid)
        )

    def release(self, coin: str, price: Decimal) -> None:
        """Stop treating a position as the bot's. It stays open and becomes a manual one."""
        with self.transaction():
            now = self.clock_ms()
            size = self.account_sizes().get(coin, ZERO)
            self.book_fill(f"release:{coin}:{now}", coin, now, price, ZERO, -self.owned_size(coin), ZERO, size)
            self.shrink_target(coin, ZERO)
            self.db.execute("UPDATE intents SET status = 'released' WHERE coin = ? AND status = 'pending'", (coin,))

    def average_price(self, cloid: str) -> Decimal:
        rows = self.db.execute("SELECT px, change FROM fills WHERE cloid = ?", (cloid,)).fetchall()
        total = sum((abs(Decimal(r["change"])) for r in rows), ZERO)
        return sum((abs(Decimal(r["change"])) * Decimal(r["px"]) for r in rows), ZERO) / total if total else ZERO

    def count_action(self) -> None:
        """Count a signed trading action, an order or a leverage change, toward the rate limit."""
        self.db.execute("INSERT INTO actions VALUES (?)", (self.clock_ms(),))

    def actions_since(self, since_ms: int) -> int:
        return self.db.execute("SELECT COUNT(*) FROM actions WHERE created_ms > ?", (since_ms,)).fetchone()[0]
