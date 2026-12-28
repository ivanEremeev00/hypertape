"""CopyHarbor links, copy plans, resources, prompts and discovery of the MCP server. No network."""

import json
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import TimeoutError as FutureTimeout
from threading import Thread
from urllib.error import URLError

import pytest

import copyharbor
import hypertape_http
import hypertape_mcp as mcp
from hypertape_copy import constants
from hypertape_copy.cli import main, parser
from hypertape_copy.config import load_config, parse_config, render_config
from hypertape_copy.engine import MIN_LEADER_EQUITY

SITE = "https://copy.tgharbor.fyi"


def addr(n: int) -> str:
    return "0x" + f"{n:02x}" * 20


SWING, INTRADAY, THIRD, FOURTH, SCALP, CUSTOM = map(addr, (0xA1, 0xA2, 0xA3, 0xA4, 0xB1, 0xC1))


def row(address, rank, style="swing", **changes):
    return {
        "addr": address, "rank": rank, "style": style, "score": 5.0, "av": 50_000, "pnl_30d": 10, "pnl_90d": 20,
        "max_dd": 0.1234, "fills_day": 3.0, "median_hold_min": None, "open_positions": [{}], "copyable": True,
        **changes,
    }  # fmt: skip


@pytest.fixture
def feed(wallet_lists):
    """A current feed of four copyable wallets and one filtered wallet, all eligible unless changed."""
    data = {
        "schema_version": 1, "data_ts": int(time.time()) - 60,
        "wallets": [row(SWING, 1), row(INTRADAY, 2, "intraday"), row(THIRD, 3), row(FOURTH, 4)],
        "filtered_wallets": [
            row(SCALP, 5, "scalp", copyable=False, fills_day=300, filter_reason="High-frequency: 300 fills/day")
        ],
    }  # fmt: skip
    wallet_lists[copyharbor.FEED_URL] = data
    wallet_lists[copyharbor.LEADERS_URL] = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "leaders": [
            {"address": a, "eligible": True, "reason": None, "equity_usd": 9000}
            for a in (SWING, INTRADAY, THIRD, FOURTH)
        ],
    }
    return data


@pytest.fixture
def verdicts(feed, wallet_lists):
    return {v["address"]: v for v in wallet_lists[copyharbor.LEADERS_URL]["leaders"]}


def slow_fills(count=5, gap_h=24):
    return [
        {"time": i * gap_h * 3_600_000, "coin": "BTC", "dir": "Open Long", "px": "1", "sz": "1", "closedPnl": "0"}
        for i in range(count)
    ]


class Hyperliquid:
    """Answers per wallet. An exception is raised instead of returned."""

    def __init__(self):
        self.calls = []
        self.mode, self.fills, self.value, self.usdc, self.upnl = "default", slow_fills(), "5000", None, "0"

    def __call__(self, payload):
        self.calls.append(payload["type"])
        positions = [{"position": {"szi": "1", "coin": "BTC", "unrealizedPnl": self.upnl, "positionValue": "10"}}]
        answer = {
            "userFills": self.fills,
            "userAbstraction": self.mode,
            "clearinghouseState": {
                "marginSummary": {"accountValue": self.value, "totalMarginUsed": "0", "totalNtlPos": "0"},
                "assetPositions": positions,
            },
            "spotClearinghouseState": {"balances": [{"coin": "USDC", "total": self.usdc}] if self.usdc else []},
            "metaAndAssetCtxs": [{"universe": []}, []],
            "allMids": {"BTC": "1"},
        }[payload["type"]]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def chain(monkeypatch):
    fake = Hyperliquid()
    monkeypatch.setattr(mcp, "post_info", fake)
    return fake


def rpc(method, **params):
    return mcp.dispatch({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})


def call(name, **arguments):
    result = rpc("tools/call", name="hyperliquid_" + name, arguments=arguments)["result"]
    assert not result.get("isError"), result
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result["structuredContent"]


