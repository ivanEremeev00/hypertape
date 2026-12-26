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
    assert "innerHTML" not in SCRIPT and SCRIPT.count("localStorage.") == 2  # only used agent addresses


def test_disclosures():
    assert f'const BUILDER = "{BUILDER_ADDRESS}"' in SCRIPT and PAGE.count(BUILDER_ADDRESS) == 2
    for text in (
        "0.03% builder fee per fill, on top of Hyperliquid's fee.", "no withdrawal rights", "Revoke fee (sign 0%)",
        "never asks for a private key", "not financial advice", "If someone sent you this link, stop",
    ):  # fmt: skip
        assert text in PAGE


# The whole script in Node with a small stand-in for the browser

BROWSER = """
const elements = {}, calls = [], sent = [];
let agents = [], reply = { status: "ok" };
let stored = null;
const localStorage = { getItem: () => stored, setItem: (name, text) => { stored = text; } };
class Element {
  constructor() { this.value = this.textContent = ""; this.checked = false; this.children = []; this.listeners = {}; }
  addEventListener(name, run) { this.listeners[name] = run; }
  append(child) { this.children.push(child); }
  fire(name) { return this.listeners[name](); }
}
const document = { getElementById: (id) => elements[id] ||= new Element(), createElement: () => new Element() };
const el = document.getElementById;
el("network").value = "mainnet"; el("days").value = "90";
const window = { addEventListener() {}, dispatchEvent() {} }; window.top = window.self = window;
const location = { search: SEARCH, pathname: "/" }, history = { replaceState() {} };
const fetch = async (url, options) => {
  const body = JSON.parse(options.body);
  if (url.endsWith("/exchange")) sent.push({ url, action: body.action });
  const answer = url.endsWith("/exchange") ? reply : body.type === "extraAgents" ? agents : 0;
  if (answer === null) throw new Error("Failed to fetch.");
  return { ok: true, json: async () => answer };
};
let during = {};
window.ethereum = { on(name, run) { this.changed = run; }, request: async ({ method, params }) => {
  calls.push({ method, params });
  if (during[method]) during[method]();
  return { eth_requestAccounts: [MAIN], eth_chainId: "0xa4b1", eth_signTypedData_v4: "0x" + "ab".repeat(64) + "1b" }[method];
} };
const MAIN = "0x" + "aa".repeat(20), GOOD = "0x" + "2a".repeat(20), EVIL = "0x" + "66".repeat(20);
const settle = () => new Promise((done) => setTimeout(done, 5));
const type = (text) => { el("agent").value = text; el("agent").fire("input"); };
const confirm = () => { el("confirm").checked = true; el("confirm").fire("change"); };
const signed = () => calls.filter((c) => c.method === "eth_signTypedData_v4").map((c) => JSON.parse(c.params[1]).message);
"""


def browse(steps: str, search: str = ""):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    page = SCRIPT.replace('"use strict";', "", 1)
    code = f"""{BROWSER.replace("SEARCH", json.dumps(search))}
{page}
(async () => {{
  await el("wallets").children[0].fire("click"); await settle();
  {steps}
  await settle();
  console.log(JSON.stringify({{ signed: signed(), sent, message: el("message").textContent, value: el("agent").value,
    text: el("verify-agent").textContent, net: el("verify-network").textContent, link: el("api-link").href,
    ready: !el("approve-agent").disabled, state: el("agent-state").textContent, days: !el("days").disabled }}));
}})();"""
    return json.loads(subprocess.run([node, "-e", code], capture_output=True, text=True, check=True, timeout=20).stdout)


def test_page_signs_and_sends_exactly_the_confirmed_agent():
    out = browse('type(GOOD); confirm(); el("approve-agent").fire("click");')
    assert [m["agentAddress"] for m in out["signed"]] == ["0x" + "2a" * 20]
    assert out["sent"][0]["action"]["agentAddress"] == "0x" + "2a" * 20 and "approved" in out["message"]


@pytest.mark.parametrize("moment", ["eth_chainId", "eth_signTypedData_v4"])
@pytest.mark.parametrize(
    "change",
    [
        'el("agent").value = EVIL', "type(EVIL)", "type(EVIL); confirm()", 'el("days").value = "179"',
        'el("network").value = "testnet"', "window.ethereum.changed([EVIL])", 'el("agent").value = "0x" + "66".repeat(32)',
    ],
)  # fmt: skip
def test_b11_a_change_while_the_wallet_answers_aborts(moment, change):
    out = browse(f'type(GOOD); confirm(); during.{moment} = () => {{ {change} }}; el("approve-agent").fire("click");')
    assert out["sent"] == [] and "changed. Nothing was sent" in out["message"]
    assert [m["agentAddress"] for m in out["signed"]] == (["0x" + "2a" * 20] if "sign" in moment else [])


