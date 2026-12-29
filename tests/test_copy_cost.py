"""CopyHarbor v2.6 feed fields in the MCP tools: copy cost, track record and wallets without capital. No network."""

import json

import pytest

import copyharbor
import hypertape_http
import hypertape_mcp as mcp
from hypertape_copy import constants
from test_agent_mcp import (  # noqa: F401 - the fixtures are used by name
    CUSTOM,
    FOURTH,
    INTRADAY,
    SCALP,
    SITE,
    SWING,
    THIRD,
    call,
    chain,
    error,
    feed,
    plan,
)

FIELDS = ("copy_cost_bps_day", "copy_cost_tier", "days_in_list", "streak_days", "first_seen_date", "filter_code")
COSTS = {SWING: (23.3, "high"), INTRADAY: (0.3, "low"), THIRD: (5.0, "low"), FOURTH: (5.1, "moderate")}


@pytest.fixture
def v26(feed):  # noqa: F811
    feed["universe_history_days"] = 61
    for item in feed["wallets"] + feed["filtered_wallets"]:
        cost, tier = COSTS.get(item["addr"], (74.1, "high"))
        item |= {
            "copy_cost_bps_day": cost, "copy_cost_tier": tier, "days_in_list": 39, "streak_days": 7,
            "first_seen_date": "2026-10-30", "turnover_30d": 1.0,
        }  # fmt: skip
    return feed


@pytest.fixture
def remote():
    """Handle calls the way the HTTP server does."""
    token = mcp.INFO_CACHE.set(hypertape_http.InfoCache(hypertape_http.WeightBudget(10_000)))
    yield
    mcp.INFO_CACHE.reset(token)


def fields(item):
    return tuple(item[name] for name in FIELDS)


def top(**arguments):
    data = call("top_wallets", **arguments)
    return [w["address"] for w in data["wallets"]], data


# Fields


def test_all_wallet_tools_show_the_feed_fields(chain, v26, remote):  # noqa: F811
    expected = (23.3, "high", 39, 7, "2026-10-30", None)
    _, data = top()
    planned, score = plan(SWING, SCALP), call("wallet_copyability", address=SWING.upper().replace("X", "x"))
    assert fields(data["wallets"][0]) == fields(planned["eligible_wallets"][0]) == fields(score) == expected
    assert fields(planned["excluded_wallets"][0]) == (74.1, *expected[1:])
    assert [d["universe_history_days"] for d in (data, planned, score)] == [61, 61, 61]
    assert not {*FIELDS, "universe_history_days"} & call("wallet_copyability", address=CUSTOM).keys()
    assert "copy_cost_bps_day" not in call("wallet_positions", address=SWING)


def test_stdio_copyability_only_uses_a_feed_it_already_has(chain, v26, monkeypatch):  # noqa: F811
    assert "copy_cost_bps_day" not in call("wallet_copyability", address=SWING)
    assert copyharbor.FEED.data is None
    top()
    assert call("wallet_copyability", address=SWING)["copy_cost_bps_day"] == 23.3
    monkeypatch.setattr(copyharbor, "MAX_AGE_S", 1)  # the copy in memory is a minute old
    assert "copy_cost_bps_day" not in call("wallet_copyability", address=SWING)


def test_a_legacy_feed_still_works(chain, feed, remote):  # noqa: F811
    feed["wallets"][0]["turnover_30d"] = 93.24896486988006
    addresses, data = top()
    assert addresses == [SWING, INTRADAY, THIRD, FOURTH] and data["universe_history_days"] is None
    assert fields(data["wallets"][0]) == (23.3, "high", None, None, None, None)  # derived like the feed does
    assert fields(data["wallets"][1]) == (None,) * 6
    assert fields(call("wallet_copyability", address=INTRADAY)) == (None,) * 6
    planned = plan(INTRADAY)
    assert planned["avg_copy_cost_bps_day"] is None and planned["warnings"] == []
    assert planned["eligible_wallets"][0]["warnings"] == [] and planned["universe_history_days"] is None


