"""Hard caps, the daily-loss latch, order rate and the kill switch at the choke point."""

from decimal import Decimal as D

import pytest

from copybot_fakes import ACCOUNT, LEADER, Bot, World
from hypertape_copy.api import Asset
from hypertape_copy.config import Limits
from hypertape_copy.execution import DryRunExecutor, Executor, LiveExecutor
from hypertape_copy.risk import Order, RiskRejected, View

BTC = Asset(0, "BTC", 5, 40)


@pytest.fixture
def world():
    return World()


@pytest.fixture
def bot(world, tmp_path):
    return Bot(world, tmp_path)


def view(bot, equity=1000, sizes=None):
    owned = {coin: item.szi for coin, item in bot.state.owned().items()}
    notional = sum((abs(s) * bot.world.mids[c] for c, s in (sizes or owned).items()), D(0))
    return View(D(equity), notional, dict(bot.world.mids), sizes or owned)


def buy(size, price=50000, coin="BTC"):
    return Order(coin, True, D(size), D(price), False)


def own(bot, coin, size, price=None):
    bot.state.apply_fill(coin, D(size), D(price or bot.world.mids[coin]), D(0))


def refused(bot, order, text, **kwargs):
    with pytest.raises(RiskRejected, match=text):
        bot.gate.check(order, view(bot, **kwargs))


def test_defaults_are_on():
    assert Limits() == Limits(D(100), D(300), D(500), D(3), D(50), 10, D(50))


def test_order_cap(bot):
    bot.gate.check(buy("0.002"), view(bot))
    refused(bot, buy("0.00201"), "max_order_usd")


def test_coin_and_total_caps(bot):
    own(bot, "BTC", "0.0045")  # $225
    refused(bot, buy("0.0016"), "max_coin_usd")
    own(bot, "ETH", "0.1")  # $425 in total
    refused(bot, Order("SOL", True, D("1.6"), D(50), False), "max_total_usd")
    bot.gate.check(Order("SOL", True, D("1.5"), D(50), False), view(bot))


def test_unresolved_entries_count_as_exposure(bot):
    bot.state.create_intent("ETH", True, D("0.14"), D(2000), False, 1000)  # $280 in flight
    own(bot, "SOL", "3.8")  # $190
    refused(bot, buy("0.001"), "max_total_usd")


def test_leverage_cap_includes_manual_positions(bot):
    refused(bot, buy("0.002"), "max_leverage", equity=30)
    refused(bot, buy("0.002"), "max_leverage", equity=1000, sizes={"ETH": D("1.46")})
    refused(bot, buy("0.002"), "equity is not positive", equity=0)


def test_slippage_cap_applies_to_exits_too(bot):
    bot.gate.check(buy("0.0019", 50250), view(bot))
    refused(bot, buy("0.0019", 50251), "slippage")
    own(bot, "BTC", "0.001")
    refused(bot, Order("BTC", False, D("0.001"), D(49749), True), "slippage")


def test_order_rate_reserves_room_for_exits(bot, world):
    own(bot, "ETH", "0.02")
    for _ in range(8):
        intent = bot.state.create_intent("SOL", True, D(1), D(50), False, 1000)
        bot.state.settle(intent, D(0), D(0), D(0))
    refused(bot, buy("0.001"), "reserved for exits")
    leave = Order("ETH", False, D("0.02"), D(2000), True)
    bot.gate.check(leave, view(bot))
    for _ in range(2):
        intent = bot.state.create_intent("SOL", True, D(1), D(50), False, 1000)
        bot.state.settle(intent, D(0), D(0), D(0))
    refused(bot, leave, "rate limit")
    world.step(61)
    bot.gate.check(buy("0.001"), view(bot))


def test_minimum_notional(bot):
    refused(bot, buy("0.00019"), r"\$10 minimum")
    own(bot, "BTC", "0.0003")
    refused(bot, Order("BTC", False, D("0.0001"), D(50000), True), r"\$10 minimum")
    own(bot, "BTC", "-0.0002")
    bot.gate.check(Order("BTC", False, D("0.0001"), D(50000), True), view(bot))  # all of it


def test_reduce_only_is_bounded_by_ownership(bot):
    sell = Order("BTC", False, D("0.002"), D(50000), True)
    refused(bot, sell, "bot-owned")
    own(bot, "BTC", "0.001")
    refused(bot, sell, "larger than the bot-owned")
    refused(bot, Order("BTC", True, D("0.001"), D(50000), True), "must shrink")
    refused(bot, Order("BTC", False, D("0.001"), D(50000), True), "no longer holds", sizes={"BTC": D(-1)})
    refused(bot, Order("BTC", False, D("0.0005"), D(50000), False), "opposite position")


