"""Read-only Hyperliquid client. Anything unexpected raises ApiError, which callers treat as HOLD."""

import json
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any

from .constants import API_URLS

PAGE = 500  # a shorter page of history is the last one
MAX_RESPONSE = 20 * 1024 * 1024
UNIFIED = "unifiedAccount"
PORTFOLIO = "portfolioMargin"
KNOWN_MODES = {UNIFIED, PORTFOLIO, "default", "disabled", "dexAbstraction"}
WEIGHTS = {"allMids": 2, "clearinghouseState": 2, "spotClearinghouseState": 2, "orderStatus": 2}


class ApiError(Exception):
    """The data is missing, malformed or unavailable. It never means that a position is flat."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http_json(url: str, body: dict | None = None, timeout: float = 10) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "User-Agent": "hypertape-copy"}
    request = urllib.request.Request(url, data, headers)
    try:
        with _opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as error:
        raise ApiError(f"HTTP {error.code}") from None
    except (OSError, ValueError) as error:
        raise ApiError(f"Request failed: {type(error).__name__}") from None
    if len(raw) > MAX_RESPONSE:
        raise ApiError("Response is too large")
    try:
        return json.loads(raw)
    except ValueError:
        raise ApiError("Response is not JSON") from None


def to_decimal(value: Any, name: str = "value") -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ApiError(f"{name} is not a number")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ApiError(f"{name} is not a number") from None
    if not number.is_finite():
        raise ApiError(f"{name} is not finite")
    return number


@dataclass(frozen=True)
class Position:
    szi: Decimal
    entry_px: Decimal
    leverage: Decimal
    mark_px: Decimal | None = None


@dataclass(frozen=True)
class Account:
    """One account at one moment. equity_low and equity_high bound equity in unified accounts."""

    time_ms: int
    equity_low: Decimal
    equity_high: Decimal
    notional: Decimal
    positions: dict[str, Position] = field(default_factory=dict)
    problem: str | None = None  # why the equity is not known. It is zero then, which stops all scaling

    def size(self, coin: str) -> Decimal:
        position = self.positions.get(coin)
        return position.szi if position else Decimal(0)


@dataclass(frozen=True)
class Asset:
    index: int
    name: str
    sz_decimals: int
    max_leverage: int
    delisted: bool = False

    @property
    def price_unit(self) -> Decimal:
        """The last decimal that Hyperliquid keeps in a price, average entry prices included."""
        return Decimal(1).scaleb(self.sz_decimals - 6)

    def round_size(self, size: Decimal) -> Decimal:
        return size.quantize(Decimal(1).scaleb(-self.sz_decimals), ROUND_DOWN)

    def limit_price(self, mid: Decimal, is_buy: bool, slippage_bps: Decimal) -> Decimal:
        """Five significant figures and at most 6 - szDecimals decimals. Integers are always valid.

        Rounds toward mid, so rounding can never widen the slippage limit.
        """
        raw = mid * (1 + (slippage_bps if is_buy else -slippage_bps) / 10_000)
        exponent = min(0, max(raw.adjusted() - 4, self.sz_decimals - 6))
        return raw.quantize(Decimal(1).scaleb(exponent), ROUND_FLOOR if is_buy else ROUND_CEILING)


def wire(value: Decimal) -> str:
    """Hyperliquid's number format: no trailing zeros and no exponent."""
    text = f"{value:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


ROUTINE, MANAGE, CRITICAL = range(3)  # who may use how much of the request budget


class WeightBudget:
    """Local cap on request weight, below Hyperliquid's 1,200 per minute per IP.

    Entries and leaders without copied positions stop at total - reserve. Reads that manage open
    positions stop at total - critical. The rest is for order lookups, cancels and the kill switch.
    """

    def __init__(
        self, total: int = 1000, reserve: int = 250, clock: Callable[[], float] = time.monotonic, critical: int = 100
    ):
        self.limits = {ROUTINE: total - reserve, MANAGE: total - min(reserve, critical), CRITICAL: total}
        self.clock = clock
        self._spent: deque[tuple[float, int]] = deque()

    def used(self) -> int:
        now = self.clock()
        while self._spent and self._spent[0][0] <= now - 60:
            self._spent.popleft()
        return sum(weight for _, weight in self._spent)

    def spend(self, weight: int, level: int = 0) -> None:
        if self.used() + weight > self.limits[level]:
            raise ApiError("Local API weight budget is used up")
        self.charge(weight)

    def charge(self, weight: int) -> None:
        """Count weight that is only known after the fact, or that must never be refused."""
        self._spent.append((self.clock(), weight))


