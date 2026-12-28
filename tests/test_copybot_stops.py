"""Copy or fade, stop-loss and take-profit, and the latch that keeps a stopped coin closed."""

import json
from dataclasses import replace
from decimal import Decimal as D

import pytest

from copybot_fakes import ACCOUNT, LEADER, LEADER2, Bot, World
from hypertape_copy.config import Config, ConfigError, parse_config, render_config
from hypertape_copy.engine import flatten
from hypertape_copy.risk import Order, RiskRejected, price_move_pct, stop_reason
from hypertape_copy.state import State, StateError

SIZE = D("0.0016")  # what the bot holds when the leader opens 0.16 BTC


@pytest.fixture
def world():
    return World()


@pytest.fixture(params=[False, True], ids=["dry-run", "live"])
def make(request, world, tmp_path):
    return lambda **settings: Bot(world, tmp_path, live=request.param, **settings)


@pytest.fixture
def live(world, tmp_path):
    return lambda **settings: Bot(world, tmp_path, live=True, **settings)


def leader(bot, size, who=LEADER, coin="BTC", ticks=1):
    bot.world.set(who, coin, size)
    bot.tick(ticks)


def price(bot, value, coin="BTC", ticks=1):
    bot.world.mids[coin] = D(value)
    bot.tick(ticks)


def opened(bot, size="0.16"):
    bot.tick()
    leader(bot, size)
    assert abs(bot.owned()) == SIZE
    return bot


def latches(bot):
    return {coin: (item.blocked_side, item.reason) for coin, item in bot.state.triggered_exits().items()}


def orders(bot):
    return bot.state.db.execute("SELECT COUNT(*) FROM intents").fetchone()[0]


# Direction


def test_fade_takes_the_opposite_side_all_the_way(make):
    bot = make(direction="fade")
    bot.tick()
    leader(bot, "0.16")
    assert bot.owned() == -SIZE
    leader(bot, "0.24")
    assert D("-0.0024") <= bot.owned() <= D("-0.00239")
    leader(bot, "0.12")
    assert D("-0.0012") <= bot.owned() <= D("-0.00119")
    leader(bot, "-0.16", ticks=2)
    assert D("0.00159") <= bot.owned() <= SIZE
    leader(bot, 0)
    assert bot.owned() == 0


def test_fade_nets_leaders_and_obeys_the_caps(make):
    bot = make(direction="fade", leaders=(LEADER, LEADER2), limits={"max_coin_usd": D(100), "max_order_usd": D(60)})
    bot.tick()
    bot.world.set(LEADER, "BTC", "0.4")
    bot.world.set(LEADER2, "BTC", "-0.2")
    bot.tick()  # half of the equity each: 10% long less 5% short, faded
    assert D("-0.001") <= bot.owned() <= D("-0.00099")
    leader(bot, 5, ticks=4)
    assert -90 <= bot.owned() * 50000 <= -80


def test_fade_leaves_a_manual_position_alone(live, world):
    bot = live(direction="fade")
    world.set(ACCOUNT, "BTC", "0.01")
    bot.tick()
    bot.state.put("lost", "")
    leader(bot, "0.16", ticks=3)
    assert bot.owned() == 0 and world.positions[ACCOUNT]["BTC"] == D("0.01") and world.order_actions() == []


@pytest.mark.parametrize("restart", [True, False])
def test_a_new_direction_closes_first_and_trades_only_new_changes(make, restart):
    bot = opened(make())
    config = replace(bot.config, direction="fade")
    if restart:
        bot.config = config
        bot.restart()
    else:  # the hosted service swaps the settings of a running engine
        bot.engine.config = bot.executor.config = config
    bot.tick(3)
    assert bot.owned() == 0
    leader(bot, "0.24")
    assert D("-0.0008") <= bot.owned() <= D("-0.00079")
    leader(bot, 0)
    assert bot.owned() == 0


def test_a_new_direction_closes_even_if_the_leader_is_unreadable(live, world):
    bot = opened(live())
    world.broken.add(LEADER)
    bot.config = replace(bot.config, direction="fade")
    bot.restart()
    bot.tick()
    assert bot.owned() == 0 and world.order_actions()[-1]["r"] is True


