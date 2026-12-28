"""Stops use the mark price. Without one, the mid price has to reach the same stop twice in a row."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from copybot_fakes import ACCOUNT, LEADER, Bot, World
from hypertape_copy.api import ApiError, InfoClient, WeightBudget

SIZE = D("0.0016")
KIND = "metaAndAssetCtxs"


@pytest.fixture
def world():
    return World()


def builder(world, tmp_path, live):
    def build(**settings):
        bot = Bot(world, tmp_path, live=live, **{"stop_loss_pct": D(5), "take_profit_pct": D(10)} | settings)
        bot.tick()
        world.set(LEADER, "BTC", "0.16")
        bot.tick()
        entry = bot.state.owned()["BTC"].entry_px
        assert bot.owned() == SIZE and D(50000) <= entry <= D(50030)
        return bot

    return build


@pytest.fixture(params=[False, True], ids=["dry-run", "live"])
def make(request, world, tmp_path):
    return builder(world, tmp_path, request.param)


@pytest.fixture
def paper(world, tmp_path):
    return builder(world, tmp_path, False)()


@pytest.fixture
def live(world, tmp_path):
    return builder(world, tmp_path, True)()


def step(bot, mid=None, mark=None, seconds=15):
    """One pass at these prices. Without a mark price the exchange lists none."""
    bot.world.mids["BTC"], bot.world.marks["BTC"] = D(mid or 50000), mark
    bot.tick(seconds=seconds)


def reasons(bot):
    return {coin: item.reason for coin, item in bot.state.triggered_exits().items()}


def asked(world):
    """Collect the info requests from now on."""
    kinds = []
    world.on_post = lambda body: kinds.append(body.get("type", "exchange"))
    return kinds


@pytest.mark.parametrize("mark, reason", [(47000, "stop_loss"), (56000, "take_profit")])
def test_the_mark_price_fires_at_once_although_the_mid_price_is_calm(make, mark, reason):
    bot = make()
    step(bot, 50000, mark)
    assert bot.owned() == 0 and reasons(bot) == {"BTC": reason}


@pytest.mark.parametrize("mid", [30000, 47000, 56000, 90000])
def test_a_calm_mark_price_overrules_any_mid_price(make, mid):
    bot = make(limits={"max_daily_loss_usd": D(1000)})
    for _ in range(4):
        step(bot, mid, 50000)
    assert bot.owned() == SIZE and not reasons(bot)


@pytest.mark.parametrize("pct, fires", [("-5", True), ("-4.9999", False), ("10", True), ("9.9999", False)])
def test_the_exact_threshold_fires_on_the_first_mark(make, pct, fires):
    bot = make()
    entry = bot.state.owned()["BTC"].entry_px
    step(bot, 50000, entry * (1 + D(pct) / 100))
    assert bool(reasons(bot)) is fires and (bot.owned() == 0) is fires


@pytest.mark.parametrize("mark", ["NaN", "Infinity", "-Infinity", "0", "-1", "", "abc", None, True, [], {}])
def test_a_bad_mark_price_never_fires_and_the_mid_price_takes_over(paper, world, mark):
    answer = world.info_metaAndAssetCtxs
    world.info_metaAndAssetCtxs = lambda *args: [answer(*args)[0], [{"markPx": mark}, {}, None]]
    for _ in range(3):
        step(paper, 50000)
    assert paper.owned() == SIZE and not reasons(paper)
    step(paper, 47000)
    assert paper.owned() == SIZE and not reasons(paper)
    step(paper, 47000)
    assert paper.owned() == 0 and reasons(paper) == {"BTC": "stop_loss"}


@pytest.mark.parametrize("value", ["NaN", "Infinity", "", None])
def test_an_unreadable_position_value_holds_everything(live, world, value):
    answer = world.info_clearinghouseState

    def broken(user, body):
        data = answer(user, body)
        for row in data["assetPositions"] if user == ACCOUNT else []:
            row["position"]["positionValue"] = value
        return data

    world.info_clearinghouseState = broken
    for _ in range(3):
        step(live, 47000)
    assert live.owned() == SIZE and not reasons(live) and not [o for o in world.order_actions() if o["r"]]


def test_the_mark_price_of_a_live_account_ignores_manual_size(live, world):
    """The value covers the whole position, so it has to be divided by all of it."""
    world.set(ACCOUNT, "BTC", "0.0116")
    account = live.info.account(ACCOUNT)
    assert account.positions["BTC"].mark_px == 50000
    world.marks["BTC"] = "48123.5"
    assert live.info.account(ACCOUNT).positions["BTC"].mark_px == D("48123.5")
    world.put(ACCOUNT, "BTC", "-0.0016")
    assert live.info.account(ACCOUNT).positions["BTC"].mark_px == D("48123.5")


@pytest.mark.parametrize("mid, reason", [(47000, "stop_loss"), (56000, "take_profit")])
def test_a_single_odd_mid_price_does_not_fire_but_two_in_a_row_do(make, mid, reason):
    bot = make()
    for _ in range(3):
        step(bot, mid)
        assert bot.owned() == SIZE and not reasons(bot)
        step(bot, 50000)
    step(bot, mid)
    assert not reasons(bot)
    step(bot, mid)
    assert bot.owned() == 0 and reasons(bot) == {"BTC": reason}


def test_opposite_spikes_and_a_calm_mark_in_between_start_over(make):
    bot = make()
    for _ in range(3):
        step(bot, 47000)
        step(bot, 56000)
    step(bot, 47000)
    step(bot, 47000, 50000)
    step(bot, 47000)
    assert bot.owned() == SIZE and not reasons(bot)
    step(bot, 47000)
    assert bot.owned() == 0


def test_a_restart_starts_the_mid_confirmation_over(make):
    bot = make()
    step(bot, 47000)
    bot.restart()
    step(bot, 47000)
    assert bot.owned() == SIZE and not reasons(bot)
    step(bot, 47000)
    assert bot.owned() == 0 and bot.state.db.execute("PRAGMA user_version").fetchone()[0] == 7


def test_the_same_odd_mid_price_seen_again_seconds_later_is_no_confirmation(make):
    bot = make()
    step(bot, 47000)
    step(bot, 47000, seconds=3)
    step(bot, 47000, seconds=3)
    assert bot.owned() == SIZE and not reasons(bot)
    step(bot, 47000, seconds=5)
    assert bot.owned() == 0


@pytest.mark.parametrize("broken", ["timeout", {}, [], [{}, []], [{"universe": []}, []], "short"])
def test_a_failed_mark_request_falls_back_too(paper, world, broken):
    bot = paper
    if broken == "timeout":
        world.broken.add(KIND)
    else:
        meta = world.info_meta(None, None)
        world.info_metaAndAssetCtxs = lambda *_: [meta, [{"markPx": "1"}]] if broken == "short" else broken
    step(bot, 47000)
    assert bot.owned() == SIZE and not reasons(bot)
    step(bot, 47000)
    assert bot.owned() == 0 and reasons(bot)


def test_without_a_mid_price_or_when_delisted_nothing_fires(paper, world):
    del world.mids["BTC"]
    world.marks["BTC"] = 47000
    world.broken.add(LEADER)
    paper.tick(3)
    assert paper.owned() == SIZE and not reasons(paper)
    world.mids["BTC"] = D(50000)
    meta = world.info_meta
    world.info_meta = lambda *args: {"universe": [row | {"isDelisted": True} for row in meta(*args)["universe"]]}
    paper.tick(3)
    assert paper.owned() == SIZE and not reasons(paper)


def test_a_manual_position_stays_and_the_latch_is_saved_before_the_order(world, tmp_path):
    bot = Bot(world, tmp_path, live=True, stop_loss_pct=D(5))
    bot.tick()
    world.set(LEADER, "BTC", "0.16")
    bot.tick()
    world.set(ACCOUNT, "BTC", world.positions[ACCOUNT]["BTC"] + D("0.01"))
    world.set(ACCOUNT, "ETH", 1)
    bot.tick()
    world.marks["ETH"] = 1000
    seen = []
    world.on_post = lambda body: seen.append(reasons(bot)) if "action" in body else None
    step(bot, 50000, 47000)
    assert seen == [{"BTC": "stop_loss"}]
    assert bot.owned() == 0 and world.positions[ACCOUNT] == {"BTC": D("0.01"), "ETH": D(1)}


# Request weight


def test_a_live_bot_never_requests_mark_prices(live, world):
    kinds = asked(world)
    for _ in range(4):
        step(live, 47000)  # not even if its positions come without a value
        step(live, 50000)
    step(live, 50000, 47000)
    assert live.owned() == 0 and KIND not in kinds


def test_a_live_bot_checks_its_mark_price_on_every_pass(live):
    step(live, 50000, 50000, seconds=3)
    step(live, 50000, 47000, seconds=3)
    assert live.owned() == 0


def test_a_paper_bot_requests_them_only_with_a_stop_and_a_position(paper, world):
    config = paper.config
    paper.engine.config = replace(config, stop_loss_pct=None, take_profit_pct=None)
    kinds = asked(world)
    paper.tick(20)
    assert paper.owned() == SIZE and KIND not in kinds
    paper.engine.config = config
    paper.tick()
    assert kinds.count(KIND) == 1
    world.set(LEADER, "BTC", 0)
    paper.tick()
    assert paper.owned() == 0
    kinds.clear()
    paper.tick(20)
    assert KIND not in kinds


def test_a_stop_that_already_fired_needs_no_more_mark_prices(paper, world):
    step(paper, 50000, 47000)
    kinds = asked(world)
    paper.tick(20)
    assert reasons(paper) and KIND not in kinds


@pytest.mark.parametrize("is_live, extra", [(True, 0), (False, 80)])
def test_the_exact_weight_of_mark_prices(world, tmp_path, is_live, extra):
    """Live 0. Paper 20 a pass, so 80 a minute however many coins, and never over 120."""
    used = {}
    for stop in (None, D(5)):
        path = tmp_path / str(stop)
        path.mkdir()
        world.__init__()
        bot = Bot(world, path, live=is_live, stop_loss_pct=stop)
        bot.tick()
        for coin, size in (("BTC", "0.16"), ("ETH", 4), ("SOL", 160)):
            world.set(LEADER, coin, size)
        bot.tick(2)
        assert len(bot.state.owned()) == 3
        clock = [0.0]
        bot.info.budget = WeightBudget(10**9, clock=lambda clock=clock: clock[0])
        kinds = asked(world)
        for seconds, passes in ((15, 4), (3, 20)):
            kinds.clear()
            clock[0] += 60
            bot.tick(passes, seconds=seconds)
            used[stop, seconds] = bot.info.budget.used(), kinds.count(KIND)
    assert used[None, 15][1] == used[None, 3][1] == 0
    assert used[D(5), 15] == (used[None, 15][0] + extra, extra // 20)
    assert used[D(5), 3][1] <= (0 if is_live else 6)


def test_mark_prices_replace_the_asset_list_request(paper, world):
    kinds = asked(world)
    for _ in range(2):
        paper.engine._assets_at -= 500  # due in 100 seconds of real time
        paper.tick()
    assert kinds.count(KIND) == 2 and "meta" not in kinds


def test_no_room_in_the_budget_means_the_mid_price_and_no_request(world):
    client = InfoClient("mainnet", world.post, WeightBudget(19, 0, critical=0))
    kinds = asked(world)
    with pytest.raises(ApiError, match="budget"):
        client.markets()
    assert not kinds
    client.budget = WeightBudget(20, 0, critical=0)
    assets, marks = client.markets()
    assert client.budget.used() == 20 and assets == InfoClient("mainnet", world.post).assets()
    assert marks == world.mids
