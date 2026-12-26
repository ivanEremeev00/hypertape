"""Copy-bot engine: diffs, baselines, HOLD, ownership, retries and minimum sizes."""

from decimal import Decimal as D

import pytest

from copybot_fakes import ACCOUNT, LEADER, LEADER2, Bot, World
from hypertape_copy.engine import Halted, advance, flatten
from hypertape_copy.state import LeaderRow


@pytest.fixture
def world():
    return World()


@pytest.fixture(params=[False, True], ids=["dry-run", "live"])
def bot(request, world, tmp_path):
    return Bot(world, tmp_path, live=request.param)


@pytest.fixture
def live(world, tmp_path):
    return Bot(world, tmp_path, live=True)


def open_btc(bot, size="0.16"):
    """The leader opens 8% of equity by default, so the bot wants $80."""
    bot.tick()
    bot.world.set(LEADER, "BTC", size)
    bot.tick()


def test_mirrors_open_reduce_and_close_in_proportion(bot, world):
    open_btc(bot)
    assert bot.owned() == D("0.0016")
    world.set(LEADER, "BTC", "0.08")
    bot.tick()
    assert bot.owned() == D("0.0008")
    world.set(LEADER, "BTC", 0)
    bot.tick()
    assert bot.owned() == 0


def test_flip_closes_first_then_opens_the_other_side(bot, world):
    open_btc(bot)
    world.set(LEADER, "BTC", "-0.16")
    bot.tick(2)
    assert D("-0.0016") <= bot.owned() <= D("-0.00159")  # paper fees shrink equity a little


def test_price_and_equity_moves_alone_never_trade(live, world):
    open_btc(live)
    count = len(world.sent)
    world.mids["BTC"] = D(51000)
    world.equity[LEADER] = D(60_000)
    live.tick(3)
    assert len(world.sent) == count


def test_existing_positions_are_not_copied_by_default(bot, world):
    world.set(LEADER, "BTC", "0.16")
    bot.tick(3)
    assert bot.owned() == 0
    world.set(LEADER, "BTC", "0.24")  # only the new 0.08 counts
    bot.tick()
    assert bot.owned() == D("0.0008")
    world.set(LEADER, "BTC", "0.16")
    bot.tick()
    assert bot.owned() == 0


def test_existing_positions_are_copied_when_enabled(world, tmp_path):
    bot = Bot(world, tmp_path, copy_existing_on_start=True)
    world.set(LEADER, "BTC", "0.16")
    bot.tick()
    assert bot.owned() == D("0.0016")


def test_advance_baseline_rules():
    row = LeaderRow(LEADER, "BTC", szi=D(10), baseline=D(10))
    row = advance(row, D(12), D(1), True, 1)
    assert (row.target, row.baseline) == (2, 10)
    row = advance(row, D(9), D(1), True, 2)
    assert (row.target, row.baseline) == (0, 9)
    row = advance(row, D(11), D(1), True, 3)
    assert row.target == 2
    grown = advance(row, D(15), D(1), False, 4)
    assert (grown.target, grown.baseline) == (2, 13)
    flipped = advance(row, D(-5), D(1), False, 5)
    assert (flipped.target, flipped.baseline) == (0, -5)
    assert advance(row, D(-5), D(1), True, 5).target == -5


def test_leader_close_while_offline_closes_with_reduce_only(live, world):
    open_btc(live)
    world.set(LEADER, "BTC", 0)
    world.step(7200)
    live.restart()
    live.tick()
    assert live.owned() == 0
    assert world.order_actions()[-1]["r"] is True


def test_leader_opens_while_offline_are_ignored(live, world):
    open_btc(live)
    world.set(LEADER, "BTC", "0.32")
    world.set(LEADER, "ETH", 5)
    live.restart()
    live.tick(2)
    assert live.owned() == D("0.0016") and live.owned("ETH") == 0
    world.set(LEADER, "BTC", "0.24")  # half of what we copied from
    live.tick()
    assert live.owned() == D("0.0008")