class InfoClient:
    MODE_TTL = 600

    def __init__(self, network: str, post: Callable[[str, dict], Any] = http_json, budget: WeightBudget | None = None):
        self.url = API_URLS[network] + "/info"
        self._post = post
        self.budget = budget or WeightBudget()
        self._level = ROUTINE
        self._modes: dict[str, tuple[float, str]] = {}

    @contextmanager
    def priority(self, level: int):
        """Let more important requests use more of the budget. An outer level is never lowered."""
        before, self._level = self._level, max(self._level, level)
        try:
            yield
        finally:
            self._level = before

    def query(self, kind: str, **params) -> Any:
        self.budget.spend(WEIGHTS.get(kind, 20), self._level)
        return self._post(self.url, {"type": kind, **params})

    def _expect(self, kind: str, shape: type, **params) -> Any:
        data = self.query(kind, **params)
        if not isinstance(data, shape):
            raise ApiError(f"Unexpected {kind} response")
        return data

    def mids(self) -> dict[str, Decimal]:
        out = {}
        for coin, price in self._expect("allMids", dict).items():
            try:
                value = to_decimal(price)
            except ApiError:
                continue  # A missing mid blocks that coin only.
            if value > 0:
                out[coin] = value
        if not out:
            raise ApiError("No mid prices")
        return out

    def assets(self) -> dict[str, Asset]:
        return self._assets(self._expect("meta", dict))

    def markets(self) -> tuple[dict[str, Asset], dict[str, Decimal]]:
        """The asset list and every usable mark price, in one request of weight 20.

        A coin without a valid mark price, or that was delisted, is left out of the prices only.
        """
        data = self._expect("metaAndAssetCtxs", list)
        if len(data) != 2 or not isinstance(data[0], dict) or not isinstance(data[1], list):
            raise ApiError("Unexpected metaAndAssetCtxs response")
        assets, rows = self._assets(data[0]), data[1]
        if len(assets) != len(rows):  # they belong together by position alone
            raise ApiError("Unexpected metaAndAssetCtxs response")
        marks = {}
        for asset, row in zip(assets.values(), rows, strict=True):
            try:
                value = to_decimal(row["markPx"], "markPx")
            except (ApiError, KeyError, TypeError):
                continue
            if value > 0 and not asset.delisted:
                marks[asset.name] = value
        return assets, marks

    @staticmethod
    def _assets(meta: dict) -> dict[str, Asset]:
        universe = meta.get("universe")
        if not isinstance(universe, list) or not universe:
            raise ApiError("Unexpected meta response")
        try:
            return {
                row["name"]: Asset(
                    i, row["name"], int(row["szDecimals"]), int(row["maxLeverage"]), bool(row.get("isDelisted"))
                )
                for i, row in enumerate(universe)
            }
        except (KeyError, TypeError, ValueError):
            raise ApiError("Unexpected meta response") from None

    def _mode(self, user: str, fresh: bool = False) -> str:
        cached = self._modes.get(user)
        if cached and not fresh and time.monotonic() - cached[0] < self.MODE_TTL:
            return cached[1]
        mode = self.query("userAbstraction", user=user)
        if not isinstance(mode, str) or mode not in KNOWN_MODES:
            raise ApiError("Unknown account mode")
        self._modes[user] = (time.monotonic(), mode)
        return mode

    def account(self, user: str, verify: bool = False) -> Account:
        """Read positions and equity. Use verify=True before equity scales an order.

        In unified accounts the perps accountValue is not meaningful: it is often zero for a funded
        wallet. Equity comes from the spot USDC balance there. Whether that balance includes
        unrealized PnL is not documented, so both bounds are kept. verify reads the mode again after
        the balances and rejects the result if the mode was not the one used.
        """
        mode = self._mode(user)
        raw = self._expect("clearinghouseState", dict, user=user)
        try:
            time_ms = int(raw["time"])
            summary, rows = raw["marginSummary"], raw["assetPositions"]
            if not isinstance(rows, list):
                raise TypeError
            positions, unrealized, listed = {}, Decimal(0), Decimal(0)
            for row in rows:
                item = row["position"]
                size = to_decimal(item["szi"], "szi")
                unrealized += to_decimal(item["unrealizedPnl"], "unrealizedPnl")
                value = abs(to_decimal(item["positionValue"], "positionValue"))
                listed += value
                if size:
                    if item["coin"] in positions:
                        raise TypeError
                    positions[item["coin"]] = Position(
                        size, to_decimal(item["entryPx"], "entryPx"), to_decimal(item["leverage"]["value"], "leverage"),
                        value / abs(size) if value else None,  # Hyperliquid values positions at the mark price
                    )
            notional = to_decimal(summary["totalNtlPos"], "totalNtlPos")
            low = high = to_decimal(summary["accountValue"], "accountValue")
        except (KeyError, TypeError, ValueError):
            raise ApiError("Unexpected clearinghouseState response") from None
        if abs(notional - listed) > max(Decimal(1), notional / 1000):
            raise ApiError("Account positions do not add up to the reported total")
        problem = None
        if mode == UNIFIED:
            cash = self._spot_usdc(user)
            if cash is None:
                problem = "the unified account shows no USDC balance"
            low, high = sorted((cash, cash + unrealized)) if cash and cash > 0 else (Decimal(0), Decimal(0))
        elif mode == PORTFOLIO:
            low = high = Decimal(0)
            problem = "portfolio margin is not supported, because its equity spans several assets"
        if verify and self._mode(user, fresh=True) != mode:
            raise ApiError("The account mode just changed. Reading it again next time")
        return Account(time_ms, low, high, notional, positions, problem)

    def _spot_usdc(self, user: str) -> Decimal | None:
        balances = self._expect("spotClearinghouseState", dict, user=user).get("balances")
        try:
            found = [to_decimal(b["total"], "total") for b in balances if b["coin"] == "USDC"]
        except (KeyError, TypeError):
            raise ApiError("Unexpected spotClearinghouseState response") from None
        return found[0] if len(found) == 1 else None

    def agents(self, user: str) -> dict[str, int]:
        """Approved named agents and when each one expires, in milliseconds."""
        rows = self._expect("extraAgents", list, user=user)
        try:
            return {row["address"].lower(): int(row["validUntil"]) for row in rows}
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ApiError("Unexpected extraAgents response") from None

    def max_builder_fee(self, user: str, builder: str) -> int:
        value = self.query("maxBuilderFee", user=user, builder=builder.lower())
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApiError("Unexpected maxBuilderFee response")
        return value

    def order_status(self, user: str, cloid: str) -> dict:
        return self._expect("orderStatus", dict, user=user, oid=cloid)

    def _history(self, kind: str, key: Callable[[dict], str], start_ms: int, **params) -> list[dict]:
        """Read a time range to its end. Pages overlap by one timestamp, so entries are deduplicated."""
        seen: dict[str, dict] = {}
        for _ in range(20):
            page = self._expect(kind, list, startTime=start_ms, **params)
            self.budget.charge(len(page) // 20)
            before = len(seen)
            try:
                for row in page:
                    seen.setdefault(key(row), row)
                last = max((int(row["time"]) for row in page), default=start_ms)
            except (KeyError, TypeError, ValueError):
                raise ApiError(f"Unexpected {kind} response") from None
            if len(page) < PAGE:
                return list(seen.values())
            if len(seen) == before or last < start_ms:
                break
            start_ms = last
        raise ApiError(f"Could not read all of {kind}")

    def fills_since(self, user: str, start_ms: int) -> list[dict]:
        """Every fill since a time, oldest first, in execution order."""
        return self._history("userFillsByTime", lambda f: f"{f['tid']}:{f['oid']}", start_ms, user=user)

    def funding_since(self, user: str, start_ms: int) -> list[dict]:
        return self._history("userFunding", lambda f: f"{f['time']}:{f['delta']['coin']}", start_ms, user=user)

    def funding_rates(self, coin: str, start_ms: int) -> list[dict]:
        return self._history("fundingHistory", lambda f: str(f["time"]), start_ms, coin=coin)

    def price_at(self, coin: str, time_ms: int) -> Decimal:
        """The price at a full minute: that minute's open, or the last close shortly before it."""
        request = {"coin": coin, "interval": "1m", "startTime": time_ms - 3_600_000, "endTime": time_ms}
        rows = self._expect("candleSnapshot", list, req=request)
        try:
            for row in sorted(rows, key=lambda item: int(item["t"]), reverse=True):
                if int(row["t"]) == time_ms:
                    return to_decimal(row["o"], "open")
                if int(row["t"]) < time_ms:
                    return to_decimal(row["c"], "close")
        except (KeyError, TypeError, ValueError):
            raise ApiError("Unexpected candleSnapshot response") from None
        raise ApiError(f"No {coin} price at 00:00 UTC")

    def open_orders(self, user: str) -> list[dict]:
        return self._expect("frontendOpenOrders", list, user=user)

    def referral(self, user: str) -> dict:
        return self._expect("referral", dict, user=user)
