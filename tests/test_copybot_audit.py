"""One regression test or more for every finding of the independent audit of 370ca5e.

B01 to B10 and H01 to H07 are here. B11, H08 and N01 concern the page: see test_copybot_connect.py.
"""

import itertools
import json
import logging
import os
import subprocess
import sys
from decimal import Decimal as D

import pytest

from copybot_fakes import ACCOUNT, AGENT, AGENT_KEY, LEADER, LEADER2, Bot, World
from hypertape_copy import state as state_module
from hypertape_copy.api import CRITICAL, MANAGE, ApiError, InfoClient, WeightBudget
from hypertape_copy.config import ConfigError, load_config
from hypertape_copy.constants import BUILDER_ADDRESS
from hypertape_copy.engine import Halted, flatten
from hypertape_copy.journal import SETTLE_MS
from hypertape_copy.keys import KeyRefused, SignerHistory, read_private
from hypertape_copy.risk import RiskRejected
from hypertape_copy.state import State, kill_file
from hypertape_copy.ws import LeaderStream

DAY = 86_400_000


@pytest.fixture
def world():
    return World()


@pytest.fixture
def live(world, tmp_path):
    return Bot(world, tmp_path, live=True)


def open_btc(bot, size="0.16"):
    bot.tick()
    bot.world.set(LEADER, "BTC", size)
    bot.tick()


# B01: the order of leaders must not matter


@pytest.mark.parametrize("sizes", [("2", "-2"), ("0.16", "-0.16"), ("2", "-0.5"), ("0.5", "-2")])
def test_b01_leader_order_does_not_change_the_target(tmp_path, sizes):
    targets = []
    for i, leaders in enumerate(itertools.permutations((LEADER, LEADER2))):
        world, folder = World(), tmp_path / str(i)
        folder.mkdir()
        bot = Bot(world, folder, live=True, leaders=leaders)
        bot.tick()
        for leader, size in zip((LEADER, LEADER2), sizes, strict=True):
            world.set(leader, "BTC", size)
        bot.tick(5)
        targets.append((bot.state.target("BTC"), bot.owned()))
        assert world.positions[ACCOUNT].get("BTC", 0) == bot.owned()
    assert targets[0] == targets[1]
    if D(sizes[0]) == -D(sizes[1]):
        assert targets[0] == (0, 0)
    else:
        assert targets[0][1] * (D(sizes[0]) + D(sizes[1])) > 0


@pytest.mark.parametrize("closing, sign", [(LEADER, -1), (LEADER2, 1)])
def test_b01_removing_one_hedge_leaves_the_other(world, tmp_path, closing, sign):
    bot = Bot(world, tmp_path, live=True, leaders=(LEADER, LEADER2))
    bot.tick()
    world.set(LEADER, "BTC", "0.16")
    world.set(LEADER2, "BTC", "-0.16")
    bot.tick(30)  # hedged for longer than entry_ttl_s
    assert bot.owned() == 0 and not world.order_actions()
    world.set(closing, "BTC", 0)
    bot.tick()
    assert bot.owned() == sign * D("0.0008")


def test_b01_the_cap_applies_once_and_exits_stay_proportional(world, tmp_path):
    bot = Bot(world, tmp_path, live=True)
    open_btc(bot, "2")
    bot.tick(4)
    full = bot.state.target("BTC")
    assert full == D(270) / 50000
    world.set(LEADER, "BTC", 1)
    bot.tick()
    assert bot.state.target("BTC") == full / 2


# B02: a lost reply must never become a second order


def test_b02_filled_order_with_a_lost_reply_is_never_repeated(live, world):
    """The audit's case: the status is unknown and the account snapshot is from before the fill."""
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    world.on_post = lambda body: (
        setattr(world, "frozen_account", world.info_clearinghouseState(ACCOUNT, {})) if "action" in body else None
    )
    world.fail, world.hide_fills = "after", True
    world.broken.add("orderStatus")
    live.tick()
    world.broken.clear()
    world.fail = world.on_post = None
    orders, world.orders = world.orders, {}  # every lookup answers unknownOid
    assert live.state.pending()["BTC"].expected is None
    live.restart()
    live.tick(4, seconds=13)  # past the expiry and the grace time, twice, with a snapshot 52 seconds old
    assert len(world.order_actions()) == 1 and "BTC" in live.state.pending()
    world.frozen_account = None  # the account now shows the position, but the fills are still missing
    live.tick(3)
    assert len(world.order_actions()) == 1 and "BTC" in live.state.pending()
    world.hide_fills, world.orders = False, orders
    live.tick(3)
    assert live.owned() == world.positions[ACCOUNT]["BTC"] == D("0.0016")
    assert len(world.order_actions()) == 1