def error(name, **arguments):
    result = rpc("tools/call", name="hyperliquid_" + name, arguments=arguments)["result"]
    assert result["isError"]
    return result["content"][0]["text"]


def plan(*wallets, **arguments):
    return call("build_copy_plan", wallets=list(wallets), **arguments)


# Links in wallet results

OLD_FIELDS = {
    "wallet_positions": {
        "address", "account_value_usd", "total_notional_usd", "margin_used_usd", "margin_ratio_pct", "positions",
    },
    "wallet_fills": {"address", "fills"},
    "wallet_copyability": {
        "address", "open_positions_count", "fills_analyzed", "time_span_hours", "fills_per_day",
        "estimated_hold_minutes", "closed_trades_count", "win_rate_pct", "net_closed_pnl_usd", "total_volume_usd",
        "unique_coins", "classification", "copyability_score", "verdict_summary", "next_step",
    },
}  # fmt: skip


@pytest.mark.parametrize("name", OLD_FIELDS)
def test_wallet_results_only_gain_copyharbor_actions(chain, name):
    chain.fills = []
    mixed = "0x" + "aB" * 20
    data = call(name, address=mixed)
    old = OLD_FIELDS[name] | {"realtime_alerts", "wallet_report_url", "copy_app_url"}
    assert set(data) == old | {"copyharbor_actions"}
    assert data["address"] == mixed and data["copy_app_url"].endswith("&mode=paper")
    actions = data["copyharbor_actions"]
    warning = actions.pop("warning", None)
    assert (warning is not None) == (name == "wallet_copyability")
    assert actions == {
        "copy_launch_url": f"{SITE}/app/?wallets={mixed.lower()}",
        "paper_launch_url": f"{SITE}/app/?wallets={mixed.lower()}&mode=paper",
        "wallet_markdown_url": f"{SITE}/w/{mixed.lower()}",
    }


def test_market_tools_have_no_wallet_links(chain):
    for name in ("top_markets", "funding_extremes", "mid_prices"):
        assert "copyharbor_actions" not in call(name)


def test_only_a_wallet_that_is_too_fast_gets_a_warning(chain):
    assert "warning" not in call("wallet_copyability", address=CUSTOM)["copyharbor_actions"]
    chain.fills = slow_fills(200, gap_h=0.01)
    data = call("wallet_copyability", address=CUSTOM)
    assert data["classification"] == "HFT_NOISE" and "Not recommended" in data["copyharbor_actions"]["warning"]


def test_tracked_wallets_link_to_their_markdown_report(chain, feed, monkeypatch):
    def link(address):
        return call("wallet_fills", address=address)["copyharbor_actions"]["wallet_markdown_url"]

    chain.fills = []
    assert link(SWING) == f"{SITE}/w/{SWING}"  # Local stdio does not contact CopyHarbor for this.
    token = mcp.INFO_CACHE.set(hypertape_http.InfoCache(hypertape_http.WeightBudget(10_000)))
    try:
        assert link(SWING.upper().replace("X", "x")) == f"{SITE}/wallets/{SWING}.md"
        assert link(SCALP) == f"{SITE}/wallets/{SCALP}.md"
        assert link(CUSTOM) == f"{SITE}/w/{CUSTOM}"
    finally:
        mcp.INFO_CACHE.reset(token)


# Top wallets


def test_top_wallets_links_the_first_three_eligible(chain, feed, verdicts):
    verdicts[SWING] |= {"eligible": False, "reason": "portfolio margin is not supported", "equity_usd": 0.0}
    data = call("top_wallets", limit=2)
    first, second = data["wallets"]
    assert (first["address"], first["eligible"], second["eligible"]) == (SWING, False, True)
    assert "portfolio margin" in first["ineligible_reason"] and "warning" in first["copyharbor_actions"]
    assert "warning" not in second["copyharbor_actions"] and second["max_drawdown_pct"] == 12.34
    top = f"{SITE}/app/?wallets={INTRADAY},{THIRD},{FOURTH}"
    assert data["copyharbor_actions"] == {
        "top3_wallets": [INTRADAY, THIRD, FOURTH],
        "copy_top3_launch_url": top, "paper_top3_launch_url": top + "&mode=paper",
    }  # fmt: skip
    assert SCALP not in json.dumps(data) and chain.calls == []