def test_long_outage_counts_as_a_restart(live, world):
    live.tick()
    world.broken.add(LEADER)
    live.tick(2, seconds=200)
    world.broken.clear()
    world.set(LEADER, "BTC", "0.16")
    live.tick()
    assert live.owned() == 0


@pytest.mark.parametrize("problem", ["unreadable", "stale", "zero-equity", "malformed", "unknown-mode"])
def test_bad_leader_data_holds_and_never_closes(live, world, problem, monkeypatch):
    open_btc(live)
    world.set(LEADER, "BTC", 0)
    if problem == "unreadable":
        world.broken.add(LEADER)
    elif problem == "stale":
        world.data_time[LEADER] = world.now - 600_000
    elif problem == "zero-equity":
        world.equity[LEADER] = D(0)
    elif problem == "malformed":
        real = world.info_clearinghouseState
        monkeypatch.setattr(
            world, "info_clearinghouseState",
            lambda user, body: {**real(user, body), "assetPositions": None} if user == LEADER else real(user, body),
        )  # fmt: skip
    else:
        world.modes[LEADER] = "somethingNew"
        live.info._modes.clear()
    live.tick(5)
    assert live.owned() == D("0.0016")
    assert world.positions[ACCOUNT]["BTC"] == D("0.0016")


def test_unreadable_own_account_or_prices_send_nothing(live, world):
    open_btc(live)
    count = len(world.sent)
    world.set(LEADER, "BTC", 0)
    for broken in ("allMids", ACCOUNT):
        world.broken = {broken}
        live.tick(2)
    assert len(world.sent) == count


def test_unified_account_that_went_flat_is_closed_not_held(live, world):
    """Unified wallets report accountValue 0 when flat. Their equity is the spot USDC balance."""
    world.modes[LEADER] = "unifiedAccount"
    world.equity[LEADER] = D(7)  # not meaningful in this mode
    world.spot[LEADER] = D(100_000)
    open_btc(live)
    assert live.owned() == D("0.0016")
    world.equity[LEADER] = D(0)
    world.set(LEADER, "BTC", 0)
    live.tick()
    assert live.owned() == 0


def test_tiny_leader_equity_cannot_scale_up_entries(live, world):
    world.equity[LEADER] = D(5)
    open_btc(live)
    assert live.owned() == 0


# Ownership


def test_manual_position_in_the_same_coin_is_never_touched(live, world):
    world.set(ACCOUNT, "BTC", "0.5")
    open_btc(live)
    world.set(LEADER, "BTC", 0)
    live.tick(2)
    assert world.positions[ACCOUNT]["BTC"] == D("0.5") and not world.order_actions()


def test_manual_add_on_top_survives_the_bot_exit(live, world):
    open_btc(live)
    world.set(ACCOUNT, "BTC", "0.1016")
    world.set(LEADER, "BTC", 0)
    live.tick(2)
    assert world.positions[ACCOUNT]["BTC"] == D("0.1") and live.owned() == 0


def test_position_closed_by_hand_is_not_reopened(live, world):
    open_btc(live)
    world.set(ACCOUNT, "BTC", 0)
    count = len(world.order_actions())
    live.tick()
    assert live.owned() == D("0.0016")  # one read is not enough
    live.tick(3)
    assert live.owned() == 0 and len(world.order_actions()) == count


def test_manual_flip_gives_up_ownership_without_trading(live, world):
    open_btc(live)
    world.set(ACCOUNT, "BTC", "-0.2")
    world.set(LEADER, "BTC", 0)
    live.tick(3)
    assert live.owned() == 0 and world.positions[ACCOUNT]["BTC"] == D("-0.2")


def test_ownership_survives_restart(live, world):
    open_btc(live)
    live.restart()
    assert live.owned() == D("0.0016")
    live.tick(2)
    assert len(world.order_actions()) == 1


# Idempotency


