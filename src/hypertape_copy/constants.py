"""Public constants. The builder address and fee are disclosed on every start."""

from decimal import Decimal

BUILDER_ADDRESS = "0x09aa514243B0c124E645b0c2D6f558251de248C8"
BUILDER_FEE_TENTHS_BP = 30  # tenths of a basis point: 30 = 3 bps = 0.03%
MAX_BUILDER_FEE_TENTHS_BP = 100  # Hyperliquid's cap for perps: 0.1%

SITE = "https://hypertape.tgharbor.fyi"
CONNECT_URL = f"{SITE}/connect.html"
FEED_URL = f"{SITE}/feed/wallets.json"

API_URLS = {
    "mainnet": "https://api.hyperliquid.xyz",
    "testnet": "https://api.hyperliquid-testnet.xyz",
}
WS_URLS = {
    "mainnet": "wss://api.hyperliquid.xyz/ws",
    "testnet": "wss://api.hyperliquid-testnet.xyz/ws",
}

COPYABLE_STYLES = frozenset({"swing", "intraday"})
MIN_NOTIONAL = Decimal(10)
DEFAULT_TAKER_RATE = Decimal("0.00045")
MAX_LEADERS = 10  # Hyperliquid allows 10 unique users across WebSocket user subscriptions.


def fee_percent(tenths_bp: int) -> str:
    """Format a fee the way Hyperliquid's maxFeeRate expects it: 30 -> '0.03%'."""
    return f"{(Decimal(tenths_bp) / 1000).normalize():f}%"