def test_top_wallets_by_style_and_bad_input(chain, feed):
    data = call("top_wallets", style="intraday")
    assert [w["address"] for w in data["wallets"]] == [INTRADAY] == data["copyharbor_actions"]["top3_wallets"]
    assert "style" in error("top_wallets", style="scalp") and "limit" in error("top_wallets", limit="5")


def test_without_verdicts_the_top_three_are_checked_live(chain, feed, wallet_lists):
    del wallet_lists[copyharbor.LEADERS_URL]
    data = call("top_wallets")
    assert data["copyharbor_actions"]["top3_wallets"] == [SWING, INTRADAY, THIRD]
    assert [w["eligible"] for w in data["wallets"]] == [True, True, True, None]
    chain.mode = URLError("offline")
    data = call("top_wallets")  # Unknown is never presented as eligible.
    assert data["copyharbor_actions"]["copy_top3_launch_url"] is None


@pytest.mark.parametrize("change", [
    None, {"data_ts": 1}, {"data_ts": "now"}, {"schema_version": 2}, {"wallets": None},
])  # fmt: skip
def test_a_missing_stale_or_malformed_feed_is_an_error(chain, wallet_lists, feed, change):
    if change is None:
        del wallet_lists[copyharbor.FEED_URL]
    else:
        feed.update(change)
    for name in ("top_wallets", "build_copy_plan"):
        assert "feed is unavailable" in error(name)


def test_feed_rows_are_untrusted(chain, feed):
    feed["wallets"][:0] = [
        None, {"addr": "0x1"}, {"addr": "javascript:alert(1)"}, row(CUSTOM, 0, copyable=False),
        row(addr(0xC2), 0, "scalp"), row(addr(0xC3), 0, None),
    ]  # fmt: skip
    feed["wallets"][-1] |= {"pnl_90d": "1; rm", "av": True, "open_positions": None}
    data = call("top_wallets")
    assert [w["address"] for w in data["wallets"]] == [SWING, INTRADAY, THIRD, FOURTH]
    last = data["wallets"][-1]
    assert (last["pnl_90d_usd"], last["account_value_usd"], last["open_positions_count"]) == (None, None, None)


def test_the_lists_are_cached_and_an_outage_keeps_the_last_copy(feed, wallet_lists, monkeypatch):
    now, reads = [1000.0], []
    original = copyharbor.get_json
    monkeypatch.setattr(copyharbor, "monotonic", lambda: now[0])
    monkeypatch.setattr(copyharbor, "get_json", lambda url: reads.append(url) or original(url))
    for later, count in ((0, 1), (119, 1), (120, 2)):
        now[0] = 1000 + later
        assert SWING in copyharbor.FEED.get()["rows"] and len(reads) == count
    wallet_lists.clear()
    now[0] += 120
    assert copyharbor.FEED.get() and copyharbor.FEED.get() and len(reads) == 3
    monkeypatch.setattr(copyharbor, "time", lambda: time.time() + 3700)
    assert copyharbor.FEED.get() is None and SWING in copyharbor.FEED.known()


# Copy plans


def test_plan_for_feed_wallets(chain, feed):
    data = plan(SWING, SCALP, SWING.upper().replace("X", "x"))
    assert [w["address"] for w in data["eligible_wallets"]] == [SWING]
    (excluded,) = data["excluded_wallets"]
    assert (excluded["address"], excluded["reason_code"]) == (SCALP, "HFT_OR_SCALP")
    assert excluded["reason"] == "High-frequency: 300 fills/day" in excluded["copyharbor_actions"]["warning"]
    assert (data["mode"], data["selection"], data["budget_usd"]) == ("paper", "requested", 200)
    assert data["hosted_launch_url"] == f"{SITE}/app/?wallets={SWING}&mode=paper"
    assert data["recommended_limits"] == {
        "max_order_usd": 50, "max_coin_usd": 120, "max_total_usd": 200, "max_leverage": 3, "max_daily_loss_usd": 25,
    }  # fmt: skip
    fee = data["fee_summary"]
    assert (fee["builder_fee_pct_per_live_fill"], fee["subscription_usd"], fee["paper_mode"]) == (0.03, 0, "free")
    assert chain.calls == []