def test_missing_price_blocks(bot, world):
    own(bot, "ETH", "0.01")
    del world.mids["ETH"]
    with pytest.raises(RiskRejected, match="price is missing"):
        bot.gate.check(buy("0.001"), View(D(1000), D(0), world.mids, {}))


def test_daily_loss_latches_survives_restart_and_allows_exits(bot, world, caplog):
    own(bot, "BTC", "0.005")
    world.mids["BTC"] = D(40000)  # unrealized -$50
    refused(bot, buy("0.001", 40000), "halted")
    assert "ALERT" in caplog.text and "resume" in caplog.text
    bot.restart()
    assert bot.state.halt_reason() == "daily_loss" and bot.state.daily_pnl() == -50
    refused(bot, buy("0.001", 40000), "halted")
    bot.gate.check(Order("BTC", False, D("0.005"), D(40000), True), view(bot))
    world.mids["BTC"] = D(60000)
    world.step(86_400)
    refused(bot, buy("0.001", 60000), "halted")  # neither recovery nor a new day clears it


def test_fees_alone_count_toward_the_daily_loss(bot):
    bot.state.apply_fill("BTC", D("0.001"), D(50000), D(30))
    bot.state.apply_fill("BTC", D("-0.001"), D(50000), D(20))
    refused(bot, buy("0.001"), "daily_loss")


def test_new_utc_day_starts_from_the_last_saved_value(bot, world):
    own(bot, "BTC", "0.001")
    world.mids["BTC"] = D(30000)
    assert bot.state.mark(world.mids) == -20
    world.step(9 * 3600)  # 01:00 UTC on the next day, with a further loss while offline
    world.mids["BTC"] = D(20000)
    bot.restart()
    assert bot.state.daily_pnl() == 0
    assert bot.state.mark(world.mids) == -10


def test_exposure_breach_latches(bot, world):
    own(bot, "BTC", "0.006")
    world.mids["BTC"] = D(50001)
    bot.gate.update_breaches(world.mids)
    assert bot.state.halt_reason() == "exposure"


def test_kill_file_blocks_everything_except_explicit_flatten(bot):
    own(bot, "BTC", "0.001")
    leave = Order("BTC", False, D("0.001"), D(50000), True)
    bot.config.kill_file.write_text("")
    refused(bot, buy("0.001"), "kill switch")
    refused(bot, leave, "kill switch")
    bot.gate.check(leave, view(bot), allow_killed=True)
    with pytest.raises(RiskRejected, match="kill switch"):
        bot.gate.check(buy("0.001"), view(bot), allow_killed=True)


def test_executors_cannot_skip_the_gate(world, tmp_path):
    assert DryRunExecutor.place is Executor.place and LiveExecutor.place is Executor.place
    bot = Bot(world, tmp_path, live=True)
    with pytest.raises(RiskRejected):
        bot.executor.place(buy("1"), view(bot), BTC)
    assert world.sent == [] and not bot.state.pending()


def test_engine_stays_inside_the_caps_for_an_oversized_leader(world, tmp_path):
    bot = Bot(world, tmp_path, live=True)
    bot.tick()
    for coin, size in (("BTC", 20), ("ETH", 500), ("SOL", 20_000)):  # 10x equity in each
        world.set(LEADER, coin, size)
    bot.tick(30)
    values = {c: abs(s) * world.mids[c] for c, s in world.positions[ACCOUNT].items()}
    assert max(values.values()) <= 300 and 400 < sum(values.values()) <= 500
    assert all(D(o["s"]) * D(o["p"]) <= 100 for o in world.order_actions())
    assert bot.state.halt_reason() is None
    world.set(LEADER, "BTC", 10)
    before = values["BTC"]
    bot.tick()
    assert abs(world.positions[ACCOUNT]["BTC"] * world.mids["BTC"] - before / 2) < 2


def test_engine_exits_after_a_daily_loss_halt_and_does_not_chase_on_resume(world, tmp_path):
    bot = Bot(world, tmp_path, live=True, limits={"max_daily_loss_usd": D(5)})
    bot.tick()
    world.set(LEADER, "BTC", "0.16")
    bot.tick()
    world.mids["BTC"] = D(46000)
    world.set(LEADER, "ETH", 5)
    bot.tick(2)
    assert bot.state.halt_reason() == "daily_loss" and bot.owned("ETH") == 0
    world.set(LEADER, "BTC", 0)
    bot.tick()
    assert bot.owned() == 0
    bot.state.clear_halt()
    world.step(86_400)
    bot.tick(3)
    assert bot.owned("ETH") == 0


def test_dry_run_pnl_includes_the_builder_fee(bot, world):
    bot.tick()
    world.set(LEADER, "BTC", "0.16")
    bot.tick()
    price = D(50000) * D("1.0005")
    assert bot.state.totals()[1] == D("0.0016") * price * (D("0.00045") + D("0.0003"))
    assert bot.state.daily_pnl() < 0
