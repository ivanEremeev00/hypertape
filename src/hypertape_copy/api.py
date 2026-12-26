"""Read-only Hyperliquid client. Anything unexpected raises ApiError, which callers treat as HOLD."""

import json
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any

from .constants import API_URLS

MAX_RESPONSE = 20 * 1024 * 1024
UNIFIED_MODES = {"unifiedAccount", "portfolioMargin"}
STANDARD_MODES = {"default", "disabled", "dexAbstraction"}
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


@dataclass(frozen=True)
class Account:
    """One account at one moment. equity_low and equity_high bound equity in unified accounts."""

    time_ms: int
    equity_low: Decimal
    equity_high: Decimal
    notional: Decimal
    positions: dict[str, Position] = field(default_factory=dict)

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


class WeightBudget:
    """Client-side cap on info request weight. Hyperliquid allows 1,200 per minute per IP."""

    def __init__(self, per_minute: int = 600, clock: Callable[[], float] = time.monotonic):
        self.per_minute = per_minute
        self.clock = clock
        self._spent: deque[tuple[float, int]] = deque()

    def spend(self, weight: int) -> None:
        now = self.clock()
        while self._spent and self._spent[0][0] <= now - 60:
            self._spent.popleft()
        if sum(w for _, w in self._spent) + weight > self.per_minute:
            raise ApiError("Local API weight budget is used up")
        self._spent.append((now, weight))


class InfoClient:
    MODE_TTL = 600

    def __init__(self, network: str, post: Callable[[str, dict], Any] = http_json, budget: WeightBudget | None = None):
        self.url = API_URLS[network] + "/info"
        self._post = post
        self._budget = budget or WeightBudget()
        self._modes: dict[str, tuple[float, str]] = {}

    def query(self, kind: str, **params) -> Any:
        self._budget.spend(WEIGHTS.get(kind, 20))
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
        universe = self._expect("meta", dict).get("universe")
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

    def _mode(self, user: str) -> str:
        cached = self._modes.get(user)
        if cached and time.monotonic() - cached[0] < self.MODE_TTL:
            return cached[1]
        mode = self.query("userAbstraction", user=user)
        if not isinstance(mode, str) or mode not in UNIFIED_MODES | STANDARD_MODES:
            raise ApiError("Unknown account mode")
        self._modes[user] = (time.monotonic(), mode)
        return mode

    def account(self, user: str) -> Account:
        """Read positions and equity.

        In unified and portfolio-margin accounts the perps accountValue is not meaningful: it is
        often zero for a funded wallet. Equity comes from the spot USDC balance there. Whether that
        balance includes unrealized PnL is not documented, so both bounds are kept.
        """
        mode = self._mode(user)
        raw = self._expect("clearinghouseState", dict, user=user)
        try:
            time_ms = int(raw["time"])
            summary, rows = raw["marginSummary"], raw["assetPositions"]
            if not isinstance(rows, list):
                raise TypeError
            positions, unrealized = {}, Decimal(0)
            for row in rows:
                item = row["position"]
                size = to_decimal(item["szi"], "szi")
                unrealized += to_decimal(item["unrealizedPnl"], "unrealizedPnl")
                if size:
                    if item["coin"] in positions:
                        raise TypeError
                    positions[item["coin"]] = Position(
                        size, to_decimal(item["entryPx"], "entryPx"), to_decimal(item["leverage"]["value"], "leverage")
                    )
            notional = to_decimal(summary["totalNtlPos"], "totalNtlPos")
            low = high = to_decimal(summary["accountValue"], "accountValue")
        except (KeyError, TypeError, ValueError):
            raise ApiError("Unexpected clearinghouseState response") from None
        if mode in UNIFIED_MODES:
            cash = self._spot_usdc(user)
            low, high = sorted((cash, cash + unrealized))
        return Account(time_ms, low, high, notional, positions)

    def _spot_usdc(self, user: str) -> Decimal:
        balances = self._expect("spotClearinghouseState", dict, user=user).get("balances")
        if not isinstance(balances, list):
            raise ApiError("Unexpected spotClearinghouseState response")
        try:
            return sum((to_decimal(b["total"], "total") for b in balances if b["coin"] == "USDC"), Decimal(0))
        except (KeyError, TypeError):
            raise ApiError("Unexpected spotClearinghouseState response") from None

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

    def taker_rate(self, user: str) -> Decimal:
        rate = to_decimal(self._expect("userFees", dict, user=user).get("userCrossRate"), "userCrossRate")
        if not 0 <= rate < Decimal("0.01"):
            raise ApiError("Implausible taker fee")
        return rate

    def order_status(self, user: str, cloid: str) -> dict:
        return self._expect("orderStatus", dict, user=user, oid=cloid)

    def fills_since(self, user: str, start_ms: int) -> list[dict]:
        return self._expect("userFillsByTime", list, user=user, startTime=start_ms)

    def open_orders(self, user: str) -> list[dict]:
        return self._expect("frontendOpenOrders", list, user=user)

    def referral(self, user: str) -> dict:
        return self._expect("referral", dict, user=user)