# The trigger


@pytest.mark.parametrize("size, entry, mark, want", [
    (1, 100, 95, -5), (1, 100, 120, 20), (-1, 100, 95, 5), (-1, 100, 120, -20), (1, 0, 95, None), (1, 100, 0, None),
    (0, 100, 95, None), (1, -1, 95, None), (1, 100, None, None), (1, "NaN", 95, None), (1, 100, "Infinity", None),
])  # fmt: skip
def test_price_move(size, entry, mark, want):
    assert price_move_pct(D(size), D(entry), None if mark is None else D(mark)) == want


def test_stop_reason():
    assert stop_reason(D(-5), D(5), None) == "stop_loss" and stop_reason(D("-4.99"), D(5), None) is None
    assert stop_reason(D(20), None, D(20)) == "take_profit" and stop_reason(D("19.99"), D(5), D(20)) is None
    assert stop_reason(None, D(5), D(5)) is None and stop_reason(D(-99), None, None) is None
    assert stop_reason(D(-5), D(5), D(-10)) == "stop_loss"  # both at once is only possible with corrupt settings


@pytest.mark.parametrize("direction, side, before, hit, reason", [
    ("copy", "0.16", 47600, 47500, "stop_loss"), ("copy", "0.16", 54900, 55100, "take_profit"),
    ("copy", "-0.16", 52400, 52600, "stop_loss"), ("copy", "-0.16", 45100, 44900, "take_profit"),
    ("fade", "0.16", 52400, 52600, "stop_loss"), ("fade", "0.16", 45100, 44900, "take_profit"),
    ("fade", "-0.16", 47600, 47400, "stop_loss"), ("fade", "-0.16", 54900, 55100, "take_profit"),
])  # fmt: skip
def test_stop_closes_and_never_reenters(make, direction, side, before, hit, reason):
    bot = opened(make(direction=direction, stop_loss_pct=D(5), take_profit_pct=D(10)), side)
    held = "long" if bot.owned() > 0 else "short"
    price(bot, before)
    assert bot.owned() and not latches(bot)
    price(bot, hit)
    assert bot.owned() == 0 and latches(bot) == {"BTC": (held, reason)}
    count = orders(bot)
    for step in range(12):  # the price swings back and forth, and the leader keeps adding and trimming
        bot.world.set(LEADER, "BTC", D(side) * D(["1", "1.5", "0.5", "3"][step % 4]))
        price(bot, [50000, before, hit][step % 3])
    bot.tick(5, seconds=400)
    assert bot.owned() == 0 and orders(bot) == count and latches(bot) == {"BTC": (held, reason)}


def test_without_stops_nothing_changes(make):
    bot = opened(make(limits={"max_daily_loss_usd": D(1000)}))
    price(bot, 30000, ticks=2)
    price(bot, 60000, ticks=2)
    assert bot.owned() == SIZE and not latches(bot)


# The latch


def test_a_flat_leader_lifts_the_latch(make):
    bot = opened(make(stop_loss_pct=D(5)))
    price(bot, 47000)
    leader(bot, 0)
    assert not latches(bot) and bot.owned() == 0
    leader(bot, "0.16")
    assert bot.owned() > 0


def test_a_flip_lifts_the_latch_and_opens_the_other_side(make):
    bot = opened(make(stop_loss_pct=D(5)))
    price(bot, 47000)
    leader(bot, "-0.16")
    assert not latches(bot) and bot.owned() < 0
    price(bot, 50000)
    assert latches(bot) == {"BTC": ("short", "stop_loss")} and bot.owned() == 0


def test_the_latch_survives_restarts_and_outages(make):
    bot = opened(make(stop_loss_pct=D(5)))
    price(bot, 47000)
    count = orders(bot)
    for _ in range(3):
        bot.restart()
        bot.tick(2)
    bot.world.broken.add(LEADER)
    bot.tick(3, seconds=200)
    bot.world.broken.clear()
    bot.config = replace(bot.config, stop_loss_pct=None)  # switching the stop off does not open anything either
    bot.restart()
    leader(bot, "0.32", ticks=2)
    assert latches(bot) and bot.owned() == 0 and orders(bot) == count
    bot.world.set(LEADER, "BTC", 0)
    bot.restart()
    bot.tick()
    assert not latches(bot)


