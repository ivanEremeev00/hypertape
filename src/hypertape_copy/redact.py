"""Keep key material out of logs, tracebacks and reprs."""

import logging
import re

# Any 32-byte hex value is treated as a key. This also hides transaction hashes, which is fine.
_KEY = re.compile(r"(?<![0-9a-fA-F])(?:0[xX])?[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_NAMED = re.compile(r"(?i)((?:private_?key|secret|mnemonic|seed)[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+")
MASK = "[REDACTED]"


def redact(text: object) -> str:
    return _NAMED.sub(rf"\1{MASK}", _KEY.sub(MASK, str(text)))


class Secret:
    """Hold a key so that printing, formatting or logging it never reveals it."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return MASK

    __str__ = __repr__

    def __bool__(self) -> bool:
        return bool(self._value)

    def __reduce__(self):
        raise TypeError("A secret cannot be serialized")


class RedactingFormatter(logging.Formatter):
    """Redact the final text, so exception tracebacks and arguments are covered too."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(verbose: bool = False) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)-8s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    logging.getLogger("websocket").setLevel(logging.CRITICAL)