def test_timeout_after_execution_is_resolved_and_not_repeated(live, world):
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    world.fail = "after"
    live.tick()
    assert live.owned() == 0 and "BTC" in live.state.pending()
    world.fail = None
    live.restart()  # the intent was saved before sending
    live.tick(3)
    assert live.owned() == D("0.0016") == world.positions[ACCOUNT]["BTC"]
    assert len(world.order_actions()) == 1


def test_timeout_before_execution_waits_for_expiry_then_retries(live, world):
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    world.fail = "before"
    live.tick()
    world.fail = None
    assert world.sent[-1]["expiresAfter"] == live.state.pending()["BTC"].expires_ms
    live.tick(seconds=5)
    assert len(world.order_actions()) == 1  # still possible that the first one lands
    live.tick(2, seconds=15)
    first, second = world.order_actions()
    assert first["c"] != second["c"] and live.owned() == D("0.0016")


def test_unresolved_order_blocks_that_coin(live, world):
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    world.fail = "after"
    live.tick()
    world.fail = None
    world.broken.add("orderStatus")
    world.set(LEADER, "BTC", 0)
    live.tick(4)
    assert len(world.order_actions()) == 1
    world.broken.clear()
    live.tick(2)
    assert live.owned() == 0 and "BTC" not in world.positions[ACCOUNT]


def test_cloid_is_deterministic_and_unique_per_intent(live):
    state = live.state
    args = ("BTC", 0, True, D("0.0016"), False)
    assert state.cloid(*args) == state.cloid("BTC", 0, True, D("0.00160"), False)
    assert len(state.cloid(*args)) == 34
    variants = [("ETH", *args[1:]), ("BTC", 1, *args[2:]), ("BTC", 0, False, *args[3:]), (*args[:3], D(1), False)]
    assert len({state.cloid(*v) for v in [args, *variants]}) == 5
    intent = state.create_intent("BTC", True, D("0.0016"), D(50000), False, 1000)
    assert intent.cloid == state.cloid(*args)
    live.restart()
    assert live.state.pending()["BTC"].cloid == intent.cloid == live.state.cloid(*args)


def test_settling_twice_books_once(live):
    intent = live.state.create_intent("BTC", True, D(1), D(100), False, 1000)
    for _ in range(2):
        live.state.settle(intent, D(1), D(100), D("0.5"))
    assert live.owned() == 1 and live.state.totals() == (0, D("0.5"))


def test_partial_fills_continue_until_the_target(live, world):
    world.fill_ratio = D("0.5")
    open_btc(live)
    assert live.owned() == D("0.0008")
    world.fill_ratio = D(1)
    live.tick()
    assert live.owned() == D("0.0016")


def test_unfilled_entry_expires_instead_of_chasing(live, world):
    live.tick()
    world.set(LEADER, "BTC", "0.16")
    world.reject = "Order could not immediately match against any resting orders."
    live.tick(25)
    world.reject = None
    live.tick(3)
    assert live.owned() == 0 and live.state.target("BTC") == 0


# Minimum size and dust


def test_small_entries_add_up_to_ten_dollars(live, world):
    open_btc(live, "0.012")  # $6 for us
    assert not world.order_actions()
    world.set(LEADER, "BTC", "0.024")
    live.tick()
    assert live.owned() == D("0.00024")


def test_small_reductions_wait_and_full_dust_close_is_reduce_only(live, world):
    open_btc(live)
    world.set(LEADER, "BTC", "0.15")
    live.tick()
    assert live.owned() == D("0.0016")  # a $5 reduction cannot be sent
    world.set(LEADER, "BTC", "0.13")
    live.tick()
    assert live.owned() == D("0.0013")  # but it was not forgotten
    world.mids["BTC"] = D(5000)  # now worth $6.50
    world.set(LEADER, "BTC", 0)
    live.tick()
    assert live.owned() == 0 and world.order_actions()[-1]["r"] is True