def test_b02_giving_up_needs_two_agreeing_checks_after_the_expiry(live, world):
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    world.fail = "before"
    live.tick()
    live.tick(seconds=26)
    assert "BTC" in live.state.pending()
    live.tick(seconds=4)
    assert "BTC" in live.state.pending()  # too close to the first check
    world.fail = None
    live.tick(seconds=4)
    assert live.owned() == D("0.0016") == world.positions[ACCOUNT]["BTC"]


@pytest.mark.parametrize(
    "field, value", [("coin", "ETH"), ("side", "A"), ("origSz", "0.01"), ("timestamp", 1), ("cloid", "0x" + "1" * 32)]
)
def test_b02_a_contradicting_order_status_halts_and_books_nothing(live, world, field, value):
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    world.fail = "before"
    live.tick()
    intent = live.state.pending()["BTC"]
    order = {
        "coin": "BTC", "side": "B", "origSz": "0.0016", "sz": "0", "timestamp": world.now, "cloid": intent.cloid,
    }  # fmt: skip
    world.orders[intent.cloid] = {"order": {**order, field: value}, "status": "filled"}
    live.tick(4)
    assert live.state.halt_reason() == "contradiction" and live.owned() == 0
    assert "BTC" in live.state.pending() and len(world.order_actions()) == 1


def test_b02_an_oversized_fill_is_never_booked(live, world):
    live.tick()
    world.step(1)
    intent = live.state.create_intent("BTC", True, D("0.001"), D(50000), False, 15_000)
    world.add_fill("BTC", D("0.01"), D(50000), D(0), intent.cloid, 1)
    world.put(ACCOUNT, "BTC", "0.01")
    live.tick(3)
    assert live.owned() == 0 and live.state.halt_reason() == "contradiction"


def test_b02_a_restored_database_cannot_repeat_an_order_id(live, world, tmp_path):
    live.tick()
    copy = State(tmp_path / "old.sqlite", "test", world.clock)
    copy.put("state_id", live.state.get("state_id"))
    args = ("BTC", True, D("0.0016"), D(50000), False, 1000)
    first = live.state.create_intent(*args)
    world.step(1)
    assert copy.create_intent(*args).cloid != first.cloid


# B03: a replacement manual position is not ours


