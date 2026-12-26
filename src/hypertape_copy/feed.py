"""The public HyperTape feed. It suggests and validates wallets, and can do nothing else.

Only addr, style and the timestamps are read. open_positions is ignored on purpose: null there
means unknown, and execution always reads positions from Hyperliquid directly.
"""

import time
from collections.abc import Callable
from typing import Any

from .api import ApiError, http_json
from .config import ConfigError, parse_address
from .constants import COPYABLE_STYLES

MAX_AGE_S = 3600
REFRESH_S = 300


def parse_feed(raw: Any) -> tuple[int, list[dict]]:
    if not isinstance(raw, dict) or raw.get("schema_version") != 1 or not isinstance(raw.get("wallets"), list):
        raise ApiError("Unexpected feed format")
    data_ts = raw.get("data_ts")
    if isinstance(data_ts, bool) or not isinstance(data_ts, int):
        raise ApiError("The feed has no data timestamp")
    wallets = []
    for row in raw["wallets"]:
        if not isinstance(row, dict):
            continue
        try:
            address = parse_address(row.get("addr"), "addr")
        except ConfigError:
            continue
        wallets.append({**row, "addr": address})
    return data_ts, wallets


class Feed:
    def __init__(self, url: str, get: Callable[[str], Any] = http_json, clock: Callable[[], float] = time.time):
        self.url = url
        self._get = get
        self._clock = clock
        self._styles: dict[str, str] = {}
        self._data_ts = 0
        self._next = 0.0
        self.error: str | None = "not loaded yet"

    def refresh(self) -> None:
        now = self._clock()
        if now < self._next:
            return
        self._next = now + REFRESH_S
        try:
            self._data_ts, wallets = parse_feed(self._get(self.url))
            self._styles = {row["addr"]: str(row.get("style")) for row in wallets}
            self.error = None
        except ApiError as error:
            self.error = str(error)  # Keep the last good data until it is too old.

    def entry_block(self, address: str) -> str | None:
        """Explain why a feed-selected wallet may not open new exposure, or return None."""
        if abs(self._clock() - self._data_ts) > MAX_AGE_S:
            return f"the wallet feed is unavailable or stale ({self.error or 'old data'})"
        if self._styles.get(address) not in COPYABLE_STYLES:
            return "the wallet has no swing or intraday badge in the feed"
        return None
