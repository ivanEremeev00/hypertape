"""The offline cases of the final safety audit (F01 to F08), unchanged, plus checks of each fix. Fakes only."""

from decimal import Decimal as D

import pytest

from copybot_fakes import ACCOUNT, AGENT, LEADER, Bot, World
from hypertape_copy import cli, state
from hypertape_copy.api import ApiError
from hypertape_copy.config import load_config, render_config
from hypertape_copy.engine import flatten
from hypertape_copy.preflight import LiveRefused, check_approvals

HOUR = 3_600_000


@pytest.fixture
def pair(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True)
    b.tick()
    return w, b


def test_stale_exchange_account(pair):
    w, b = pair
    w.step(1)
    w.frozen_account = w.info_clearinghouseState(ACCOUNT, {})
    w.equity[ACCOUNT] = D(100)
    w.set(LEADER, "BTC", ".16")
    b.tick(seconds=40)
    print(
        "account age in ms, target, actual",
        w.now - w.frozen_account["time"],
        b.state.target("BTC"),
        w.positions[ACCOUNT],
    )
    assert not w.order_actions(), "40s-old exchange snapshot, refreshed locally in 0s"


@pytest.mark.parametrize("event", ["frontendOpenOrders", "updateLeverage"])
def test_withdrawal_during_preparation(pair, event):
    w, b = pair

    def delay(body):
        if (body.get("type") or body.get("action", {}).get("type")) == event:
            w.step(8)
            w.equity[ACCOUNT] = D(100)

    w.on_post = delay
    w.set(LEADER, "BTC", ".16")
    b.tick()
    print(
        event, "verified equity, target, actual", b.engine._own.equity_low, b.state.target("BTC"), w.positions[ACCOUNT]
    )
    assert not w.order_actions(), "fresh $100 account implies $8 under minimum"


def test_known_expiration_between_polls(pair, monkeypatch):
    from types import SimpleNamespace

    from hypertape_copy import engine

    w, b = pair
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: w.now / 1000))

    w.agents[0]["validUntil"] = w.now + 20000
    b.engine.approvals = lambda: check_approvals(b.config, b.info, w.now, live=True)
    b.tick()
    assert w.now < w.agents[0]["validUntil"]
    w.set(LEADER, "BTC", ".16")
    b.tick()
    print("ms past expiry, signed", w.now - w.agents[0]["validUntil"], [a["action"]["type"] for a in w.sent])
    assert not w.sent


def test_delayed_payment_after_exit_near_hour(pair):
    w, b = pair
    w.set(LEADER, "BTC", ".398")
    b.tick(3)
    assert b.owned() == D(".00398")
    w.step(3590 - w.now % HOUR / 1000)
    b.engine.tick()
    hour = w.now + 10000
    w.step(12)
    w.mids["BTC"] = D(37550)
    # A payment due at 17:00:00.040 becomes visible in userFunding at 17:00:12.
    w.pay_funding("BTC", "-0.50", b.owned(), hour + 40)
    w.funding_rates["BTC"] = [{"time": hour + 40, "fundingRate": "0.0033458"}]
    w.funding[-1]["delta"]["fundingRate"] = w.funding_rates["BTC"][0]["fundingRate"]
    funding = w.info_userFunding
    w.info_userFunding = lambda user, body: [] if w.now < hour + 12000 else funding(user, body)
    w.set(LEADER, "BTC", 0)
    b.engine.tick()
    assert not b.owned()
    before = b.state.daily_pnl()
    assert before > -50 and before - D("0.50") < -50
    w.set(LEADER, "ETH", "4")
    b.tick(seconds=6)
    print(
        "ms since hour, pnl excluding payment before entry, true pnl, complete, new position",
        w.now - hour,
        before,
        before - D("0.50"),
        b.journal.complete,
        w.positions[ACCOUNT],
    )
    assert not b.owned("ETH")


def test_mode_switch_after_first_verified_read(tmp_path):
    w = World()
    w.modes[ACCOUNT] = "unifiedAccount"
    w.spot[ACCOUNT] = D(2000)
    b = Bot(w, tmp_path, live=True)
    b.tick()

    def change(body):
        if body.get("action", {}).get("type") == "updateLeverage":
            w.modes[ACCOUNT] = "disabled"
            w.equity[ACCOUNT] = D(200)
            w.spot[ACCOUNT] = D(1800)

    w.on_post = change
    w.set(LEADER, "BTC", ".16")
    b.tick()
    print("BTC target despite mode mismatch", b.state.target("BTC"))
    assert not w.order_actions()
    b.tick(2)
    print("verified post-mode equity, actual", b.engine._own.equity_low, w.positions[ACCOUNT])
    assert b.owned() <= D(".00032")