def test_only_the_stopped_coin_is_blocked(make):
    bot = opened(make(stop_loss_pct=D(5)))
    leader(bot, 4, coin="ETH")
    bot.world.set(LEADER, "SOL", 160)
    price(bot, 47000)
    assert bot.owned() == 0 and bot.owned("ETH") > 0 and bot.owned("SOL") > 0 and set(latches(bot)) == {"BTC"}


def test_two_leaders_keep_the_latch_until_their_sum_is_flat(make):
    bot = make(stop_loss_pct=D(5), leaders=(LEADER, LEADER2))
    bot.tick()
    leader(bot, "0.16")
    leader(bot, "0.16", LEADER2)
    price(bot, 47000)
    leader(bot, 0)
    assert latches(bot) and bot.owned() == 0
    leader(bot, 0, LEADER2)
    assert not latches(bot)


def test_the_stop_needs_no_leader_data(live, world):
    bot = opened(live(stop_loss_pct=D(5)))
    world.broken.add(LEADER)
    bot.tick(2, seconds=100)  # its last data is too old to trade on
    price(bot, 47000)
    assert bot.owned() == 0 and world.order_actions()[-1]["r"] is True
    world.broken.clear()
    bot.tick(3)
    assert bot.owned() == 0 and latches(bot)


def test_a_partial_close_goes_on_even_if_the_price_recovers(live, world):
    bot = opened(live(stop_loss_pct=D(5)))
    world.fill_ratio = D("0.5")
    price(bot, 47000)
    assert bot.owned() == SIZE / 2 and len(world.order_actions()) == 2  # one try per pass
    world.fill_ratio = D(1)
    price(bot, 50000)
    assert bot.owned() == 0 and latches(bot)
    bot.tick(3)
    assert bot.owned() == 0 and all(o["r"] for o in world.order_actions()[1:])


def test_a_refused_or_lost_close_is_finished_later(live, world):
    bot = opened(live(stop_loss_pct=D(5)))
    world.fail = "before"
    price(bot, 47000)
    assert bot.owned() == SIZE and latches(bot)  # saved before the order was sent
    world.fail = None
    bot.restart()
    price(bot, 50000, ticks=6)
    assert bot.owned() == 0 and latches(bot)


def test_an_entry_that_was_still_filling_cannot_fake_a_flat_leader(live, world):
    """Unfilled growth shrinks with the equity. After a stop it is gone, so it must not take the target to zero."""
    bot = live(stop_loss_pct=D(5))
    bot.tick()
    world.fill_ratio = D("0.5")
    leader(bot, "0.16")
    world.fill_ratio = D(1)

    def lose_everything(body):  # right after the close, before the leader's next change is sized
        if body.get("action", {}).get("type") == "order":
            world.equity[ACCOUNT] = D(0)

    world.on_post = lose_everything
    world.mids["BTC"] = D(47000)
    leader(bot, "0.2")
    assert world.equity[ACCOUNT] == 0 and bot.owned() == 0 and latches(bot)
    world.on_post = None
    world.equity[ACCOUNT] = D(1000)
    leader(bot, "0.32", ticks=2)
    assert bot.owned() == 0 and latches(bot)


def test_the_stop_never_touches_a_manual_position(live, world):
    bot = opened(live(stop_loss_pct=D(5)))
    world.set(ACCOUNT, "ETH", 1)  # another coin, by hand
    world.set(ACCOUNT, "BTC", world.positions[ACCOUNT]["BTC"] + D("0.01"))  # and the same coin
    bot.tick()
    world.mids["ETH"] = D(1000)
    price(bot, 47000)
    bot.tick(3)
    assert bot.owned() == 0 and world.positions[ACCOUNT] == {"BTC": D("0.01"), "ETH": D(1)}
    assert D(world.order_actions()[-1]["s"]) == SIZE and len(world.order_actions()) == 2
    assert set(latches(bot)) == {"BTC"}