@pytest.mark.parametrize("size", ["0.002", "0.0016"])  # the second one looks unchanged in a snapshot
@pytest.mark.parametrize("use_flatten", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_b03_a_position_reopened_by_hand_is_never_sold(live, world, size, use_flatten, restart):
    open_btc(live)
    world.set(ACCOUNT, "BTC", 0)
    world.set(ACCOUNT, "BTC", size)
    world.set(LEADER, "BTC", 0)
    if restart:
        live.restart()
    if use_flatten:
        assert flatten(live.engine) == {}
    else:
        live.tick(3)
    assert world.positions[ACCOUNT]["BTC"] == D(size)
    assert len(world.order_actions()) == 1 and live.owned() == 0


def test_b03_an_unexplained_position_is_frozen_then_halts_and_can_be_released(live, world):
    open_btc(live)
    world.put(ACCOUNT, "BTC", "0.005")  # changed without any fill in the history
    world.set(LEADER, "BTC", 0)
    live.tick()
    assert "BTC" in live.journal.frozen and len(world.order_actions()) == 1
    live.tick(SETTLE_MS // 15_000 + 1)
    assert live.state.halt_reason() == "history" and len(world.order_actions()) == 1
    live.state.release("BTC", world.mids["BTC"])
    live.state.clear_halt()
    live.tick(12)
    assert live.owned() == 0 and live.state.halt_reason() is None and not live.journal.frozen
    assert world.positions[ACCOUNT]["BTC"] == D("0.005")


def test_b03_a_gap_in_the_fill_history_is_noticed_even_if_the_size_matches(live, world):
    open_btc(live)
    world.put(ACCOUNT, "BTC", 0)  # this close is missing from the fill history
    world.set(ACCOUNT, "BTC", "0.0016")
    world.set(LEADER, "BTC", 0)
    live.tick(3)
    assert "BTC" in live.journal.frozen and len(world.order_actions()) == 1


def test_b03_manual_part_is_used_up_first(live, world):
    open_btc(live)
    world.set(ACCOUNT, "BTC", "0.0026")
    world.set(ACCOUNT, "BTC", "0.0016")
    live.tick()
    assert live.owned() == D("0.0016")
    world.set(ACCOUNT, "BTC", "0.001")
    live.tick()
    assert live.owned() == D("0.001") == live.state.target("BTC")


def test_b03_own_resting_orders_block_an_entry(live, world):
    world.open_orders = [{"coin": "BTC", "oid": 5}]
    open_btc(live)
    assert not world.order_actions() and live.state.target("BTC") == 0


# B04: leverage includes manual exposure and orders in flight


@pytest.mark.parametrize("lost", [True, False])
def test_b04_new_orders_count_on_top_of_manual_exposure(world, tmp_path, lost):
    world.equity[ACCOUNT] = D(100)
    bot = Bot(world, tmp_path, live=True, size_multiplier=D(10))
    bot.tick()
    world.set(ACCOUNT, "SOL", 4)  # $200
    world.set(LEADER, "BTC", "0.16")
    world.set(LEADER, "ETH", "4")
    if lost:
        world.fail, world.hide_fills = "after", True
    else:
        world.data_time[ACCOUNT] = world.now + 15_001  # the account clock runs 1 ms ahead
    bot.tick()
    gross = sum(abs(s) * world.mids[c] for c, s in world.positions[ACCOUNT].items())
    assert 200 < gross <= 300
    world.fail, world.hide_fills = None, False
    world.data_time.clear()
    bot.tick(5)
    assert sum(abs(s) * world.mids[c] for c, s in world.positions[ACCOUNT].items()) <= 300


def test_b04_an_actual_leverage_breach_latches_until_resume(live, world):
    open_btc(live)
    world.set(ACCOUNT, "SOL", 70)  # $3,500 by hand at $1,000 equity
    live.tick()
    assert live.state.halt_reason() == "leverage"
    world.set(ACCOUNT, "SOL", 0)
    live.restart()
    live.tick()
    assert live.state.halt_reason() == "leverage"


# B05: old, inconsistent or missing data never trades


def test_b05_an_older_leader_snapshot_is_ignored_even_after_a_restart(live, world):
    open_btc(live)
    world.set(LEADER, "BTC", 0)
    world.data_time[LEADER] = world.now - 30_000
    live.restart()
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    world.data_time.clear()
    live.tick(2)
    assert len(world.order_actions()) == 1 and live.owned() == D("0.0016")


@pytest.mark.parametrize("who", [LEADER, ACCOUNT])
def test_b05_positions_must_add_up_to_the_reported_total(live, world, who, monkeypatch):
    open_btc(live)
    real = world.info_clearinghouseState
    monkeypatch.setattr(
        world, "info_clearinghouseState",
        lambda user, body: {**real(user, body), "assetPositions": []} if user == who else real(user, body),
    )  # fmt: skip
    live.tick(3)
    assert len(world.order_actions()) == 1 and live.owned() == D("0.0016")


def test_b05_an_exit_reads_again_after_a_slow_pass_too(live, world):
    open_btc(live)
    world.set(LEADER, "BTC", 0)

    def slow(body):
        if body.get("user") == LEADER and body["type"] == "clearinghouseState" and len(world.fills) == 1:
            world.step(50)
            world.set(ACCOUNT, "BTC", 0)
            world.set(ACCOUNT, "BTC", "0.002")

    world.on_post = slow
    live.engine.recheck = True
    live.tick()
    assert len(world.order_actions()) == 1 and world.positions[ACCOUNT]["BTC"] == D("0.002")


@pytest.mark.parametrize("recheck", [False, True])
def test_b05_ownership_is_read_again_after_a_slow_pass(live, world, recheck):
    """While leaders are read for 80 seconds, a manual short appears."""
    live.tick()
    world.set(LEADER, "BTC", "0.16")

    def slow(body):
        if body.get("user") == LEADER and body["type"] == "clearinghouseState" and not world.positions[ACCOUNT]:
            world.step(80)
            world.set(ACCOUNT, "BTC", "-0.01")

    world.on_post = slow
    live.engine.recheck = recheck  # with a full read at the start of the pass, only its age gives it away
    live.tick()
    assert not world.order_actions() and world.positions[ACCOUNT]["BTC"] == D("-0.01")


def test_b05_leader_data_must_still_be_fresh_when_the_order_is_sent(world, tmp_path):
    bot = Bot(world, tmp_path, live=True, leaders=(LEADER, LEADER2))
    bot.tick()
    world.set(LEADER, "BTC", "0.16")
    world.on_post = lambda body: world.step(80) if body.get("user") == LEADER2 else None
    bot.tick()
    assert not world.order_actions()
    world.on_post = None
    bot.tick()
    assert bot.owned() == D("0.0008")


@pytest.mark.parametrize("problem", ["error", "zero", "stale"])
def test_b05_a_leader_outage_freezes_an_exit_that_is_half_done(live, world, problem):
    open_btc(live)
    world.set(LEADER, "BTC", 0)
    world.fill_ratio = D("0.5")
    live.tick()
    assert live.owned() == D("0.0008")
    if problem == "error":
        world.broken.add(LEADER)
    elif problem == "zero":
        world.equity[LEADER] = D(0)
    else:
        world.data_time[LEADER] = world.now - 120_000
    world.fill_ratio = D(1)
    live.tick(3)
    assert live.owned() == D("0.0008")
    world.broken.clear()
    world.data_time.clear()
    world.equity[LEADER] = D(100_000)
    live.tick()
    assert live.owned() == 0


# B06: the account mode is confirmed before equity scales anything


def test_b06_a_changed_leader_mode_cannot_distort_the_size(live, world):
    world.equity[LEADER] = D(1000)  # what a unified account reports as perps value
    world.spot[LEADER] = D(100_000)
    live.tick()  # caches "default"
    world.modes[LEADER] = "unifiedAccount"
    world.set(LEADER, "BTC", "0.16")
    live.tick()
    assert not world.order_actions()
    live.tick()
    assert live.owned() == D("0.0016")


def test_b06_the_own_mode_is_confirmed_too(live, world):
    live.tick()
    world.modes[ACCOUNT] = "unifiedAccount"
    world.spot[ACCOUNT] = D(100)
    world.set(LEADER, "BTC", "0.16")
    live.tick()
    assert not world.order_actions()
    live.tick(2)
    assert live.state.target("BTC") == D("0.00016")  # sized from $100, not from the $1,000 read before
    assert live.owned() == 0  # and $8 is too small to trade


@pytest.mark.parametrize("case", ["portfolio", "no-usdc", "debt"])
def test_b06_unknown_equity_holds_leaders_and_only_allows_own_exits(live, world, case, monkeypatch):
    open_btc(live)
    world.modes[LEADER] = "portfolioMargin" if case == "portfolio" else "unifiedAccount"
    world.spot[LEADER] = D(-5)
    if case == "no-usdc":
        monkeypatch.setattr(world, "info_spotClearinghouseState", lambda user, body: {"balances": []})
    live.info._modes.clear()
    world.set(LEADER, "BTC", "0.32")
    live.tick(3)
    assert len(world.order_actions()) == 1

    world.modes = {ACCOUNT: world.modes[LEADER]}
    world.spot[ACCOUNT] = D(-5)
    live.info._modes.clear()
    live.tick(2)
    assert len(world.order_actions()) == 1  # no growth without known equity
    world.set(LEADER, "BTC", 0)
    live.tick()
    assert live.owned() == 0


# B07: actual fills, fees and a real UTC boundary


def test_b07_an_external_close_is_booked_at_its_own_price_and_fee(live, world):
    live.tick()
    live.own("BTC", "0.005")
    world.put(ACCOUNT, "BTC", "0.005")
    world.step(15)
    world.add_fill("BTC", D("-0.005"), D(33000), D("0.07"), None, 77)
    world.put(ACCOUNT, "BTC", 0)
    world.set(LEADER, "ETH", 5)
    live.restart()
    live.tick(2)
    assert live.state.daily_pnl() == D("-85.07")
    assert live.state.halt_reason() == "daily_loss" and live.owned("ETH") == 0


def test_b07_live_fees_and_prices_come_from_the_fills(live, world):
    open_btc(live)
    assert live.state.totals()[1] == D("0.0016") * 50000 * D("0.00075")
    world.reject = None
    world.builder_fee = 0
    live.executor.builder_ok = False
    world.set(LEADER, "BTC", 0)
    live.tick()
    assert live.state.totals()[1] == D("0.0016") * 50000 * (D("0.00075") + D("0.00045"))


def test_b07_the_day_starts_at_the_midnight_price_after_an_offline_gap(world, tmp_path):
    bot = Bot(world, tmp_path, live=True)
    open_btc(bot, "0.398")
    bot.tick(2)
    assert bot.owned() == D("0.00398")
    world.midnight["BTC"] = D(65000)
    world.step(9 * 3600)
    bot.restart()
    bot.tick()
    assert bot.state.daily_pnl() == D("-59.70")
    assert bot.state.halt_reason() == "daily_loss"


def test_b07_fills_after_midnight_count_for_the_new_day(world, tmp_path):
    bot = Bot(world, tmp_path, live=True)
    open_btc(bot, "0.1")
    assert bot.owned() == D("0.001")
    world.midnight["BTC"] = D(60000)
    world.step(9 * 3600)
    world.mids["BTC"] = D(55000)
    world.set(ACCOUNT, "BTC", 0)  # closed at 55,000 while the bot was off
    world.step(3600)
    bot.restart()
    bot.tick()
    assert bot.state.daily_pnl() == -5 and bot.state.totals()[0] == 5


@pytest.mark.parametrize("missing", ["candleSnapshot", "userFunding"])
def test_b07_an_unknown_day_start_stops_entries_but_not_exits(live, world, missing):
    open_btc(live)
    world.step(9 * 3600)
    world.broken.add(missing)
    world.set(LEADER, "ETH", 5)
    live.tick()
    assert live.state.daily_pnl() is None and live.owned("ETH") == 0
    world.set(LEADER, "BTC", 0)
    live.tick()
    assert live.owned() == 0
    world.broken.clear()
    live.tick()
    assert live.state.daily_pnl() is not None


# B08: the kill switch


def test_b08_kill_after_the_intent_was_saved_stops_the_order(live, world, monkeypatch):
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    create = live.state.create_intent

    def create_then_kill(*args):
        intent = create(*args)
        kill_file().write_text("now")
        return intent

    monkeypatch.setattr(live.state, "create_intent", create_then_kill)
    live.tick()
    assert not world.order_actions() and not live.state.pending()


def test_b08_a_failed_cancel_is_reported_as_failure(live, world, monkeypatch):
    open_btc(live)
    stuck = {"coin": "BTC", "cloid": next(iter(world.orders))}
    world.open_orders = [stuck]
    exchange = world.exchange

    def refuse(body):
        if body["action"]["type"] == "cancelByCloid":
            return {"status": "ok", "response": {"data": {"statuses": [{"error": "no"}]}}}
        return exchange(body)

    monkeypatch.setattr(world, "exchange", refuse)
    kill_file().write_text("now")
    with pytest.raises(Halted) as error:
        live.tick()
    assert not error.value.clean and "still open" in str(error.value)
    monkeypatch.setattr(world, "exchange", exchange)
    with pytest.raises(Halted) as error:
        live.tick()
    assert error.value.clean and world.open_orders == []


def test_b08_kill_waits_for_an_unresolved_order(live, world):
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    world.fail, world.hide_fills = "after", True
    live.tick()
    kill_file().write_text("now")
    with pytest.raises(Halted) as error:
        live.tick()
    assert not error.value.clean and "BTC" in str(error.value)
    world.hide_fills = False
    with pytest.raises(Halted) as error:
        live.tick()
    assert error.value.clean and live.owned() == D("0.0016") and not live.state.pending()


@pytest.mark.parametrize("reason", ["rate", "kill", "halt"])
def test_b08_leverage_updates_pass_the_same_gate(live, world, reason):
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    if reason == "rate":
        for _ in range(8):
            live.state.count_action()
        live.tick()
    else:
        live.tick()
        order, asset = _entry(live), live.engine.assets["ETH"]
        world.sent.clear()
        kill_file().write_text("now") if reason == "kill" else live.state.halt("test", "test")
        with pytest.raises(RiskRejected, match=reason):
            live.executor.prepare_entry(order, live.engine._view, asset)
    assert world.sent == []


def _entry(bot):
    from hypertape_copy.risk import Order

    return Order("ETH", True, D("0.02"), bot.world.mids["ETH"], False)


# B09: the disclosed fee and the exact flag


@pytest.mark.parametrize(
    "line", ["builder_fee_tenths_bp = 0", "builder_fee_tenths_bp = 31", f'builder_address = "{LEADER}"']
)
def test_b09_only_the_disclosed_builder_and_fee_are_accepted(tmp_path, line):
    path = tmp_path / "c.toml"
    path.write_text(line)
    with pytest.raises(ConfigError, match="disclosed"):
        load_config(path)
    path.write_text(f'builder_address = "{BUILDER_ADDRESS.lower()}"\nbuilder_fee_tenths_bp = 30')
    assert load_config(path).builder_fee_tenths_bp == 30


@pytest.mark.parametrize("args", [["run", "--l"], ["run", "--liv"], ["flatten", "--conf"], ["init", "--rotate"]])
def test_b09_abbreviated_flags_are_refused(args):
    from hypertape_copy import cli

    with pytest.raises(SystemExit) as error:
        cli.parser().parse_args(args)
    assert error.value.code == 2


def test_b09_new_exposure_is_never_sent_without_the_approved_fee(live, world):
    live.tick()
    live.executor.builder_ok = False
    intent = live.state.create_intent("BTC", True, D("0.001"), D(50000), False, 1000)
    outcome = live.executor._send(intent, live.engine.assets["BTC"], live.engine._view, False)
    assert outcome.status == "rejected" and world.sent == []


# B10: key files


def test_b10_a_key_file_is_checked_before_it_is_read(tmp_path, monkeypatch):
    path = tmp_path / "agent.key"
    path.write_text(AGENT_KEY)
    for mode in (0o644, 0o640, 0o604, 0o660):
        path.chmod(mode)
        with monkeypatch.context() as patch, pytest.raises(KeyRefused, match="was not read") as error:
            patch.setattr("hypertape_copy.keys.Secret", lambda text: pytest.fail("the key was read"))
            read_private(path)
        assert "11" * 32 not in str(error.value)
    path.chmod(0o600)
    assert read_private(path).reveal() == AGENT_KEY
    link = tmp_path / "link.key"
    link.symlink_to(path)
    with pytest.raises(KeyRefused, match="Cannot open"):
        read_private(link)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    (shared / "agent.key").write_text(AGENT_KEY)
    (shared / "agent.key").chmod(0o600)
    with pytest.raises(KeyRefused, match="replace files"):
        read_private(shared / "agent.key")


@pytest.mark.parametrize(
    "args",
    [
        ["run", "--private-key", AGENT_KEY],
        ["run", f"--private-key={AGENT_KEY}"],
        ["run", f"--live={AGENT_KEY}"],
        [AGENT_KEY],
        ["run", "abandon ability able about above absent"],
        ["kill", "--wait", AGENT_KEY],
        ["init", "--account", AGENT_KEY],
    ],
)
def test_b10_a_pasted_key_is_never_echoed(args, tmp_path):
    env = {**os.environ, "PYTHONPATH": "src", "HOME": str(tmp_path), "HYPERTAPE_COPY_HOME": str(tmp_path)}
    command = [sys.executable, "-m", "hypertape_copy", *args]
    result = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    text = result.stdout + result.stderr
    assert result.returncode != 0 and "Error" in text
    assert "1111" not in text and "abandon" not in text


# H01: funding


def test_h01_funding_counts_toward_the_daily_loss_by_the_bots_share(live, world):
    open_btc(live)
    world.set(ACCOUNT, "BTC", "0.0032")  # half of it is manual
    live.tick()
    world.step(60)
    world.pay_funding("BTC", "-110", "0.0032")
    world.pay_funding("ETH", "-999", "1")  # not ours
    world.step(600)
    live.tick(2)
    assert live.state.totals()[2] == -55
    assert live.state.halt_reason() == "daily_loss"


def test_h01_dry_run_estimates_funding(world, tmp_path):
    bot = Bot(world, tmp_path)
    open_btc(bot)
    world.step(600)
    world.funding_rates["BTC"] = [{"coin": "BTC", "time": world.now, "fundingRate": "0.01"}]
    bot.tick(2)
    assert bot.state.totals()[2] == -D("0.0016") * D(50000) * D("1.0005") * D("0.01")


# H03: one coin without a market


@pytest.mark.parametrize("gone", ["price", "asset", "delisted"])
@pytest.mark.parametrize("is_live", [True, False])
def test_h03_a_coin_without_market_data_does_not_stop_the_others(world, tmp_path, gone, is_live, caplog):
    bot = Bot(world, tmp_path, live=is_live)
    world.fill_ratio = D("0.5")
    open_btc(bot)
    world.set(LEADER, "ETH", 5)
    bot.tick()
    world.fill_ratio = D(1)
    held = bot.owned()
    price = world.mids["BTC"]
    if gone == "price":
        real = bot.info.mids
        bot.info.mids = lambda: {c: p for c, p in real().items() if c != "BTC"}
    elif gone == "asset":
        bot.engine.assets.pop("BTC")
    else:
        from dataclasses import replace

        bot.engine.assets["BTC"] = replace(bot.engine.assets["BTC"], delisted=True)
    world.set(LEADER, "BTC", 0)
    world.set(LEADER, "ETH", 0)
    bot.tick(12)
    assert bot.owned() == held and bot.owned("ETH") == 0
    assert "BTC has no price or was delisted" in caplog.text and price


# H04: one minimum rule, and separate cooldowns


def test_h04_a_rest_at_exactly_the_minimum_is_not_bought_back(live, world):
    open_btc(live)
    world.set(LEADER, "BTC", "0.02")  # exactly $10 for us
    live.tick(4)
    assert live.owned() == 0
    assert [o["b"] for o in world.order_actions()] == [True, False]


def test_h04_a_refused_add_does_not_delay_an_exit(live, world):
    open_btc(live)
    world.set(LEADER, "BTC", "0.32")
    world.reject = "Order could not immediately match against any resting orders."
    live.tick()
    world.reject = None
    world.set(LEADER, "BTC", 0)
    live.tick(seconds=15)
    assert live.owned() == 0


# H06: one durable history per account and agent


def test_h06_a_retired_agent_stays_retired():
    history = SignerHistory("mainnet")
    history.accept(AGENT, 100 * DAY, 0)
    history.accept(AGENT, 100 * DAY, DAY)
    with pytest.raises(KeyRefused, match="second time"):
        history.accept(AGENT, 200 * DAY, 2 * DAY)
    with pytest.raises(KeyRefused, match="retired"):
        SignerHistory("mainnet").accept(AGENT, 100 * DAY, 2 * DAY)
    SignerHistory("testnet").accept(AGENT, 100 * DAY, 0)
    other = "0x" + "77" * 20
    history.accept(other, DAY, 0)
    with pytest.raises(KeyRefused, match="expired"):
        history.accept(other, 50 * DAY, 2 * DAY)


@pytest.mark.parametrize("how", ["new", "old-copy"])
def test_h06_a_reset_or_restored_history_is_detected_until_the_next_day(live, world, tmp_path, how):
    live.tick()
    old = tmp_path / "copy.sqlite"
    if how == "old-copy":
        live.state.db.execute(f"VACUUM INTO '{old}'")
    world.set(LEADER, "BTC", "0.16")
    live.tick()
    live.state.close()
    path = tmp_path / "bot.sqlite"
    path.rename(tmp_path / "moved.sqlite")
    if how == "old-copy":
        old.rename(path)
    live.start()
    live.tick()
    assert live.state.halt_reason() == "lost_history" and live.state.daily_pnl() is None
    live.state.put("lost_open", "")
    live.state.clear_halt()  # what resume --accept-lost-history does
    world.set(LEADER, "ETH", "4")
    live.tick()
    assert len(world.order_actions()) == 1 and not live.journal.complete  # today stays unknown
    world.step(DAY)
    live.restart()
    live.tick(2)
    assert live.journal.complete and live.state.halt_reason() is None
    assert live.owned() == 0 and world.positions[ACCOUNT]["BTC"] == D("0.0016")  # left alone as manual


# H07: reconnects and the request budget


def test_h07_a_reconnect_checks_open_orders_and_fills_again(live, world):
    open_btc(live)
    kinds = []
    world.on_post = lambda body: kinds.append(body.get("type"))
    live.tick()
    assert "frontendOpenOrders" not in kinds and "userFillsByTime" not in kinds
    world.open_orders = [{"coin": "BTC", "cloid": next(iter(world.orders))}]
    live.engine.recheck = True  # what the stream's connected callback asks for
    live.tick()
    assert "frontendOpenOrders" in kinds and "userFillsByTime" in kinds and world.open_orders == []


def test_h07_the_stream_reports_every_connection():
    calls = []

    class Socket:
        def send(self, text):
            json.loads(text)

        def recv(self):
            return ""

        def close(self):
            pass

    stream = LeaderStream(
        "wss://x", (LEADER,), lambda: calls.append("wake"), lambda: calls.append("connected"),
        connect=lambda *a, **k: Socket(),
    )  # fmt: skip
    for _ in range(2):
        with pytest.raises(ConnectionError):
            stream._session()
    assert calls == ["connected", "wake"] * 2


def test_h07_ten_unified_leaders_fit_the_budget(world, tmp_path, caplog):
    leaders = tuple("0x" + f"{i:02x}" * 20 for i in range(1, 11))
    for user in (*leaders, ACCOUNT):
        world.positions.setdefault(user, {})
        world.equity.setdefault(user, D(0))
        world.modes[user], world.spot[user] = "unifiedAccount", D(100_000)
    bot = Bot(world, tmp_path, live=True, leaders=leaders)
    bot.info.budget = WeightBudget(clock=lambda: world.now / 1000)
    with caplog.at_level(logging.WARNING):
        bot.tick(6, seconds=10)
    assert "HOLD" not in caplog.text and bot.info.budget.used() <= 750
    assert not bot.engine._held


def test_h07_routine_reads_leave_room_for_exits_and_everything_is_counted(world):
    now = [0.0]
    budget = WeightBudget(120, 60, lambda: now[0], critical=20)
    info = InfoClient("mainnet", world.post, budget)
    for _ in range(3):
        info.query("meta")
    with pytest.raises(ApiError, match="budget"):
        info.query("meta")
    for level in (MANAGE, CRITICAL):
        with info.priority(level):
            while budget.used() < budget.limits[level]:
                info.query("meta")
            with pytest.raises(ApiError, match="budget"):
                info.query("meta")
    assert budget.used() == 120
    now[0] = 61
    world.fills = [{"tid": i, "oid": 1, "time": world.now} for i in range(100)]
    info.fills_since(ACCOUNT, 0)
    assert budget.used() == 20 + 100 // 20


def test_h07_exchange_actions_are_counted(live, world):
    open_btc(live)
    before = live.info.budget.used()
    live.executor._exchange({"type": "cancelByCloid", "cancels": []})
    assert live.info.budget.used() == before + 1


def test_data_folder_does_not_follow_the_environment():
    code = "from hypertape_copy import state; print(state.DATA_DIR)"
    env = {**os.environ, "PYTHONPATH": "src", "HOME": "/nowhere", "XDG_STATE_HOME": "/x", "HYPERTAPE_COPY_HOME": "/y"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True).stdout
    assert out.strip().endswith("/.local/state/hypertape-copy") and not out.startswith(("/nowhere", "/x", "/y"))
    assert state_module.DATA_DIR  # patched for tests in conftest.py