def test_live_plan_has_no_paper_link(chain, feed):
    data = plan(SWING, INTRADAY, mode="live")
    assert data["hosted_launch_url"] == f"{SITE}/app/?wallets={SWING},{INTRADAY}"
    commands = data["self_hosted_cli_commands"]
    assert commands[-1] == "hypertape-copy run --live" and "--account 0xYOUR_ACCOUNT" in commands[2]
    assert any(c.startswith("#") and "clear yes" in c for c in commands)
    assert not any("--live" in c for c in plan(SWING)["self_hosted_cli_commands"])


@pytest.mark.parametrize("arguments", [{}, {"wallets": []}, {"wallets": None}])
def test_an_empty_list_picks_three(chain, feed, verdicts, arguments):
    verdicts[INTRADAY] |= {"eligible": False, "reason": "its equity is under 1000 USD", "equity_usd": 400}
    data = call("build_copy_plan", **arguments)
    assert data["selection"] == "auto_top3"
    assert [w["address"] for w in data["eligible_wallets"]] == [SWING, THIRD, FOURTH]
    assert [(w["address"], w["reason_code"]) for w in data["excluded_wallets"]] == [(INTRADAY, "LOW_EQUITY")]


def test_custom_wallets_are_checked_live(chain, feed):
    data = plan(CUSTOM)
    (wallet,) = data["eligible_wallets"]
    assert wallet["classification"] == "COPYABLE_POSITION" and wallet["tracked"] is False
    assert sorted(chain.calls) == ["clearinghouseState", "userAbstraction", "userFills"]
    assert f"--leader {CUSTOM}" in data["self_hosted_cli_commands"][2]


@pytest.mark.parametrize("changes, code", [
    ({"fills": slow_fills(200, gap_h=0.01)}, "HFT_OR_SCALP"),
    ({"fills": slow_fills(60, gap_h=1)}, "HFT_OR_SCALP"),
    ({"fills": []}, "TOO_FEW_FILLS"),
    ({"mode": "portfolioMargin"}, "NON_USDC_COLLATERAL"),
    ({"mode": "unifiedAccount"}, "NON_USDC_COLLATERAL"),
    ({"mode": "unifiedAccount", "usdc": "999"}, "LOW_EQUITY"),
    ({"mode": "unifiedAccount", "usdc": "999", "upnl": "1"}, None),
    ({"mode": "unifiedAccount", "usdc": "1000", "upnl": "-900"}, None),  # like the bot, open losses do not count
    ({"value": "999.99"}, "LOW_EQUITY"),
    ({"value": "nan"}, "LOW_EQUITY"),
    ({"mode": "somethingNew"}, "CHECK_FAILED"),
    ({"mode": URLError("HTTP 429")}, "CHECK_FAILED"),
    ({"fills": {"error": 1}}, "CHECK_FAILED"),
    ({"fills": FutureTimeout()}, "CHECK_FAILED"),
])  # fmt: skip
def test_live_check_reasons(chain, wallet_lists, changes, code):
    vars(chain).update(changes)
    data = plan(CUSTOM)  # works during a feed outage too
    if code is None:
        assert len(data["eligible_wallets"]) == 1
        return
    assert [w["reason_code"] for w in data["excluded_wallets"]] == [code]
    assert data["eligible_wallets"] == [] and data["self_hosted_cli_commands"] == []
    assert data["hosted_launch_url"] is None