def test_hour_pending_fill(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True, limits={"max_daily_loss_usd": D(1)})
    b.tick()
    w.step(3590 - w.now % HOUR / 1000)
    b.engine.tick()
    hour = w.now + 10000
    w.hide_fills = True
    w.set(LEADER, "BTC", ".16")
    b.tick(seconds=9)
    assert w.positions[ACCOUNT]["BTC"] == D(".00160") and b.state.pending()
    w.step(7)
    w.mids["BTC"] = D(49450)
    w.pay_funding("BTC", "-0.12", ".0016", hour + 40)
    w.funding_rates["BTC"] = [{"time": hour + 40, "fundingRate": "0.00151668"}]
    w.funding[-1]["delta"]["fundingRate"] = w.funding_rates["BTC"][0]["fundingRate"]
    b.engine.tick()
    w.hide_fills = False
    w.set(LEADER, "ETH", "4")
    b.tick()
    print(
        "visible funding, booked funding, hour, complete, pnl, actual",
        len(w.funding),
        b.state.totals()[2],
        b.state.get("funding_hour"),
        b.journal.complete,
        b.state.daily_pnl(),
        w.positions[ACCOUNT],
    )
    assert not b.owned("ETH")


def test_full_history_loss_31d(pair, tmp_path):
    w, b = pair
    w.set(LEADER, "BTC", ".398")
    b.tick(3)
    assert b.owned() == D(".00398")
    b.state.close()
    (tmp_path / "bot.sqlite").rename(tmp_path / "backup.sqlite")
    (state.DATA_DIR / "checkpoints").rename(tmp_path / "old-checkpoints")
    w.step(31 * 86400)
    w.midnight["BTC"] = D(65000)
    b.start()
    b.tick()
    w.set(LEADER, "ETH", 4)
    b.tick()
    print(
        "reset loss, halt, PnL, actual",
        b.state.get("lost_open"),
        b.state.halt_reason(),
        b.state.daily_pnl(),
        w.positions[ACCOUNT],
    )
    assert not b.owned("ETH")


@pytest.mark.parametrize("command", [["kill"], ["flatten", "--confirm"]])
def test_missing_db_cannot_confirm_cleanup(tmp_path, command, monkeypatch, capsys):
    path = tmp_path / "config.toml"
    path.write_text(render_config(AGENT, ACCOUNT, (LEADER,), (), "mainnet").replace('"dry-run"', '"live"', 1))
    path.chmod(0o600)
    config = load_config(path)
    db = cli.open_state(config, True)
    db.create_intent("BTC", True, D(".0016"), D(50000), False, 15_000)
    assert db.checkpoint.exists() and db.revision() == 1
    db.close()
    cli.state_path(config, True).rename(tmp_path / "backup.sqlite")

    def blocked(*args, **kwargs):
        raise AssertionError("No real network access in this test")

    monkeypatch.setattr(cli, "InfoClient", blocked)
    args = cli.parser().parse_args([*command, "--config", str(path)])
    try:
        code = (cli.cmd_kill if command[0] == "kill" else cli.cmd_flatten)(args)
    except state.StateError:
        code = 1
    text = capsys.readouterr()
    print(command, code, text.out, text.err)
    if command[0] == "kill":
        assert state.kill_file().exists()
    assert code != 0, "missing DB with prior intent, cleanup unknown"


@pytest.mark.parametrize("use_flatten", [False, True])
def test_shared_account_nearby_price(pair, use_flatten):
    w, b = pair
    w.set(LEADER, "BTC", ".16")
    b.tick()
    assert b.owned() == D(".00160")
    w.step(10)
    w.set(ACCOUNT, "BTC", 0)
    w.step(1)
    w.mids["BTC"] = D(50001)
    w.set(ACCOUNT, "BTC", ".00160")
    w.step(1)
    w.set(LEADER, "BTC", 0)
    listing = w.info_userFillsByTime
    w.info_userFillsByTime = lambda u, q: listing(u, q)[:1] if len(w.order_actions()) == 1 else listing(u, q)
    if use_flatten:
        flatten(b.engine, attempts=2)
    else:
        b.tick()
    print("shared account residual at adjacent price", w.positions[ACCOUNT])
    assert w.positions[ACCOUNT].get("BTC") == D(".00160")


