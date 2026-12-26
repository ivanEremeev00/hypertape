"""The static connect page: EIP-712 payloads, content policy and disclosures."""

import base64
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from hypertape_copy.constants import BUILDER_ADDRESS
from hypertape_copy.redact import Secret
from hypertape_copy.signing import Signer, eip712_digest

PAGE = (Path(__file__).resolve().parents[1] / "docs" / "connect.html").read_text(encoding="utf-8")
SCRIPT = re.search(r"<script>(.*?)</script>", PAGE, re.DOTALL)[1]
BUILDER = "0x09aa514243b0c124e645b0c2d6f558251de248c8"
NONCE = 1798000000000
DAYS = 81
UNTIL = NONCE + DAYS * 86_400_000


def run_js(expression: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    block = SCRIPT.split("// payloads:start", 1)[1].split("\n", 1)[1].split("// payloads:end", 1)[0]
    code = f"{block}\nconsole.log(JSON.stringify({expression}));"
    return json.loads(subprocess.run([node, "-e", code], capture_output=True, text=True, check=True, timeout=20).stdout)


def sign(typed: dict) -> dict:
    fields = [(item["name"], item["type"]) for item in typed["types"][typed["primaryType"]]]
    domain = typed["domain"]
    assert domain["verifyingContract"] == "0x" + "00" * 20 and domain["version"] == "1"
    digest = eip712_digest(domain["name"], domain["chainId"], typed["primaryType"], fields, typed["message"])
    return Signer(Secret("11" * 32), True).sign_digest(digest)


def test_approve_agent_payload():
    action = run_js(f'agentAction("0x{"2A" * 20}", {DAYS}, "mainnet", 42161, {NONCE})')
    assert action == {
        "type": "approveAgent", "hyperliquidChain": "Mainnet", "signatureChainId": "0xa4b1",
        "agentAddress": "0x" + "2a" * 20, "agentName": f"hypertape-copy valid_until {UNTIL}", "nonce": NONCE,
    }  # fmt: skip
    typed = run_js(f"typedData({json.dumps(action)})")
    assert typed["primaryType"] == "HyperliquidTransaction:ApproveAgent"
    assert typed["domain"]["chainId"] == 42161
    assert set(typed["message"]) == {"hyperliquidChain", "agentAddress", "agentName", "nonce"}


@pytest.mark.parametrize(
    "network, r, s, v",
    [
        ("mainnet", "2511ab8337c49a1a45866a2c34fa853bdcf7f98576e9eb67caf46c420d68aaaa",
         "56377ac68561db7623ba27ed178d97f9cce2583499d015cef5115df3d32b3686", 27),
        ("testnet", "4d599124ec64081bc229f39c60c5e65133e2d045c95dbcfdcc76f85145500bdc",
         "52da4157ce31fe4663ec7abed36d1b9c59c230b46dd4080f1aff2014028b774d", 28),
    ],
)  # fmt: skip
def test_builder_fee_signature_matches_the_official_sdk(network, r, s, v):
    # 0x66eee is the signing chain that hyperliquid-python-sdk 0.24.1 uses.
    action = run_js(f'builderAction(MAX_FEE_RATE, "{network}", 0x66eee, {NONCE})')
    assert action["maxFeeRate"] == "0.03%" and action["builder"] == BUILDER
    assert sign(run_js(f"typedData({json.dumps(action)})")) == {"r": "0x" + r, "s": "0x" + s, "v": v}


@pytest.mark.parametrize(
    "network, r, s, v",
    [
        ("Mainnet", "21e842c3b3d91a16807c1b3d992bcebaa7218debf2ae3dc626899936663a21ea",
         "5b993e8679f988e301edb51d15d86b741a2f15b72c94050cdc98d2ab55c86d00", 27),
        ("Testnet", "f9f5aa2fa199467fa7082510e89f1db871494c12261912a83a775b0b83c8ee1a",
         "732b370208883f387da8a339d6ed6a4aeddfe2ab48cd98d4b5bbdfcaa9201da5", 27),
    ],
)  # fmt: skip
def test_agent_signature_matches_the_official_sdk(network, r, s, v):
    action = {
        "type": "approveAgent", "hyperliquidChain": network, "signatureChainId": "0x66eee",
        "agentAddress": "0x" + "22" * 20, "agentName": "hypertape-copy valid_until 1805000000000", "nonce": NONCE,
    }  # fmt: skip
    assert sign(run_js(f"typedData({json.dumps(action)})")) == {"r": "0x" + r, "s": "0x" + s, "v": v}


def test_revoke_and_signature_helpers():
    assert run_js(f'builderAction("0%", "mainnet", 1, {NONCE}).maxFeeRate') == "0%"
    signature = "0x" + "ab" * 32 + "cd" * 32
    expected = {"r": "0x" + "ab" * 32, "s": "0x" + "cd" * 32, "v": 28}
    assert run_js(f'[splitSignature("{signature}01"), splitSignature("{signature}1c")]') == [expected, expected]
    keys = [f'"{"a1" * 32}"', f'"0x{"a1" * 32}"', '"one two three four five six seven eight nine ten eleven twelve"']
    assert run_js(f"[{','.join(f'looksLikeKey({k})' for k in keys)}, looksLikeKey('0x{'a1' * 20}')]") == [
        True, True, True, False,
    ]  # fmt: skip


def test_content_policy_allows_only_this_script_and_hyperliquid():
    policy = re.search(r'Content-Security-Policy" content="([^"]+)"', PAGE)[1]
    digest = base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in policy, f"Update the policy hash to sha256-{digest}"
    assert "default-src 'none'" in policy
    assert "connect-src https://api.hyperliquid.xyz https://api.hyperliquid-testnet.xyz;" in policy
    assert PAGE.count("<script") == 1 and not re.search(r'src="(?:https?:)?//|@import|\son\w+="', PAGE)
    assert "innerHTML" not in SCRIPT and "localStorage" not in SCRIPT


def test_disclosures():
    assert f'const BUILDER = "{BUILDER_ADDRESS}"' in SCRIPT and PAGE.count(BUILDER_ADDRESS) == 2
    for text in (
        "0.03% builder fee per fill, on top of Hyperliquid's fee.", "no withdrawal rights", "Revoke fee (sign 0%)",
        "never asks for a private key", "not financial advice", "If someone sent you this link, stop",
    ):  # fmt: skip
        assert text in PAGE