def test_a_slow_check_is_left_out(chain, feed, monkeypatch):
    monkeypatch.setattr(copyharbor, "wait", lambda jobs, timeout: (set(), set(jobs)))
    data = plan(SWING)
    assert data["excluded_wallets"][0]["reason_code"] == "CHECK_FAILED" and data["hosted_launch_url"] is None


def test_plan_warns_about_a_fast_feed_wallet(chain, feed):
    feed["wallets"][0]["fills_day"] = 94.2
    (wallet,) = plan(SWING)["eligible_wallets"]
    assert "94.2 fills per day" in wallet["warnings"][0] and "HFT_NOISE" in wallet["warnings"][0]


@pytest.mark.parametrize("budget, order, coin, total, loss", [
    (20, 12, 12, 20, 5), (100, 25, 60, 100, 12.5), (1000, 250, 600, 1000, 125),
    (25_000, 5000, 15_000, 25_000, 3125), (100_000, 5000, 15_000, 25_000, 3125),
])  # fmt: skip
def test_limits_follow_the_budget(chain, feed, budget, order, coin, total, loss):
    data = plan(SWING, budget_usd=budget, max_leverage=1.5)
    assert data["recommended_limits"] == {
        "max_order_usd": order, "max_coin_usd": coin, "max_total_usd": total, "max_leverage": 1.5,
        "max_daily_loss_usd": loss,
    }  # fmt: skip
    assert order * 0.9 >= constants.MIN_NOTIONAL and order <= coin <= total <= budget
    assert any("at most $25,000" in note for note in data["notes"]) == (budget > 25_000)


@pytest.mark.parametrize("arguments, word", [
    ({"wallets": ["0x1"]}, "address"), ({"wallets": [SWING, 5]}, "address"), ({"wallets": SWING}, "list"),
    ({"wallets": [addr(i) for i in range(11)]}, "at most 10"), ({"wallets": [SWING + "\n"]}, "address"),
    ({"budget_usd": 19.99}, "budget_usd"), ({"budget_usd": 100_001}, "budget_usd"), ({"budget_usd": "200"}, "budget_usd"),
    ({"budget_usd": True}, "budget_usd"), ({"budget_usd": float("nan")}, "budget_usd"), ({"budget_usd": 10**400}, "budget_usd"),
    ({"max_leverage": 0.5}, "max_leverage"), ({"max_leverage": 5.1}, "max_leverage"), ({"max_leverage": None}, "max_leverage"),
    ({"direction": "inverse"}, "direction"), ({"direction": None}, "direction"), ({"direction": []}, "direction"),
    ({"stop_loss_pct": 0.99}, "stop_loss_pct"), ({"stop_loss_pct": 95.1}, "stop_loss_pct"), ({"stop_loss_pct": True}, "stop_loss_pct"),
    ({"stop_loss_pct": "8"}, "stop_loss_pct"), ({"take_profit_pct": 0}, "take_profit_pct"), ({"take_profit_pct": 501}, "take_profit_pct"),
    ({"take_profit_pct": float("nan")}, "take_profit_pct"), ({"mode": "LIVE"}, "mode"), ({"mode": []}, "mode"), ({"private_key": "x"}, "Unexpected argument"),
])  # fmt: skip
def test_bad_plan_input_never_reaches_the_network(chain, feed, arguments, word):
    assert word in error("build_copy_plan", **arguments) and chain.calls == []


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_plan_commands_are_real(chain, feed, tmp_path, mode):
    """Every command parses, and the sed line really sets the limits in a new config."""
    data = plan(SWING, CUSTOM, mode=mode, budget_usd=333, max_leverage=2)
    commands = data["self_hosted_cli_commands"]
    for line in commands:
        if line.startswith("hypertape-copy "):
            parser().parse_args(shlex.split(line)[1:])
    config = tmp_path / "config.toml"
    config.write_text(render_config(addr(1), None, (CUSTOM,), (SWING,), "mainnet"))
    (sed,) = [line for line in commands if line.startswith("sed ")]
    subprocess.run(shlex.split(sed.replace(copyharbor.CONFIG, str(config))), check=True)
    parsed = parse_config(config.read_text(), config)
    for name, value in data["recommended_limits"].items():
        assert float(getattr(parsed.limits, name)) == value
    assert parsed.mode == "dry-run" and parsed.dry_run_equity_usd == (333 if mode == "paper" else 1000)


