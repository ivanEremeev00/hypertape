"""An in-memory Hyperliquid that speaks the real JSON shapes, for offline copy-bot tests."""

from decimal import Decimal as D
from pathlib import Path

from hypertape_copy.api import ApiError, InfoClient, WeightBudget
from hypertape_copy.config import Config, Limits
from hypertape_copy.engine import Engine
from hypertape_copy.execution import DryRunExecutor, LiveExecutor
from hypertape_copy.feed import Feed
from hypertape_copy.journal import Journal, PaperJournal
from hypertape_copy.redact import Secret
from hypertape_copy.risk import RiskGate
from hypertape_copy.signing import Signer, address_from_key
from hypertape_copy.state import State, average_entry, day_start

ACCOUNT = "0x" + "aa" * 20
LEADER = "0x" + "bb" * 20
LEADER2 = "0x" + "cc" * 20
AGENT_KEY = "0x" + "11" * 32
AGENT = address_from_key(Secret(AGENT_KEY))
T0 = 1_798_300_800_000  # 2026-12-26 16:00 UTC


class World:
    def __init__(self):
        self.now = T0
        self.mids = {"BTC": D(50000), "ETH": D(2000), "SOL": D(50)}
        self.marks = {}  # mark prices that differ from the mid price. None means there is none
        self.meta = [("BTC", 5, 40), ("ETH", 4, 25), ("SOL", 2, 20)]
        self.positions = {ACCOUNT: {}, LEADER: {}, LEADER2: {}}
        self.entries = {}  # average entry prices of the bot's account
        self.equity = {ACCOUNT: D(1000), LEADER: D(100_000), LEADER2: D(100_000)}
        self.spot = {}
        self.modes = {}
        self.data_time = {}
        self.broken = set()  # users or info types that fail
        self.agents = [{"name": "hypertape-copy", "address": AGENT, "validUntil": T0 + 90 * 86_400_000}]
        self.builder_fee = 30
        self.orders = {}
        self.open_orders = []
        self.fills = []
        self.sent = []  # every body posted to /exchange
        self.fail = None  # "before" or "after": time out before or after the order executes
        self.reject = None
        self.fill_ratio = D(1)
        self.leverage = {}
        self.funding = []
        self.funding_rates = {}
        self.midnight = {}  # price per coin at 00:00 UTC, if it differs from the current one
        self.hide_fills = False  # the fill list lags behind the account
        self.frozen_account = None  # the account snapshot lags behind the fills
        self.on_post = None  # called with every request body before it is handled
        self.styles = {LEADER: "swing", LEADER2: "intraday"}

    def set(self, user, coin, size):
        """Change a position. On the bot's account this is a manual trade, so it appears as a fill."""
        held = self.positions[user].get(coin, D(0))
        if user == ACCOUNT and D(size) != held:
            self.add_fill(coin, D(size) - held, self.mids[coin], D(0), None, 900_000 + len(self.fills))
        self.put(user, coin, size)

    def add_fill(self, coin, change, price, fee, cloid, oid):
        row = {
            "coin": coin, "oid": oid, "tid": len(self.fills) + 1, "sz": str(abs(change)), "px": str(price),
            "side": "B" if change > 0 else "A", "time": self.now, "fee": str(fee),
            "startPosition": str(self.positions[ACCOUNT].get(coin, D(0))),
        }  # fmt: skip
        self.fills.append({**row, "cloid": cloid} if cloid else row)

    def put(self, user, coin, size, price=None):
        if user == ACCOUNT:
            held = self.positions[user].get(coin, D(0))
            price = D(price or self.mids[coin])
            self.entries[coin] = average_entry(held, self.entries.get(coin, D(0)), D(size) - held, price)
        if D(size):
            self.positions[user][coin] = D(size)
        else:
            self.positions[user].pop(coin, None)

    def clock(self):
        return self.now

    def step(self, seconds=15):
        self.now += int(seconds * 1000)

    def post(self, url, body):
        if self.on_post:
            self.on_post(body)
        if url.endswith("/exchange"):
            return self.exchange(body)
        kind, user = body["type"], body.get("user")
        if kind in self.broken or user in self.broken:
            raise ApiError("timeout")
        return getattr(self, "info_" + kind)(user, body)

    def info_allMids(self, user, body):
        return {coin: str(price) for coin, price in self.mids.items()}

    def info_meta(self, user, body):
        return {"universe": [{"name": n, "szDecimals": s, "maxLeverage": m} for n, s, m in self.meta]}

    def info_metaAndAssetCtxs(self, user, body):
        marks = [self.marks.get(name, self.mids.get(name)) for name, _, _ in self.meta]
        return [self.info_meta(user, body), [{"markPx": None if mark is None else str(mark)} for mark in marks]]

    def info_userAbstraction(self, user, body):
        return self.modes.get(user, "default")

    def value_px(self, user, coin):
        """Positions are valued at the mark price. Zero stands for an answer without a usable value."""
        return D(self.marks.get(coin, self.mids[coin]) or 0) if user == ACCOUNT else self.mids[coin]

    def info_clearinghouseState(self, user, body):
        if user == ACCOUNT and self.frozen_account:
            return self.frozen_account
        rows = [
            {
                "type": "oneWay",
                "position": {
                    "coin": coin, "szi": str(size), "unrealizedPnl": "0.0",
                    "entryPx": f"{self.entries[coin] if user == ACCOUNT else self.mids[coin]:.6g}",
                    "positionValue": str(abs(size) * self.value_px(user, coin)),
                    "leverage": {"type": "isolated", "value": self.leverage.get(coin, 3)},
                },
            }
            for coin, size in self.positions[user].items()
        ]  # fmt: skip
        notional = sum((abs(s) * self.value_px(user, c) for c, s in self.positions[user].items()), D(0))
        summary = {"accountValue": str(self.equity[user]), "totalNtlPos": str(notional)}
        return {"marginSummary": summary, "assetPositions": rows, "time": self.data_time.get(user, self.now)}

    def info_spotClearinghouseState(self, user, body):
        return {"balances": [{"coin": "USDC", "token": 0, "total": str(self.spot.get(user, 0)), "hold": "0.0"}]}

    def info_extraAgents(self, user, body):
        return self.agents if user == ACCOUNT else []

    def info_maxBuilderFee(self, user, body):
        return self.builder_fee

    def info_userFees(self, user, body):
        return {"userCrossRate": "0.00045"}

    def info_frontendOpenOrders(self, user, body):
        return self.open_orders

    def info_orderStatus(self, user, body):
        order = self.orders.get(body["oid"])
        return {"status": "order", "order": order} if order else {"status": "unknownOid"}

    def info_userFillsByTime(self, user, body):
        return [] if self.hide_fills else [fill for fill in self.fills if fill["time"] >= body["startTime"]]

    def info_userFunding(self, user, body):
        return [row for row in self.funding if row["time"] >= body["startTime"]]

    def info_fundingHistory(self, user, body):
        hour = 3_600_000
        hours = range(-(-body["startTime"] // hour) * hour, self.now + 1, hour)
        rows = self.funding_rates.get(body["coin"], [{"time": at, "fundingRate": "0"} for at in hours])
        return [row for row in rows if row["time"] >= body["startTime"]]

    def info_candleSnapshot(self, user, body):
        coin, at = body["req"]["coin"], day_start(self.now)
        price = str(self.midnight.get(coin, self.mids[coin]))
        return [{"t": at, "T": at + 59_999, "o": price, "c": "1", "h": price, "l": "1"}]

    def pay_funding(self, coin, usdc, size, time_ms=None):
        delta = {"type": "funding", "coin": coin, "usdc": str(usdc), "szi": str(size), "fundingRate": "0.0001"}
        self.funding.append({"time": time_ms or self.now, "hash": "0x0", "delta": delta})

    def exchange(self, body):
        self.sent.append(body)
        action = body["action"]
        if action["type"] == "updateLeverage":
            return {"status": "ok", "response": {"type": "default"}}
        if action["type"] == "cancelByCloid":
            gone = {c["cloid"] for c in action["cancels"]}
            self.open_orders = [o for o in self.open_orders if o.get("cloid") not in gone]
            return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"] * len(gone)}}}
        if self.fail == "before":
            raise ApiError("timeout")
        self.builder_tag = action.get("builder", {}).get("f", 0)
        status = self.fill(action["orders"][0])
        if self.fail == "after":
            raise ApiError("timeout")
        return {"status": "ok", "response": {"type": "order", "data": {"statuses": [status]}}}

    def fill(self, order):
        if self.reject:
            return {"error": self.reject}
        assert order["c"] not in self.orders, "a client order ID was sent twice"
        coin, _, _ = self.meta[order["a"]]
        size, price = D(order["s"]), self.mids[coin]
        done = (size * self.fill_ratio).quantize(D("0.00001"))
        change = done if order["b"] else -done
        held = self.positions[ACCOUNT].get(coin, D(0))
        if order["r"]:
            assert held * change < 0 and abs(change) <= abs(held), "a reduce-only order would open a position"
        oid = len(self.orders) + 1
        if done:
            fee = done * price * (D("0.00045") + D(self.builder_tag) / 100_000)
            self.add_fill(coin, change, price, fee, order["c"], oid)
            self.put(ACCOUNT, coin, held + change)
        row = {
            "coin": coin, "oid": oid, "origSz": str(size), "sz": str(size - done), "cloid": order["c"],
            "side": "B" if order["b"] else "A", "timestamp": self.now, "limitPx": order["p"],
        }  # fmt: skip
        self.orders[order["c"]] = {"order": row, "status": "filled", "statusTimestamp": self.now}
        return {"filled": {"totalSz": str(done), "avgPx": str(price), "oid": oid}}

    def feed(self, url):
        wallets = [{"addr": a, "style": s, "open_positions": None} for a, s in self.styles.items()]
        return {"schema_version": 1, "data_ts": self.now // 1000, "wallets": wallets}

    def order_actions(self):
        return [b["action"]["orders"][0] for b in self.sent if b["action"]["type"] == "order"]


class Bot:
    """A bot wired to a World. restart() drops everything in memory and keeps the database."""

    def __init__(self, world: World, tmp_path: Path, live=False, limits=None, approvals=None, **settings):
        settings.setdefault("leaders", (LEADER,))
        self.world, self.live, self.approvals = world, live, approvals
        self.config = Config(
            path=tmp_path / "config.toml", mode="live" if live else "dry-run", account_address=ACCOUNT,
            agent_address=AGENT, limits=Limits(**(limits or {})), **settings,
        )  # fmt: skip
        self.start()

    def start(self):
        world, config = self.world, self.config
        self.state = State(config.path.parent / "bot.sqlite", f"test {config.path.parent}", world.clock)
        self.gate = RiskGate(config.limits, self.state)
        self.info = InfoClient("mainnet", world.post, WeightBudget(10**9))
        if self.live:
            signer = Signer(Secret(AGENT_KEY), True)
            self.executor = LiveExecutor(config, self.state, self.gate, self.info, signer, world.post)
            self.executor.valid_until_ms = world.now + 90 * 86_400_000
            self.journal = Journal(self.state, self.info, ACCOUNT)
        else:
            self.executor = DryRunExecutor(config, self.state, self.gate)
            self.journal = PaperJournal(self.state, self.info)
        feed = Feed(config.feed_url, world.feed, lambda: world.now / 1000)
        self.engine = Engine(
            config, self.state, self.gate, self.executor, self.info, self.journal, feed, self.approvals, world.step
        )

    def restart(self):
        self.state.close()
        self.start()

    def tick(self, times=1, seconds=15):
        for _ in range(times):
            self.world.step(seconds)
            self.engine.tick()

    def own(self, coin, size, price=None, fee=0):
        """Give the bot a position directly, as if one of its orders had filled."""
        state, price = self.state, D(price or self.world.mids[coin])
        account = state.account_sizes().get(coin, D(0)) + D(size)
        key = f"test:{state.db.total_changes}"
        state.book_fill(key, coin, self.world.now, price, D(size), D(size), D(fee), account)

    def owned(self, coin="BTC"):
        return self.state.owned_size(coin)