APPROVE = 'type(GOOD); confirm(); el("approve-agent").fire("click"); await settle();'


@pytest.mark.parametrize("left_ms, state", [(1e9, "Approved until"), (-1, "Expired")])
def test_r08_a_listed_agent_cannot_be_approved_again(left_ms, state):
    entry = f"agents = [{{ name: 'hypertape-copy', address: GOOD, validUntil: Date.now() + {left_ms} }}];"
    out = browse(f"{entry} await refresh(); {APPROVE}")
    assert not out["ready"] and out["signed"] == out["sent"] == [] and state in out["state"]
    # The list is read again before the wallet opens, because another tab may have approved it meanwhile.
    out = browse(f"type(GOOD); confirm(); {entry} {APPROVE}")
    assert not out["ready"] and out["signed"] == out["sent"] == [] and "approved before" in out["message"]


def test_r08_an_agent_is_sent_only_once():
    out = browse(APPROVE + APPROVE)
    assert len(out["sent"]) == len(out["signed"]) == 1 and not out["ready"] and "Already sent" in out["state"]
    out = browse(f"reply = null; {APPROVE} reply = {{ status: 'ok' }}; {APPROVE}")  # the answer was lost
    assert len(out["sent"]) == 1 and not out["ready"]
    out = browse(
        f"reply = {{ status: 'err', response: 'Must deposit' }}; {APPROVE} reply = {{ status: 'ok' }}; {APPROVE}"
    )
    assert len(out["sent"]) == 2 and not out["ready"]  # a clear refusal may be tried again


def test_f06_a_removed_agent_stays_blocked_after_a_reload():
    seen = "agents = [{ name: 'x', address: GOOD, validUntil: Date.now() + 1e9 }]; await refresh(); agents = [];"
    forget = "used = {}; type(EVIL); await refresh();"  # what a reload leaves: only the stored list
    for first in (APPROVE, seen):
        out = browse(f"{first} {forget} const before = sent.length; {APPROVE} sent.splice(0, before);")
        assert out["sent"] == [] and not out["ready"] and "Already sent" in out["state"]
    out = browse(f"stored = 'broken'; {APPROVE} {APPROVE}")
    assert len(out["sent"]) == 1  # an unreadable list falls back to the page's own memory
    out = browse(f'{APPROVE} el("network").value = "testnet"; el("network").fire("change"); await settle(); {APPROVE}')
    assert len(out["sent"]) == 2  # testnet has its own agents


@pytest.mark.parametrize("answer", ["null", "{}", "[{}]"])
def test_r08_an_unknown_approval_status_blocks_signing(answer):
    out = browse(f"agents = {answer}; await refresh(); {APPROVE}")
    assert not out["ready"] and out["signed"] == [] and "not known" in out["state"]


def test_b11_every_control_is_locked_while_the_wallet_answers():
    out = browse(
        "type(GOOD); confirm(); let locked;"
        'during.eth_chainId = () => { locked = ["network", "agent", "confirm", "days", "approve-agent", '
        '"approve-builder", "revoke-builder"].map(el).concat(el("wallets").children).every((e) => e.disabled); };'
        'el("approve-agent").fire("click"); await settle(); el("message").textContent = String(locked);'
    )
    assert out["message"] == "true" and out["days"]


@pytest.mark.parametrize("secret", ["66" * 32, "0x" + "66" * 32, "0x" + "66" * 21, "abandon ability able"])
def test_b11_a_pasted_secret_is_cleared_on_input_and_never_used(secret):
    out = browse(f'type("{secret}"); confirm(); el("approve-agent").fire("click");')
    assert out["value"] == out["text"] == "" and out["signed"] == out["sent"] == []


def test_b11_an_address_set_without_an_input_event_is_not_confirmed():
    out = browse('type(GOOD); confirm(); el("agent").value = EVIL; el("approve-agent").fire("click");')
    assert out["signed"] == [] and "confirm it again" in out["message"]


def test_h08_the_full_agent_address_is_shown_in_a_wrapping_block():
    out = browse("", "?agent=0x" + "2A" * 20)
    assert out["text"] == "0x" + "2A" * 20 and out["net"] == "Mainnet" and not out["ready"]
    assert re.search(r"\.verify code \{[^}]*overflow-wrap: anywhere", PAGE)


def test_n01_agent_removal_follows_the_network():
    assert browse("")["link"] == "https://app.hyperliquid.xyz/API"
    out = browse("type(GOOD);", "?network=testnet")
    assert out["link"] == "https://app.hyperliquid-testnet.xyz/API" and out["net"] == "Testnet"