@pytest.mark.parametrize("turnover, cost, tier", [
    (0, 0.0, "low"), (1.1021018614012867, 0.3, "low"), (20.1, 5.0, "low"), (20.7, 5.2, "moderate"),
    (60, 15.0, "moderate"), (60.5, 15.1, "high"), (-1, None, None), (None, None, None), ("9", None, None),
    (True, None, None), (float("nan"), None, None), (1.7e308, None, None), (10**400, None, None),
])  # fmt: skip
def test_the_cost_is_derived_from_turnover(turnover, cost, tier):
    assert copyharbor.copy_cost({"turnover_30d": turnover}) == (cost, tier)
    assert copyharbor.copy_cost({"turnover_30d": turnover, "copy_cost_bps_day": 9.9}) == (9.9, "moderate")


def test_the_formula_uses_the_real_builder_fee():
    assert copyharbor.FEE_PCT * 100 == constants.BUILDER_FEE_TENTHS_BP / 10 == 3
    assert copyharbor.TAKER_FEE_BPS + copyharbor.FEE_PCT * 100 == 7.5


@pytest.mark.parametrize("bad", ["5", True, -1, float("inf"), 10**400, [], {}])
def test_bad_field_values_become_null(chain, v26, bad):  # noqa: F811
    v26["universe_history_days"] = bad
    v26["wallets"][0] |= dict.fromkeys(FIELDS, bad) | {"turnover_30d": bad}
    _, data = top()
    assert fields(data["wallets"][0]) == (None,) * 6 and data["universe_history_days"] is None
    assert fields(data["wallets"][1])[0] == 0.3  # one bad row does not affect the others


@pytest.mark.parametrize("bad", ["2026-02-30", "20261030", "2026-10-30\n", "2026-W01-1", "<script>", 20261030, None])
def test_only_a_real_iso_date_is_shown(bad):
    assert copyharbor.date_or_none(bad) is None


# Wallets without capital


@pytest.mark.parametrize("change", [{"filter_code": "no_capital", "av": None}, {"av": 0}, {"av": -5.5}])
@pytest.mark.parametrize("reason", [None, "No capital: account value is zero, negative or unknown"])
@pytest.mark.parametrize("address", [SCALP, SWING])  # also when the feed lists it as copyable by mistake
def test_no_capital(chain, v26, remote, change, reason, address):  # noqa: F811
    for item in v26["wallets"] + v26["filtered_wallets"]:
        if item["addr"] == address:
            item |= change | {"filter_reason": reason}
    data = plan(address)
    (wallet,) = data["excluded_wallets"]
    assert wallet["reason_code"] == "NO_CAPITAL" and wallet["reason"].startswith("No capital")
    assert wallet["filter_code"] == change.get("filter_code") and data["hosted_launch_url"] is None
    assert address not in top()[0]
    score = call("wallet_copyability", address=address)
    assert score["classification"] == "COPYABLE_POSITION"  # its pace alone looks fine
    assert "No capital" in score["copyharbor_actions"]["warning"]


@pytest.mark.parametrize("av", [None, "0", True, 0.01, 50_000])
def test_a_fast_wallet_is_not_called_empty(chain, v26, av):  # noqa: F811
    v26["filtered_wallets"][0]["av"] = av
    assert plan(SCALP)["excluded_wallets"][0]["reason_code"] == "HFT_OR_SCALP"


# Filters