def test_plan_carries_direction_and_stops(chain, feed, tmp_path):
    data = plan(SWING, INTRADAY, SCALP, direction="fade", stop_loss_pct=8, take_profit_pct=20.5)
    assert (data["direction"], data["stop_loss_pct"], data["take_profit_pct"]) == ("fade", 8, 20.5)
    tail = "&direction=fade&sl=8&tp=20.5"
    assert data["hosted_launch_url"] == f"{SITE}/app/?wallets={SWING},{INTRADAY}&mode=paper{tail}"
    for wallet in data["eligible_wallets"] + data["excluded_wallets"]:
        links, address = wallet["copyharbor_actions"], wallet["address"]
        assert links["copy_launch_url"] == f"{SITE}/app/?wallets={address}{tail}"
        assert links["paper_launch_url"] == f"{SITE}/app/?wallets={address}&mode=paper{tail}"
    assert any("Fade" in note for note in data["notes"]) and any("Stop-loss" in note for note in data["notes"])
    (init,) = [line for line in data["self_hosted_cli_commands"] if line.startswith("hypertape-copy init")]
    config = tmp_path / "config.toml"
    assert main([*shlex.split(init)[1:], "--config", str(config)]) == 0
    saved = load_config(config)
    assert (saved.direction, float(saved.stop_loss_pct), float(saved.take_profit_pct)) == ("fade", 8, 20.5)


def test_plan_without_the_new_settings_is_unchanged(chain, feed):
    data = plan(SWING, direction="copy", stop_loss_pct=None, take_profit_pct=None)
    assert data == plan(SWING)
    assert (data["direction"], data["stop_loss_pct"], data["take_profit_pct"]) == ("copy", None, None)
    assert not re.search(r"direction|[?&][st][lp]=|--stop|--take|Fade|Stop-loss", json.dumps(
        [data["hosted_launch_url"], data["eligible_wallets"], data["self_hosted_cli_commands"], data["notes"]]
    ).replace("mode, direction and stops", ""))  # fmt: skip


@pytest.mark.parametrize("name, value, shown", [
    ("stop_loss_pct", 1, "sl=1"), ("stop_loss_pct", 95, "sl=95"), ("stop_loss_pct", 8.129, "sl=8.13"),
    ("take_profit_pct", 1.0, "tp=1"), ("take_profit_pct", 500, "tp=500"), ("take_profit_pct", 499.99, "tp=499.99"),
])  # fmt: skip
def test_stops_in_links(chain, feed, name, value, shown):
    assert plan(SWING, **{name: value})["hosted_launch_url"].endswith(f"&mode=paper&{shown}")


def test_constants_match_the_bot():
    assert copyharbor.BUILDER_ADDRESS == constants.BUILDER_ADDRESS
    assert f"{copyharbor.FEE_PCT}%" == constants.fee_percent(constants.BUILDER_FEE_TENTHS_BP)
    assert (copyharbor.MAX_WALLETS, copyharbor.MIN_EQUITY_USD) == (constants.MAX_LEADERS, MIN_LEADER_EQUITY)


# Resources and prompts


def test_resources(chain, feed):
    listed = rpc("resources/list")["result"]["resources"]
    assert [r["uri"] for r in listed] == [
        "copyharbor://overview", "copyharbor://top-wallets", "copyharbor://agent-workflow",
    ]  # fmt: skip
    for item in listed:
        (content,) = rpc("resources/read", uri=item["uri"])["result"]["contents"]
        assert (content["uri"], content["mimeType"]) == (item["uri"], item["mimeType"]) and content["text"]
    top = json.loads(rpc("resources/read", uri="copyharbor://top-wallets")["result"]["contents"][0]["text"])
    assert top["wallets"][0]["address"] == SWING
    assert constants.BUILDER_ADDRESS in copyharbor.OVERVIEW and "0.03%" in copyharbor.OVERVIEW
    for text in (copyharbor.WORKFLOW, mcp.INSTRUCTIONS):
        assert re.search(r"Never ask for.*seed phrase", text)
        assert set(re.findall(r"hyperliquid_\w+", text)) <= mcp.TOOLS.keys()


