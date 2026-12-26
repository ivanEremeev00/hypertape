"""Durable state in SQLite, plus the single-instance lock.

The database records which part of each position belongs to the bot. Every fill, its fee and the
ownership change are committed in one transaction.
"""

import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ZERO = Decimal(0)
LOCK_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "hypertape-copy" / "locks"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS owned (coin TEXT PRIMARY KEY, szi TEXT NOT NULL, entry_px TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS leader_positions (
  leader TEXT NOT NULL, coin TEXT NOT NULL, szi TEXT NOT NULL, baseline TEXT NOT NULL,
  target TEXT NOT NULL, changed_ms INTEGER NOT NULL, PRIMARY KEY (leader, coin));
CREATE TABLE IF NOT EXISTS intents (
  cloid TEXT PRIMARY KEY, seq INTEGER NOT NULL, coin TEXT NOT NULL, is_buy INTEGER NOT NULL,
  size TEXT NOT NULL, limit_px TEXT NOT NULL, reduce_only INTEGER NOT NULL, created_ms INTEGER NOT NULL,
  expires_ms INTEGER NOT NULL, status TEXT NOT NULL, filled TEXT NOT NULL DEFAULT '0',
  avg_px TEXT NOT NULL DEFAULT '0', note TEXT NOT NULL DEFAULT '');
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_per_coin ON intents (coin) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS intents_created ON intents (created_ms);
"""


class StateError(RuntimeError):
    pass


class AlreadyRunning(StateError):
    pass


@contextmanager
def instance_lock(*names: str):
    """Hold exclusive locks for as long as this process trades. The OS drops them on a crash."""
    import fcntl

    LOCK_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    handles = []
    try:
        for name in sorted(set(names)):
            path = LOCK_DIR / (hashlib.sha256(name.encode()).hexdigest()[:32] + ".lock")
            handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            handles.append(handle)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise AlreadyRunning(
                    "Another hypertape-copy process already uses this account or state directory"
                ) from None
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
    """The leader's size, the part we do not copy, and the bot size that mirrors the rest."""

    leader: str
    coin: str
    szi: Decimal = ZERO
    baseline: Decimal = ZERO
    target: Decimal = ZERO
    changed_ms: int = 0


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


def utc_day(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms / 1000, timezone.utc).strftime("%Y-%m-%d")


class State:
    def __init__(self, path: Path, identity: str = "", clock_ms=lambda: time.time_ns() // 1_000_000):
        self.path = path
        self.clock_ms = clock_ms
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        with self.transaction():
            if self.get("state_id") is None:
                # Part of every client order ID, so a fresh database never reuses an old one.
                self.put("state_id", secrets.token_hex(16))
                self.put("identity", identity)
        if identity and self.get("identity") != identity:
            self.close()
            raise StateError(f"{path} belongs to another account. Use a different state_dir")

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

    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def put(self, key: str, value: object) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(value)))

    def _number(self, key: str) -> Decimal:
        return Decimal(self.get(key, "0"))

    # Bot-owned positions and PnL

    def owned(self) -> dict[str, Owned]:
        return {
            r["coin"]: Owned(Decimal(r["szi"]), Decimal(r["entry_px"]))
            for r in self.db.execute("SELECT * FROM owned ORDER BY coin")
        }

    def owned_size(self, coin: str) -> Decimal:
        item = self.owned().get(coin)
        return item.szi if item else ZERO

    def apply_fill(self, coin: str, change: Decimal, price: Decimal, fee: Decimal) -> None:
        """Move bot-owned size by a signed amount and book realized PnL and fees."""
        with self.transaction():
            old = self.owned().get(coin, Owned(ZERO, ZERO))
            new = old.szi + change
            closed = ZERO
            if old.szi * change < 0:
                closed = min(abs(change), abs(old.szi)) * (1 if old.szi > 0 else -1)
            realized = closed * (price - old.entry_px)
            if new == 0:
                entry = ZERO
            elif old.szi * new <= 0:
                entry = price
            elif abs(new) > abs(old.szi):
                entry = (old.entry_px * old.szi + price * change) / new
            else:
                entry = old.entry_px
            self.put("realized", self._number("realized") + realized)
            self.put("fees", self._number("fees") + fee)
            if new:
                self.db.execute("INSERT OR REPLACE INTO owned VALUES (?, ?, ?)", (coin, str(new), str(entry)))
            else:
                self.db.execute("DELETE FROM owned WHERE coin = ?", (coin,))

    def totals(self) -> tuple[Decimal, Decimal]:
        return self._number("realized"), self._number("fees")

    def mark(self, mids: dict[str, Decimal]) -> Decimal | None:
        """Update today's PnL, unrealized and fees included. None means a price is missing.

        A new UTC day starts from the last saved value rather than the current one. Losses made
        while the bot was offline across midnight therefore count toward today.
        """
        with self.transaction():
            owned = self.owned()
            if any(coin not in mids for coin in owned):
                return None
            unrealized = sum((o.szi * (mids[c] - o.entry_px) for c, o in owned.items()), ZERO)
            realized, fees = self.totals()
            value = realized - fees + unrealized
            now = self.clock_ms()
            day = utc_day(now)
            if self.get("day") != day:
                self.put("day", day)
                self.put("day_start", self.get("last_value", "0"))
            self.put("last_value", value)
            self.put("last_unrealized", unrealized)
            self.put("last_mark_ms", now)
            return value - self._number("day_start")

    def daily_pnl(self) -> Decimal:
        """Today's PnL as of the last mark. Zero if today has no mark yet."""
        if self.get("day") != utc_day(self.clock_ms()):
            return ZERO
        return self._number("last_value") - self._number("day_start")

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
            self.put("halt_ms", self.clock_ms())
            return True

    def clear_halt(self) -> None:
        self.put("halt", "")

    # Leader tracking

    def leader_rows(self) -> dict[tuple[str, str], LeaderRow]:
        return {
            (r["leader"], r["coin"]): LeaderRow(
                r["leader"], r["coin"], *(Decimal(r[k]) for k in ("szi", "baseline", "target")), r["changed_ms"]
            )
            for r in self.db.execute("SELECT * FROM leader_positions")
        }

    def save_leader_row(self, row: LeaderRow) -> None:
        if row.szi == 0 and row.target == 0:
            self.db.execute("DELETE FROM leader_positions WHERE leader = ? AND coin = ?", (row.leader, row.coin))
            return
        self.db.execute(
            "INSERT OR REPLACE INTO leader_positions VALUES (?, ?, ?, ?, ?, ?)",
            (row.leader, row.coin, str(row.szi), str(row.baseline), str(row.target), row.changed_ms),
        )

    def target(self, coin: str) -> Decimal:
        return sum((row.target for row in self.leader_rows().values() if row.coin == coin), ZERO)

    def shrink_target(self, coin: str, size: Decimal) -> None:
        """Scale the combined target for a coin down to a size. Never raises or flips it."""
        with self.transaction():
            total = self.target(coin)
            factor = size / total if total and size * total > 0 else ZERO
            if factor >= 1:
                return
            for row in self.leader_rows().values():
                if row.coin == coin:
                    self.save_leader_row(replace(row, target=row.target * factor))

    def forget_targets(self) -> None:
        """Stop mirroring everything open now. Later leader changes count as new."""
        with self.transaction():
            for row in self.leader_rows().values():
                self.save_leader_row(replace(row, target=ZERO, baseline=row.szi))

    # Order intents

    def create_intent(self, coin: str, is_buy: bool, size: Decimal, limit_px: Decimal, reduce_only: bool, ttl_ms: int):
        """Save an order before it is sent. The ID is a pure function of the saved intent."""
        with self.transaction():
            if coin in self.pending():
                raise StateError(f"{coin} already has an unresolved order")
            seq = self.db.execute("SELECT COUNT(*) FROM intents WHERE coin = ?", (coin,)).fetchone()[0]
            cloid = self.cloid(coin, seq, is_buy, size, reduce_only)
            now = self.clock_ms()
            intent = Intent(cloid, coin, is_buy, size, limit_px, reduce_only, now, now + ttl_ms)
            self.db.execute(
                "INSERT INTO intents (cloid, seq, coin, is_buy, size, limit_px, reduce_only, created_ms, expires_ms,"
                " status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (cloid, seq, coin, is_buy, str(size), str(limit_px), reduce_only, now, intent.expires_ms),
            )
            return intent

    def cloid(self, coin: str, seq: int, is_buy: bool, size: Decimal, reduce_only: bool) -> str:
        text = json.dumps([self.get("state_id"), coin, seq, is_buy, f"{size.normalize():f}", reduce_only])
        return "0x" + hashlib.sha256(text.encode()).hexdigest()[:32]

    def pending(self) -> dict[str, Intent]:
        return {
            r["coin"]: Intent(
                r["cloid"], r["coin"], bool(r["is_buy"]), Decimal(r["size"]), Decimal(r["limit_px"]),
                bool(r["reduce_only"]), r["created_ms"], r["expires_ms"],
            )
            for r in self.db.execute("SELECT * FROM intents WHERE status = 'pending'")
        }  # fmt: skip

    def settle(self, intent: Intent, filled: Decimal, avg_px: Decimal, fee: Decimal, note: str = "") -> None:
        """Close an intent and book its fill in one transaction. A second call changes nothing."""
        with self.transaction():
            status = "filled" if filled else "rejected"
            changed = self.db.execute(
                "UPDATE intents SET status = ?, filled = ?, avg_px = ?, note = ? WHERE cloid = ? AND status = 'pending'",
                (status, str(filled), str(avg_px), note[:200], intent.cloid),
            ).rowcount
            if changed and filled:
                self.apply_fill(intent.coin, filled if intent.is_buy else -filled, avg_px, fee)
                self.put("last_fill_ms", self.clock_ms())

    def orders_since(self, since_ms: int) -> int:
        return self.db.execute("SELECT COUNT(*) FROM intents WHERE created_ms > ?", (since_ms,)).fetchone()[0]

    def known_cloids(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT cloid FROM intents")}