@pytest.mark.parametrize("arguments, expected", [
    ({}, [SWING, INTRADAY, THIRD, FOURTH]),
    ({"low_cost_only": False, "max_copy_cost_bps_day": None}, [SWING, INTRADAY, THIRD, FOURTH]),
    ({"low_cost_only": True}, [INTRADAY, THIRD]),
    ({"max_copy_cost_bps_day": 5.1}, [INTRADAY, THIRD, FOURTH]),
    ({"max_copy_cost_bps_day": 0}, []),
    ({"low_cost_only": True, "max_copy_cost_bps_day": 100}, [INTRADAY, THIRD]),
    ({"low_cost_only": True, "max_copy_cost_bps_day": 1}, [INTRADAY]),
    ({"low_cost_only": True, "style": "swing"}, [THIRD]),
    ({"low_cost_only": True, "limit": 1}, [INTRADAY]),
])  # fmt: skip
def test_cost_filters(chain, v26, arguments, expected):  # noqa: F811
    addresses, data = top(**arguments)
    assert addresses == expected
    if "limit" not in arguments:  # the launch link never holds a wallet that the filter removed
        links = data["copyharbor_actions"]
        assert links["top3_wallets"] == expected[:3]
        url = f"{SITE}/app/?wallets={','.join(expected[:3])}" if expected else None
        assert links["copy_top3_launch_url"] == url


def test_an_unknown_cost_does_not_pass_a_filter(chain, feed):  # noqa: F811
    feed["wallets"][1]["turnover_30d"] = 8
    feed["wallets"][2]["copy_cost_tier"] = "low"  # a tier without a number is enough for low_cost_only
    assert top(low_cost_only=True)[0] == [INTRADAY, THIRD]
    assert top(max_copy_cost_bps_day=1000)[0] == [INTRADAY]


@pytest.mark.parametrize("name, value", [
    *(("low_cost_only", v) for v in (1, 0, "true", None, [])),
    *(("max_copy_cost_bps_day", v) for v in (-0.1, "5", True, float("nan"), float("inf"), 10**400, [])),
])  # fmt: skip
def test_bad_filters_are_rejected(chain, v26, name, value):  # noqa: F811
    assert name in error("top_wallets", **{name: value})
    assert copyharbor.FEED.data is None and chain.calls == []


def test_the_filters_are_advertised():
    properties = mcp.TOOLS["hyperliquid_top_wallets"][0]["inputSchema"]["properties"]
    assert (properties["low_cost_only"]["type"], properties["low_cost_only"]["default"]) == ("boolean", False)
    assert properties["max_copy_cost_bps_day"]["minimum"] == 0
    json.dumps(properties, allow_nan=False)


# Plans


def test_plan_average_and_warning(chain, v26):  # noqa: F811
    data = plan(SWING, INTRADAY, CUSTOM, SCALP)  # the custom wallet has no known cost, the scalper is excluded
    assert len(data["eligible_wallets"]) == 3 and data["avg_copy_cost_bps_day"] == 11.8
    (warning,) = data["warnings"]
    assert f"{SWING} (about 23.3)" in warning and INTRADAY not in warning and SCALP not in warning
    high, low, custom = data["eligible_wallets"]
    assert "23.3 bps" in high["warnings"][0] and low["warnings"] == custom["warnings"] == []
    assert "copy_cost_bps_day" not in custom


@pytest.mark.parametrize("cost, warned", [(15, False), (15.1, True)])
def test_the_warning_starts_above_15(chain, v26, cost, warned):  # noqa: F811
    v26["wallets"][0]["copy_cost_bps_day"] = cost
    assert bool(plan(SWING)["warnings"]) == warned


def test_an_automatic_plan_has_the_average_too(chain, v26):  # noqa: F811
    data = call("build_copy_plan")
    assert data["avg_copy_cost_bps_day"] == 9.53 and len(data["warnings"]) == 1


def test_without_an_eligible_wallet_there_is_no_average(chain, v26):  # noqa: F811
    data = plan(SCALP)
    assert data["avg_copy_cost_bps_day"] is None and data["warnings"] == []
    assert data["excluded_wallets"][0]["copy_cost_bps_day"] == 74.1


def test_the_release_is_1_4_2():
    """test_release.py compares every other file with this version."""
    assert mcp.SERVER_VERSION == mcp.manifest()["version"] == "1.4.2"