# More cases for each fix. Everything above is the auditor's.


def test_f01_only_the_unfilled_part_follows_a_loss_of_equity(pair):
    w, b = pair
    w.set(LEADER, "BTC", ".5")  # .005 BTC, more than one order
    b.tick()
    filled = b.owned()
    assert 0 < filled < D(".002")
    w.equity[ACCOUNT] = D(500)
    b.tick()
    assert b.state.target("BTC") == filled + (D(".005") - filled) / 2
    w.equity[ACCOUNT] = D(2000)  # a gain never enlarges what was already decided
    b.tick(3)
    assert filled < b.owned() <= filled + (D(".005") - filled) / 2


def test_f01_an_older_open_entry_is_resized_before_new_growth_is_added(pair):
    w, b = pair
    w.on_post = lambda body: w.broken.add("frontendOpenOrders")  # nothing can be bought yet
    w.set(LEADER, "BTC", ".16")
    b.tick()
    w.equity[ACCOUNT] = D(100)
    w.set(LEADER, "BTC", ".32")
    b.tick()
    w.on_post = None
    w.broken.clear()
    b.tick(2)
    assert b.owned() == b.state.target("BTC") == D(".00032")  # 16% of $100, each half cut once


@pytest.mark.parametrize("offset, allowed", [(-7000, False), (-5000, True), (5000, True), (7000, False)])
def test_f02_both_clocks_limit_the_age_of_the_account(pair, offset, allowed):
    w, b = pair
    w.set(LEADER, "BTC", ".16")
    w.step(60)
    w.data_time[ACCOUNT] = w.now + offset
    b.engine.tick()
    assert bool(w.order_actions()) is allowed


def hourly(w, b, coin="BTC", size=".398"):
    """Hold a position and stop ten seconds before the full hour. Return that hour."""
    w.set(LEADER, coin, size)
    b.tick(3)
    w.step(3590 - w.now % HOUR / 1000)
    b.engine.tick()
    return w.now + 10_000


def test_f03_an_unpaid_hour_is_not_forgotten_when_the_next_one_begins(pair):
    w, b = pair
    hour = hourly(w, b)
    w.funding_rates["BTC"] = [{"time": hour + i * HOUR + 40, "fundingRate": "0.0001"} for i in range(3)]
    b.tick()
    w.step(3600)
    w.pay_funding("BTC", "-0.02", b.owned(), hour + HOUR + 40)  # only the second hour is listed
    b.tick()
    w.set(LEADER, "ETH", "4")
    b.tick()
    assert not b.journal.complete and not b.owned("ETH")
    w.pay_funding("BTC", "-0.02", b.owned(), hour + 40)
    b.tick()
    assert b.journal.complete and b.owned("ETH") and b.state.totals()[2] == D("-0.04")


def test_f03_a_position_opened_after_the_payment_does_not_wait_for_one(pair):
    w, b = pair
    w.step(3590 - w.now % HOUR / 1000)
    b.engine.tick()
    w.funding_rates["BTC"] = [{"time": w.now + 10_040, "fundingRate": "0.01"}]
    w.set(LEADER, "BTC", ".16")
    b.tick()
    w.set(LEADER, "ETH", "4")
    b.tick()
    assert b.owned() and b.owned("ETH") and b.journal.complete


def test_f03_a_late_fill_corrects_the_booked_share(pair):
    w, b = pair
    state_, hour = b.state, w.now // HOUR * HOUR
    state_.book_funding("x", "BTC", hour + 40, D(0))
    state_.put("funding_hour", hour)
    b.own("BTC", ".001")  # after the window: nothing to correct
    assert state_.get("funding_hour") == str(hour)
    state_.book_fill("late", "BTC", hour - 500, D(50000), D(".001"), D(".001"), D(0), D(".002"))
    assert state_.get("funding_hour") == str(hour - HOUR)
    state_.book_funding("x", "BTC", hour + 40, D("-0.12"))
    state_.book_funding("x", "BTC", hour + 40, D("-0.12"))
    assert state_.totals()[2] == D("-0.12")