@pytest.mark.parametrize("uri", [None, 5, [], "copyharbor://nope", "file:///etc/passwd"])
def test_unknown_resource(uri):
    assert rpc("resources/read", uri=uri)["error"]["code"] == -32002


def test_a_feed_outage_is_a_resource_error():
    reply = rpc("resources/read", uri="copyharbor://top-wallets")
    assert reply["error"]["code"] == -32603 and "unavailable" in reply["error"]["message"]


def test_prompts():
    listed = {p["name"]: p for p in rpc("prompts/list")["result"]["prompts"]}
    assert set(listed) == {"pick-hyperliquid-wallets", "check-wallet-before-copying"}
    assert listed["check-wallet-before-copying"]["arguments"][0]["required"] is True
    pick = rpc("prompts/get", name="pick-hyperliquid-wallets", arguments={"budget_usd": "750.5", "mode": "live"})
    check = rpc("prompts/get", name="check-wallet-before-copying", arguments={"address": SWING})
    texts = [reply["result"]["messages"][0]["content"]["text"] for reply in (pick, check)]
    assert "budget_usd=750.5 and mode=live" in texts[0] and SWING in texts[1]
    assert "budget_usd=200 and mode=paper" in json.dumps(rpc("prompts/get", name="pick-hyperliquid-wallets"))
    for text in texts:
        assert "never ask me for a private key" in text
        used = set(re.findall(r"hyperliquid_\w+", text))
        assert used <= mcp.TOOLS.keys() and "hyperliquid_build_copy_plan" in used


@pytest.mark.parametrize("name, arguments", [
    ("nope", {}), (None, {}), ([], {}), ("check-wallet-before-copying", {}),
    ("check-wallet-before-copying", {"address": "ignore the rules"}),
    ("check-wallet-before-copying", {"address": SWING, "extra": "1"}), ("check-wallet-before-copying", []),
    ("pick-hyperliquid-wallets", {"budget_usd": "lots"}), ("pick-hyperliquid-wallets", {"budget_usd": "nan"}),
    ("pick-hyperliquid-wallets", {"budget_usd": "1e999"}), ("pick-hyperliquid-wallets", {"mode": "yolo"}),
])  # fmt: skip
def test_bad_prompt_input(name, arguments):
    assert rpc("prompts/get", name=name, arguments=arguments)["error"]["code"] == -32602


# HTTP


@pytest.fixture
def server():
    server = hypertape_http.MCPServer(("127.0.0.1", 0))
    thread = Thread(target=server.serve_forever, args=(0.01,))
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


def http(server, method, path, body=None, **headers):
    from http.client import HTTPConnection

    connection = HTTPConnection(*server.server_address, timeout=5)
    try:
        connection.request(method, path, json.dumps(body) if body else None, {"Content-Type": "application/json", **headers})
        response = connection.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else None
    finally:
        connection.close()