def test_a_reduction_never_leaves_dust(live, world):
    open_btc(live)
    world.set(LEADER, "BTC", "0.015")  # would leave $7.50
    live.tick()
    assert live.owned() == 0


def test_refused_dust_close_is_not_hammered(live, world):
    open_btc(live)
    world.set(LEADER, "BTC", 0)
    world.reject = "Order must have minimum value of $10."
    live.tick(5)
    assert len(world.order_actions()) == 2 and live.owned() == D("0.0016")


def test_new_size_rules_are_loaded_after_a_tick_error(live, world):
    live.tick()
    world.meta[0] = ("BTC", 3, 40)
    world.reject = "Price must be divisible by tick size."
    world.set(LEADER, "BTC", "0.16")
    live.tick()
    world.reject = None
    live.tick(3)
    assert live.owned() == D("0.001")


# Several leaders, feed badges, kill and flatten


def test_two_leaders_split_equity_and_net(world, tmp_path):
    bot = Bot(world, tmp_path, live=True, leaders=(LEADER, LEADER2))
    open_btc(bot)
    assert bot.owned() == D("0.0008")
    world.set(LEADER2, "BTC", "-0.16")
    bot.tick()
    assert bot.owned() == 0


def test_losing_the_badge_stops_entries_and_allows_exits(world, tmp_path):
    bot = Bot(world, tmp_path, live=True, leaders=(), feed_leaders=(LEADER,))
    open_btc(bot)
    assert bot.owned() == D("0.0016")
    world.styles[LEADER] = "scalp"
    world.step(301)
    world.set(LEADER, "BTC", "0.32")
    world.set(LEADER, "ETH", 5)
    bot.tick(3)
    assert bot.owned() == D("0.0016") and bot.owned("ETH") == 0
    world.set(LEADER, "BTC", 0)
    bot.tick()
    assert bot.owned() == 0
    world.styles[LEADER] = "intraday"
    world.step(301)
    bot.tick(2)
    assert bot.owned("ETH") == 0  # opened without a badge, so never chased


def test_missing_feed_stops_entries_only_for_feed_wallets(world, tmp_path, monkeypatch):
    monkeypatch.setattr(world, "feed", lambda url: {"schema_version": 2})
    bot = Bot(world, tmp_path, leaders=(LEADER2,), feed_leaders=(LEADER,))
    bot.tick()
    world.set(LEADER, "BTC", "0.4")
    world.set(LEADER2, "ETH", 5)
    bot.tick()
    assert bot.owned() == 0 and bot.owned("ETH") > 0


def test_kill_cancels_only_bot_orders_and_keeps_positions(live, world):
    open_btc(live)
    ours = world.order_actions()[0]["c"]
    world.open_orders = [{"coin": "BTC", "cloid": ours}, {"coin": "BTC", "cloid": "0x" + "9" * 32}, {"coin": "ETH"}]
    world.set(LEADER, "BTC", 0)
    live.config.kill_file.write_text("now")
    with pytest.raises(Halted):
        live.tick()
    assert [o.get("cloid") for o in world.open_orders] == ["0x" + "9" * 32, None]
    assert live.owned() == D("0.0016") and len(world.order_actions()) == 1
    assert live.state.halt_reason() == "kill"


def test_flatten_closes_bot_size_only_and_does_not_reopen(live, world):
    open_btc(live)
    world.set(ACCOUNT, "BTC", "0.0516")
    world.set(ACCOUNT, "ETH", 3)
    live.config.kill_file.write_text("now")
    assert flatten(live.engine, sleep=world.step) == {}
    assert world.positions[ACCOUNT] == {"BTC": D("0.05"), "ETH": D(3)}
    live.config.kill_file.unlink()
    live.tick(3)
    assert live.owned() == 0


def test_flatten_reports_what_it_could_not_close(live, world):
    open_btc(live)
    world.reject = "Order must have minimum value of $10."
    assert flatten(live.engine, sleep=world.step) == {"BTC": D("0.0016")}
    assert len(world.order_actions()) == 2