def test_a_stop_works_while_trading_is_halted(live, world):
    bot = opened(live(stop_loss_pct=D(5)))
    bot.state.halt("test", "")
    price(bot, 47000)
    assert bot.owned() == 0


def test_the_risk_gate_refuses_a_blocked_side_too(make):
    bot = make()
    bot.tick()
    bot.state.latch_exit("BTC", "long", "stop_loss", D(-5))
    bot.engine._refresh(full=True, verify=True)
    view = bot.engine._view
    with pytest.raises(RiskRejected, match="stop closed this side"):
        bot.gate.check(Order("BTC", True, D("0.001"), D(50000), False), view)
    bot.gate.check(Order("BTC", False, D("0.001"), D(50000), False), view)


def test_flatten_clears_the_latch_and_only_new_changes_trade(make):
    bot = opened(make(stop_loss_pct=D(5)))
    price(bot, 47000)
    assert flatten(bot.engine) == {} and not latches(bot)
    bot.tick(3)
    assert bot.owned() == 0
    leader(bot, "0.32")
    assert bot.owned() > 0


def test_other_leaders_clear_the_latch_without_a_late_entry(make):
    bot = opened(make(stop_loss_pct=D(5)))
    price(bot, 47000)
    bot.config = replace(bot.config, leaders=(LEADER, LEADER2))
    bot.restart()
    bot.tick(3)
    assert not latches(bot) and bot.owned() == 0
    leader(bot, "0.48")
    assert bot.owned() > 0


def test_dropping_an_idle_leader_keeps_the_latch(make):
    bot = opened(make(stop_loss_pct=D(5), leaders=(LEADER2, LEADER)), "0.32")
    price(bot, 47000)
    bot.config = replace(bot.config, leaders=(LEADER,))
    bot.restart()
    bot.tick(2)
    assert latches(bot) and bot.owned() == 0


# Settings and stored state


def test_a_version_6_history_is_upgraded(make):
    bot = opened(make())
    bot.state.db.execute("DROP TABLE triggered_exits")
    bot.state.db.execute("DELETE FROM meta WHERE key IN ('direction', 'leaders')")
    bot.state.db.execute("PRAGMA user_version = 6")
    bot.config = replace(bot.config, stop_loss_pct=D(5))
    bot.restart()
    bot.tick(2)
    assert bot.owned() == SIZE and bot.state.triggered_exits() == {}
    price(bot, 47000)
    assert bot.owned() == 0 and latches(bot)
    path = bot.state.path
    bot.state.db.execute("PRAGMA user_version = 5")
    bot.state.close()
    with pytest.raises(StateError, match="another version"):
        State(path, f"test {bot.config.path.parent}")


def test_config_defaults_and_rendering(tmp_path):
    path = tmp_path / "c.toml"
    for config in (parse_config("", path), parse_config(render_config(LEADER, None, (), (), "mainnet"), path)):
        assert (config.direction, config.stop_loss_pct, config.take_profit_pct) == ("copy", None, None)
    text = render_config(LEADER, None, (), (), "mainnet", "fade", D("7.5"), D(100))
    config = parse_config(text, path)
    assert (config.direction, config.stop_loss_pct, config.take_profit_pct) == ("fade", D("7.5"), D(100))
    assert Config(path).direction == "copy"


@pytest.mark.parametrize("line", [
    'direction = "FADE"', "direction = true", "direction = []", "stop_loss_pct = 0", "stop_loss_pct = 95.01",
    "stop_loss_pct = nan", "stop_loss_pct = inf", "stop_loss_pct = true", 'stop_loss_pct = "off"',
    "take_profit_pct = 0.5", "take_profit_pct = 500.1", "take_profit_pct = -5",
])  # fmt: skip
def test_bad_settings_are_refused(tmp_path, line):
    with pytest.raises(ConfigError):
        parse_config(line, tmp_path / "c.toml")


def test_public_form(make):
    bot = opened(make(stop_loss_pct=D(5)))
    price(bot, 45930)
    (item,) = bot.state.triggered_exits().values()
    data = item.public()
    assert data["triggered_at"].endswith("Z") and D("-8.2") < data["trigger_pct"] < D("-8.1")
    assert json.dumps(data, default=float)