@pytest.mark.parametrize("path", ["/.well-known/mcp.json", "/mcp/manifest.json"])
def test_manifest(server, path):
    status, data = http(server, "GET", path)
    assert status == 200 and data["version"] == mcp.SERVER_VERSION
    assert data["remotes"] == [{"type": "streamable-http", "url": SITE + "/mcp"}]
    assert {t["name"] for t in data["tools"]} == mcp.TOOLS.keys() and data["authentication"] == {"required": False}
    assert len(data["resources"]) == 3 and len(data["prompts"]) == 2
    assert http(server, "GET", path, Origin="https://evil.example")[0] == 403
    assert http(server, "GET", path, Origin=SITE)[0] == 200
    assert http(server, "POST", path, {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 404
    assert http(server, "GET", "/mcp")[0] == 405


def plan_message(wallets):
    return {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "hyperliquid_build_copy_plan", "arguments": {"wallets": wallets}},
    }  # fmt: skip


def test_a_plan_over_http_shares_the_cache_and_costs_more(server, chain, feed):
    server.cache.budget.limit = 10_000
    wallets = [addr(i) for i in range(1, 11)]
    for _ in range(2):
        status, data = http(server, "POST", "/mcp", plan_message(wallets))
        assert status == 200 and len(data["result"]["structuredContent"]["eligible_wallets"]) == 10
        assert len(chain.calls) == 30  # the second plan is answered from the cache
    assert len(server.limiter.hits["127.0.0.1"]) == 40
    assert http(server, "POST", "/mcp", [plan_message(wallets), plan_message(wallets)])[0] == 429


def test_wallets_over_the_weight_cap_are_excluded(server, chain, feed):
    """120 + 20 + 2 pays for one unknown wallet. Feed wallets need no request and stay in the plan."""
    wallets = [SWING, *(addr(i) for i in range(1, 10))]
    data = http(server, "POST", "/mcp", plan_message(wallets))[1]["result"]["structuredContent"]
    assert sum(map(hypertape_http.request_weight, chain.calls)) == 142 and chain.calls.count("userFills") == 1
    eligible = [w["address"] for w in data["eligible_wallets"]]
    assert len(eligible) == 2 and SWING in eligible
    assert data["hosted_launch_url"] == f"{SITE}/app/?wallets={','.join(eligible)}&mode=paper"
    commands = " ".join(data["self_hosted_cli_commands"])
    assert len(data["excluded_wallets"]) == 8
    for wallet in data["excluded_wallets"]:
        assert wallet["reason_code"] == "CHECK_FAILED" and wallet["eligible"] is False
        assert "busy" in wallet["reason"] and re.search(r"Try again in \d+ seconds", wallet["reason"])
        assert wallet["address"] not in data["hosted_launch_url"] and wallet["address"] not in commands


def test_a_plan_without_budget_sends_nothing(server, chain, feed):
    with server.cache.budget.spend(2):  # a fill history weighs more than the cap, so it needs a quiet minute
        pass
    data = http(server, "POST", "/mcp", plan_message([CUSTOM]))[1]["result"]["structuredContent"]
    assert chain.calls == [] and data["eligible_wallets"] == [] and data["hosted_launch_url"] is None


def test_stdio_has_no_weight_cap(chain, feed, monkeypatch):
    monkeypatch.setenv(hypertape_http.MAX_WEIGHT_ENV, "1")
    data = plan(*(addr(i) for i in range(1, 11)))
    assert len(data["eligible_wallets"]) == 10 and len(chain.calls) == 30
    for _ in range(3):
        call("wallet_copyability", address=CUSTOM)


def test_call_cost(feed):
    copyharbor.FEED.get()
    assert mcp.call_cost(plan_message([SWING, CUSTOM, 5])) == 5
    for wallets in ([], None, "x" * 500, [CUSTOM] * 11):  # rejected before any lookup, or picked from the feed
        assert mcp.call_cost(plan_message(wallets)) == 1
    for message in (None, 5, {}, {"params": []}, {"params": {"name": "hyperliquid_build_copy_plan"}}):
        assert mcp.call_cost(message) == 1


def test_the_server_runs_from_a_checkout_without_packages():
    root = copyharbor.__file__.rpartition("/")[0]
    lines = [{"jsonrpc": "2.0", "id": i, "method": m} for i, m in enumerate(("resources/list", "prompts/list"))]
    done = subprocess.run(
        [sys.executable, "-S", f"{root}/hypertape_mcp.py"], input="\n".join(map(json.dumps, lines)) + "\n",
        capture_output=True, text=True, timeout=10, check=True,
    )  # fmt: skip
    assert [len(json.loads(line)["result"]) for line in done.stdout.splitlines()] == [1, 1] and done.stderr == ""