def live_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(render_config(AGENT, ACCOUNT, (LEADER,), (), "mainnet").replace('"dry-run"', '"live"', 1))
    path.chmod(0o600)
    return path


def test_f04_positions_found_at_the_first_start_need_a_confirmation_once(tmp_path):
    w = World()
    w.set(ACCOUNT, "SOL", 4)
    b = Bot(w, tmp_path, live=True)
    b.tick()
    w.set(LEADER, "BTC", ".16")
    b.tick()
    assert b.state.halt_reason() == "lost_history" and not w.order_actions()
    b.state.put("lost_open", "")  # what resume --accept-lost-history does
    b.state.clear_halt()
    b.restart()
    w.step(86400)
    b.tick(2)
    assert b.state.halt_reason() is None and b.journal.complete
    w.set(LEADER, "ETH", 4)
    b.tick()
    assert b.owned("ETH") and w.positions[ACCOUNT]["SOL"] == 4


def test_f04_an_empty_account_starts_at_once(pair):
    w, b = pair
    w.set(LEADER, "BTC", ".16")
    b.tick()
    assert b.owned() and b.state.halt_reason() is None


@pytest.mark.parametrize("outage", [False, True])
def test_f05_nothing_is_signed_after_the_known_end_of_the_approval(pair, outage):
    w, b = pair
    end = w.now + 60_000
    w.agents[0]["validUntil"] = end
    b.engine.approvals = lambda: check_approvals(b.config, b.info, w.now, live=True)
    w.set(LEADER, "BTC", ".16")
    b.tick()
    assert b.owned() and b.executor.valid_until_ms == end
    if outage:
        w.broken.add("extraAgents")
        b.engine._approve_at = float("-inf")
    w.step(60)
    signed = len(w.sent)
    with pytest.raises(ApiError, match="signing is off"):
        b.executor._exchange({"type": "cancelByCloid", "cancels": []})
    w.set(LEADER, "BTC", 0)
    b.tick(2)
    started = w.now
    assert flatten(b.engine) == {"BTC": b.owned()} and w.now - started < 10_000
    assert len(w.sent) == signed
    with pytest.raises(LiveRefused, match="retired"):  # known even without the network
        check_approvals(b.config, b.info, w.now, live=True)


def test_f05_an_executor_without_a_known_approval_signs_nothing(pair):
    w, b = pair
    b.executor.valid_until_ms = 0
    w.set(LEADER, "BTC", ".16")
    b.tick()
    assert w.sent == []


@pytest.mark.parametrize("lost", ["lost", "lost_open"])
def test_f07_cleanup_is_never_confirmed_on_a_partial_history(tmp_path, monkeypatch, capsys, lost):
    path = live_config(tmp_path)
    db = cli.open_state(load_config(path), True)
    db.put(lost, 1)
    db.close()
    w = World()
    b = Bot(w, tmp_path, live=True)

    def build(config, db, live, exits_only=False):
        b.engine.state = b.executor.state = b.gate.state = b.journal.state = db
        db.clock_ms = w.clock
        return b.engine

    monkeypatch.setattr(cli, "build", build)
    for command in (["kill"], ["flatten", "--confirm"]):
        assert cli.main([*command, "--config", str(path)]) == 1
        result = capsys.readouterr()
        assert "history" in result.err and "Confirmed" not in result.out and "are closed" not in result.out


def test_f03_funding_is_due_for_whatever_was_held_in_the_first_second(pair):
    w, b = pair
    hour = w.now // HOUR * HOUR

    def fill(coin, at, change, after):
        b.state.book_fill(f"{coin}{at}", coin, hour + at, D(100), D(change), D(change), D(0), D(after))

    fill("SOL", -5000, 1, 1)
    fill("SOL", 20, -1, 0)  # closed just after the hour
    fill("ETH", 500, 2, 2)  # opened within the second
    fill("ETH", 600, -2, 0)
    fill("BTC", 1500, 1, 1)  # opened later
    assert b.state.funding_due(hour) == {"SOL": 100, "ETH": 200}


def test_f04_accepting_before_the_first_run_is_enough(tmp_path):
    w = World()
    w.set(ACCOUNT, "SOL", 4)
    b = Bot(w, tmp_path, live=True)
    b.state.lose_history()  # what resume --accept-lost-history does on a new database
    b.state.put("lost_open", "")
    b.tick()
    assert b.state.halt_reason() is None and not b.state.get("lost_open") and not b.journal.complete
