"""Minimal Hyperliquid signing: Keccak-256, EIP-712 and secp256k1 through libsecp256k1.

Tests compare every signature here with output of the official hyperliquid-python-sdk 0.24.1.
"""

import secrets
import threading
import time

from .redact import Secret

_MASK = (1 << 64) - 1
_ROUNDS = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)  # fmt: skip
_ROTATE = (1, 3, 6, 10, 15, 21, 28, 36, 45, 55, 2, 14, 27, 41, 56, 8, 25, 43, 62, 18, 39, 61, 20, 44)
_LANES = (10, 7, 11, 17, 18, 3, 5, 16, 8, 21, 24, 4, 15, 23, 19, 13, 12, 2, 20, 14, 22, 9, 6, 1)
_RATE = 136
_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def _rol(value: int, bits: int) -> int:
    return ((value << bits) | (value >> (64 - bits))) & _MASK


def keccak256(data: bytes) -> bytes:
    """Original Keccak padding (0x01), as used by Ethereum. Not the same as hashlib.sha3_256."""
    padded = bytearray(data) + b"\x01"
    padded += bytes(-len(padded) % _RATE)
    padded[-1] |= 0x80
    a = [0] * 25
    for start in range(0, len(padded), _RATE):
        for i in range(_RATE // 8):
            a[i] ^= int.from_bytes(padded[start + 8 * i : start + 8 * i + 8], "little")
        for constant in _ROUNDS:
            c = [a[x] ^ a[x + 5] ^ a[x + 10] ^ a[x + 15] ^ a[x + 20] for x in range(5)]
            for x in range(5):
                d = c[x - 1] ^ _rol(c[(x + 1) % 5], 1)
                for y in range(0, 25, 5):
                    a[x + y] ^= d
            lane = a[1]
            for bits, target in zip(_ROTATE, _LANES):
                a[target], lane = _rol(lane, bits), a[target]
            for y in range(0, 25, 5):
                row = a[y : y + 5]
                for x in range(5):
                    a[y + x] = row[x] ^ (~row[(x + 1) % 5] & _MASK & row[(x + 2) % 5])
            a[0] ^= constant
    return b"".join(lane.to_bytes(8, "little") for lane in a[:4])


def _key_bytes(key: Secret) -> bytes:
    text = key.reveal().strip()
    text = text[2:] if text[:2].lower() == "0x" else text
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        raw = b""
    if len(raw) != 32 or not 0 < int.from_bytes(raw, "big") < _ORDER:
        # Never include the offending value or chain the original error.
        raise ValueError("The private key is not a valid 32-byte hex value") from None
    return raw


def address_from_key(key: Secret) -> str:
    """Derive the public address. This builds no signing client."""
    from coincurve import PublicKey

    point = PublicKey.from_valid_secret(_key_bytes(key)).format(compressed=False)
    return "0x" + keccak256(point[1:])[-20:].hex()


def generate_key() -> Secret:
    while True:
        raw = secrets.token_bytes(32)
        if 0 < int.from_bytes(raw, "big") < _ORDER:
            return Secret("0x" + raw.hex())


def _encode(kind: str, value) -> bytes:
    if kind == "string":
        return keccak256(value.encode())
    if kind == "address":
        return bytes.fromhex(value[2:]).rjust(32, b"\0")
    if kind == "bytes32":
        return bytes(value)
    if kind.startswith("uint"):
        return int(value).to_bytes(32, "big")
    raise ValueError(f"Unsupported EIP-712 type {kind}")


def _struct_hash(name: str, fields: list[tuple[str, str]], values: dict) -> bytes:
    signature = f"{name}({','.join(f'{kind} {field}' for field, kind in fields)})"
    return keccak256(keccak256(signature.encode()) + b"".join(_encode(k, values[f]) for f, k in fields))


_DOMAIN = [("name", "string"), ("version", "string"), ("chainId", "uint256"), ("verifyingContract", "address")]


def eip712_digest(domain_name: str, chain_id: int, primary: str, fields: list[tuple[str, str]], message: dict) -> bytes:
    domain = {"name": domain_name, "version": "1", "chainId": chain_id, "verifyingContract": "0x" + "00" * 20}
    return keccak256(
        b"\x19\x01" + _struct_hash("EIP712Domain", _DOMAIN, domain) + _struct_hash(primary, fields, message)
    )


def action_hash(action: dict, nonce: int, expires_after: int | None = None) -> bytes:
    import msgpack

    data = msgpack.packb(action) + nonce.to_bytes(8, "big") + b"\x00"  # no vault address
    if expires_after is not None:
        data += b"\x00" + expires_after.to_bytes(8, "big")
    return keccak256(data)


class Signer:
    """The only object that signs. Dry-run never constructs one."""

    def __init__(self, key: Secret, is_mainnet: bool):
        from coincurve import PrivateKey

        self._key = PrivateKey(_key_bytes(key))
        self.address = address_from_key(key)
        self.is_mainnet = is_mainnet
        self._nonce = 0
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"Signer({self.address})"

    def next_nonce(self) -> int:
        with self._lock:
            self._nonce = max(self._nonce + 1, time.time_ns() // 1_000_000)
            return self._nonce

    def sign_digest(self, digest: bytes) -> dict:
        raw = self._key.sign_recoverable(digest, hasher=None)
        r, s = (hex(int.from_bytes(part, "big")) for part in (raw[:32], raw[32:64]))
        return {"r": r, "s": s, "v": raw[64] + 27}

    def sign_l1_action(self, action: dict, nonce: int, expires_after: int | None = None) -> dict:
        message = {
            "source": "a" if self.is_mainnet else "b",
            "connectionId": action_hash(action, nonce, expires_after),
        }
        fields = [("source", "string"), ("connectionId", "bytes32")]
        return self.sign_digest(eip712_digest("Exchange", 1337, "Agent", fields, message))

    def request(self, action: dict, expires_after: int | None = None) -> dict:
        """Build the body for POST /exchange."""
        nonce = self.next_nonce()
        body = {
            "action": action,
            "nonce": nonce,
            "signature": self.sign_l1_action(action, nonce, expires_after),
            "vaultAddress": None,
        }
        if expires_after is not None:
            body["expiresAfter"] = expires_after
        return body


def claim_rewards_action() -> dict:
    return {"type": "claimRewards"}
