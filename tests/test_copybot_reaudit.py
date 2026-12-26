"""The adversarial cases of the second safety audit (R01 to R12), unchanged, plus checks of each fix. Fakes only."""

import json
import logging
from decimal import Decimal as D

import pytest

from copybot_fakes import ACCOUNT, AGENT, AGENT_KEY, LEADER, LEADER2, Bot, World
from hypertape_copy import cli, state
from hypertape_copy.api import WeightBudget
from hypertape_copy.config import ConfigError, load_config, parse_config, render_config, with_agent
from hypertape_copy.engine import Halted, flatten
from hypertape_copy.preflight import check_approvals
from hypertape_copy.state import CLOID_PREFIX


@pytest.fixture
def pair(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True)
    b.tick()
    return w, b


def open_btc(w, b, amt=".16"):
    w.set(LEADER, "BTC", amt)
    b.tick()


def test_follower_mode(pair):
    w, b = pair
    w.modes[ACCOUNT] = "unifiedAccount"
    w.spot[ACCOUNT] = D(100)
    open_btc(w, b)
    print("Cached plan, sent", b.state.target("BTC"), len(w.order_actions()))
    b.tick(2)
    print("Actual follower", b.engine._own.equity_low, b.owned())
    assert b.owned() == 0, "0.00016 BTC costs $8, too small"


def test_follower_mode_realistic_reverse(tmp_path):
    w = World()
    w.modes[ACCOUNT] = "unifiedAccount"
    w.spot[ACCOUNT] = D(2000)
    b = Bot(w, tmp_path, live=True)
    b.tick()
    w.modes[ACCOUNT] = "disabled"
    w.equity[ACCOUNT] = D(200)
    w.spot[ACCOUNT] = D(1800)
    open_btc(w, b)
    b.tick(3)
    print("Standard follower", b.engine._own.equity_low, b.owned())
    assert b.owned() == D(".00032")


@pytest.mark.parametrize("manual_flatten", [False, True])
def test_same_size_replacement_lag(pair, manual_flatten):
    w, b = pair
    open_btc(w, b)
    w.step(10)
    w.set(ACCOUNT, "BTC", 0)
    w.step(1)
    w.mids["BTC"] = D(51000)
    w.set(ACCOUNT, "BTC", ".00160")
    w.step(1)
    w.set(LEADER, "BTC", 0)
    orig = w.info_userFillsByTime

    def lag(user, body):
        return orig(user, body)[:1] if len(w.order_actions()) == 1 else orig(user, body)

    w.info_userFillsByTime = lag
    if manual_flatten:
        flatten(b.engine, attempts=2)
    else:
        b.tick()
    print("manual residual, orders", w.positions[ACCOUNT], len(w.order_actions()))
    assert w.positions[ACCOUNT].get("BTC") == D(".00160")


def test_preflight_slow(pair):
    w, b = pair
    w.data_time[LEADER] = w.now

    def slow(body):
        if body.get("type") == "frontendOpenOrders":
            w.step(8)

    w.on_post = slow
    w.set(LEADER, "BTC", ".16")
    b.tick(seconds=55)
    print("leader age at dispatch", w.now - w.data_time[LEADER], len(w.order_actions()))
    assert not w.order_actions()


@pytest.mark.parametrize("outage", [False, True])
def test_hourly_funding(pair, outage):
    w, b = pair
    open_btc(w, b, ".398")
    b.tick(2)
    w.step(3590 - (w.now % 3600000) / 1000)
    b.engine.tick()
    assert w.now % 3600000 == 3590000
    w.step(10)
    w.mids["BTC"] = D(37500)
    w.pay_funding("BTC", "-0.50", b.owned())
    if outage:
        w.broken.add("userFunding")
        w.step(595)
        b.engine.tick()
    w.set(LEADER, "ETH", "4")
    b.tick()
    print(
        "daily loss, funding charged, new ETH, complete",
        b.state.daily_pnl(),
        b.state.totals()[2],
        b.owned("ETH"),
        b.journal.complete,
    )
    assert b.owned("ETH") == 0


def test_rotate_bad_path(tmp_path):
    path = tmp_path / "config.toml"
    key = tmp_path / "unrelated.key"
    key.write_text("fixture only")
    key.chmod(0o600)
    text = render_config(AGENT, ACCOUNT, (LEADER,), (), "mainnet").replace("agent.key", "unrelated.key")
    path.write_text(text)
    path.chmod(0o600)
    args = cli.parser().parse_args(["init", "--config", str(path), "--rotate-agent"])
    try:
        cli.cmd_init(args)
    except ValueError:
        pass
    assert key.read_text().startswith("fixture only")


def test_retired_signer_exit(pair):
    w, b = pair

    def approval():
        return check_approvals(b.config, b.info, w.now, live=True)

    b.engine.approvals = approval
    open_btc(w, b)
    w.agents[0]["validUntil"] += 1000
    b.engine._approve_at = float("-inf")
    w.set(LEADER, "BTC", 0)
    b.tick()
    print("Retired signer exit", len(w.order_actions()))
    assert len(w.order_actions()) == 1


@pytest.mark.parametrize("bad_status", ["unrecognizedStatus", "filled"])
def test_nonterminal_order_status(pair, bad_status):
    w, b = pair

    def capture(body):
        if body.get("action", {}).get("type") == "order":
            w.frozen_account = w.info_clearinghouseState(ACCOUNT, {})

    w.on_post = capture
    w.fail, w.hide_fills = "after", True
    w.broken.add("orderStatus")
    open_btc(w, b)
    w.on_post = w.fail = None
    w.broken.clear()
    record = next(iter(w.orders.values()))
    record["status"] = bad_status
    record["order"]["sz"] = record["order"]["origSz"]
    b.tick(seconds=3)
    print("unknown status, orders, actual", len(w.order_actions()), w.positions[ACCOUNT])
    assert len(w.order_actions()) == 1


def test_cancel_foreign_prefix(pair):
    w, b = pair
    w.open_orders = [{"coin": "BTC", "cloid": CLOID_PREFIX + "a" * 24}]
    b.engine.recheck = True
    b.tick()
    assert len(w.open_orders) == 1


def test_fresh_restart_reset(pair, tmp_path):
    w, b = pair
    open_btc(w, b, ".398")
    b.tick(2)
    w.step(9 * 3600)
    w.midnight["BTC"] = D(65000)
    b.state.close()
    (tmp_path / "bot.sqlite").rename(tmp_path / "backup.sqlite")
    b.start()
    b.tick()
    w.set(LEADER, "ETH", 4)
    b.tick()
    print("fresh db, PnL", b.state.daily_pnl(), b.owned("ETH"))
    assert b.owned("ETH") == 0


def test_preflight_slow_leverage(pair):
    w, b = pair
    w.equity[ACCOUNT] = D(100)
    w.leverage["SOL"] = 10
    w.set(ACCOUNT, "SOL", 4)

    def slow(body):
        if body.get("type") == "frontendOpenOrders":
            w.step(8)
            w.set(ACCOUNT, "SOL", "5.9")

    w.on_post = slow
    open_btc(w, b, "2")
    gross = sum(abs(pos * w.mids[coin]) for coin, pos in w.positions[ACCOUNT].items())
    print("gross, halt", gross, b.state.halt_reason())
    assert gross <= 300


def test_closing_uses_reserved_budget(pair):
    w, b = pair
    open_btc(w, b)
    b.info.budget = WeightBudget(clock=lambda: w.now / 1000)
    b.info.budget.charge(750)
    w.set(LEADER, "BTC", 0)
    b.tick()
    print("BTC still held, weight", b.owned(), b.info.budget.used())
    assert b.owned() == 0


def test_leader_mode_change_exit(tmp_path):
    w = World()
    w.spot[LEADER] = D(100_000)
    w.modes[LEADER] = "unifiedAccount"
    b = Bot(w, tmp_path, live=True)
    b.tick()
    open_btc(w, b)
    assert b.owned() == D(".00160")
    w.equity[LEADER] = D(0)
    w.set(LEADER, "BTC", 0)
    w.modes[LEADER] = "disabled"
    b.tick()
    print("held after zero-equity mode change", b.owned())
    assert b.owned() == D(".00160")


def test_rotation_preserves_key_on_config_error(tmp_path):
    path = tmp_path / "config.toml"
    key = tmp_path / "agent.key"
    key.write_text(AGENT_KEY)
    key.chmod(0o600)
    text = render_config(AGENT, ACCOUNT, (LEADER,), (), "mainnet").replace("agent_address =", '"agent_address" =')
    path.write_text(text)
    path.chmod(0o600)
    assert load_config(path).agent_address == AGENT
    args = cli.parser().parse_args(["init", "--config", str(path), "--rotate-agent"])
    try:
        cli.cmd_init(args)
    except ConfigError:
        preserved = key.read_text().strip() == AGENT_KEY
        assert preserved, "failed config update destroyed the previously working agent key"


# More cases for each fix. Everything above is the auditor's.

DAY = 86_400_000
HOUR = 3_600_000


def test_r01_an_unconfirmed_equity_delays_growth_but_not_exits(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    b.tick()
    w.set(LEADER, "BTC", ".32")
    w.set(LEADER2, "ETH", "-4")
    b.tick()
    assert b.owned() == D(".0016") and b.owned("ETH") == D("-.02")
    healthy = w.info_userAbstraction
    w.info_userAbstraction = lambda user, body: {} if user == ACCOUNT else healthy(user, body)
    w.set(LEADER, "BTC", 0)
    w.set(LEADER, "SOL", 320)  # growth
    w.set(LEADER2, "ETH", 4)  # a flip: its old side closes, its new side waits
    b.tick()
    assert b.owned() == b.owned("ETH") == b.owned("SOL") == 0 and b.state.target("SOL") == 0
    w.info_userAbstraction = healthy
    b.tick(5)
    assert b.owned("SOL") == D("1.6") and b.owned("ETH") == D(".02")


def test_r01_a_mode_change_cannot_shrink_a_copy(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True)
    b.tick()
    open_btc(w, b)
    w.modes[LEADER] = "unifiedAccount"
    w.spot[LEADER] = D(100_000)
    kinds = []
    w.on_post = lambda body: kinds.append((body.get("type"), body.get("user")))
    w.set(LEADER, "BTC", ".08")
    b.tick()
    assert ("userAbstraction", LEADER) in kinds and b.owned() == D(".0016")
    b.tick()
    assert b.owned() == D(".0008")


@pytest.mark.parametrize("slow", ["updateLeverage", "clearinghouseState"])
def test_r02_nothing_is_sent_on_data_that_aged_while_waiting(pair, slow):
    """A slow leverage change leads to a new plan. A slow account read stops the order."""
    w, b = pair
    seen = []

    def crawl(body):
        kind = body.get("type") or body["action"]["type"]
        if kind == "order":
            seen.append(w.now - w.read_at)
        if kind == "allMids":
            w.read_at = w.now
        if kind == slow and body.get("user") != LEADER:
            w.step(7)

    w.on_post = crawl
    w.set(LEADER, "BTC", ".16")
    b.tick()
    assert len(seen) == (1 if slow == "updateLeverage" else 0) and all(age <= 6000 for age in seen)


def test_r02_the_age_is_checked_again_right_before_the_request(pair, monkeypatch):
    w, b = pair
    create = b.state.create_intent

    def slow_disk(*args):
        intent = create(*args)
        w.step(7)
        return intent

    monkeypatch.setattr(b.state, "create_intent", slow_disk)
    open_btc(w, b)
    assert not w.order_actions() and not b.state.pending()


def test_r02_a_view_without_a_time_is_refused(pair):
    w, b = pair
    from hypertape_copy.risk import RiskRejected, View

    with pytest.raises(RiskRejected, match="too old"):
        b.gate.check_fresh(View(D(1000), D(0), w.mids))


def test_r03_the_entry_price_follows_the_real_fills(pair):
    w, b = pair
    open_btc(w, b)
    for step, (price, size) in enumerate(
        [("51237.4", ".25"), ("49871.3", ".31"), ("50555.5", ".2"), ("52001.7", ".33")]
    ):
        w.mids["BTC"] = D(price)
        w.set(LEADER, "BTC", size)
        b.tick(2, seconds=40)
        assert not b.journal.frozen, step
        assert abs(b.state.account_entries()["BTC"] - w.entries["BTC"]) < 1
    assert b.owned() == w.positions[ACCOUNT]["BTC"] and b.owned() > D(".003")


def test_r03_the_bot_trades_again_once_the_history_explains_the_position(pair):
    w, b = pair
    open_btc(w, b)
    w.set(ACCOUNT, "BTC", 0)
    w.mids["BTC"] = D(51000)
    w.set(ACCOUNT, "BTC", ".0016")
    fills, w.info_userFillsByTime = w.info_userFillsByTime, lambda user, body: w.fills[:1]
    b.tick()
    assert b.journal.frozen == {"BTC"} and not b.journal.complete
    w.info_userFillsByTime = fills
    b.tick()
    assert not b.journal.frozen and b.owned() == 0 and w.positions[ACCOUNT]["BTC"] == D(".0016")


def to_full_hour(w, b):
    w.step(3590 - (w.now % HOUR) / 1000)
    b.engine.tick()


@pytest.mark.parametrize("rate, waits", [("0.0001", True), ("0.0000125", True), ("0.000000001", False), (None, True)])
def test_r04_a_missing_payment_counts_only_if_it_is_worth_something(pair, rate, waits):
    w, b = pair
    open_btc(w, b, ".398")  # about $199
    b.tick(2)
    to_full_hour(w, b)
    hour = w.now // HOUR * HOUR + HOUR
    w.funding_rates["BTC"] = [{"time": hour + 40, "fundingRate": rate}] if rate else []
    w.set(LEADER, "ETH", "4")
    b.tick()
    assert (b.owned("ETH") == 0) is waits and b.journal.complete is not waits
    w.set(LEADER, "BTC", 0)
    b.tick()
    assert b.owned() == 0  # exits never wait for it
    w.pay_funding("BTC", "-0.02", ".00398", hour + 40)
    b.tick(seconds=15 if waits else 610)  # the regular read books what did not matter at once
    assert b.owned("ETH") == D(".04") and b.state.totals()[2] == D("-0.02")


def test_r04_entries_wait_for_the_first_seconds_of_the_hour(pair):
    w, b = pair
    open_btc(w, b)
    to_full_hour(w, b)
    w.set(LEADER, "ETH", "4")
    w.step(12)
    b.engine.tick()
    assert b.owned("ETH") == 0 and b.journal.broken == set()
    b.tick()
    assert b.owned("ETH") == D(".04")


def test_r04_a_dry_run_waits_for_the_public_rate(tmp_path):
    w = World()
    b = Bot(w, tmp_path)
    b.tick()
    open_btc(w, b)
    to_full_hour(w, b)
    w.funding_rates["BTC"] = []
    w.set(LEADER, "ETH", "4")
    b.tick()
    assert b.owned("ETH") == 0
    w.funding_rates["BTC"] = [{"time": w.now // HOUR * HOUR + 40, "fundingRate": "0.0001"}]
    b.tick()
    assert b.owned("ETH") != 0 and b.state.totals()[2] < 0


@pytest.mark.parametrize("loss", ["database", "everything", "rollback"])
@pytest.mark.parametrize("days", [0, 3])
def test_r05_any_loss_of_history_stops_entries_until_it_is_accepted(pair, tmp_path, loss, days):
    w, b = pair
    copy = tmp_path / "copy.sqlite"
    b.state.db.execute(f"VACUUM INTO '{copy}'")
    open_btc(w, b)
    b.state.close()
    path = tmp_path / "bot.sqlite"
    path.rename(tmp_path / "moved.sqlite")
    if loss == "everything":
        (state.DATA_DIR / "checkpoints").rename(tmp_path / "moved-checkpoints")
    if loss == "rollback":
        copy.rename(path)
    w.step(days * 86400)
    b.start()
    w.set(LEADER, "BTC", 0)
    w.set(LEADER, "ETH", "4")
    b.tick(3)
    assert b.state.halt_reason() == "lost_history" and len(w.order_actions()) == 1
    assert w.positions[ACCOUNT]["BTC"] == D(".0016")  # unknown, so never touched
    b.restart()  # neither a restart nor the next day clears it
    w.step(86400)
    b.tick(2)
    assert b.state.get("lost_open") and not b.journal.complete and len(w.order_actions()) == 1


def test_r05_a_normal_restart_keeps_trading(pair):
    w, b = pair
    open_btc(w, b)
    b.restart()
    w.step(60)
    b.tick()
    w.set(LEADER, "ETH", "4")
    b.tick()
    assert b.state.halt_reason() is None and b.owned("ETH") == D(".04")


def test_r05_a_crash_before_the_checkpoint_is_not_a_loss(pair, monkeypatch):
    w, b = pair
    monkeypatch.setattr(b.state, "_write_checkpoint", lambda: None)
    open_btc(w, b)
    b.restart()
    b.tick()
    assert b.state.halt_reason() is None and b.owned() == D(".0016")


def test_r05_resume_needs_the_explicit_flag(tmp_path, capsys):
    path = tmp_path / "config.toml"
    path.write_text(render_config(AGENT, ACCOUNT, (LEADER,), (), "mainnet").replace('"dry-run"', '"live"', 1))
    path.chmod(0o600)
    db = cli.open_state(load_config(path), True)
    db.lose_history()
    db.halt("lost_history", "gone")
    db.close()
    assert cli.main(["resume", "--config", str(path)]) == 1
    assert "--accept-lost-history" in capsys.readouterr().err
    assert cli.main(["resume", "--accept-lost-history", "--config", str(path)]) == 0
    db = cli.open_state(load_config(path), True)
    assert db.halt_reason() is None and not db.get("lost_open") and db.history_lost_today()


@pytest.mark.parametrize(
    "status, left, result",
    [
        ("filled", "0", "done"), ("filled", ".0006", "done"), ("filled", ".0016", "halt"), ("filled", "-.0001", "halt"),
        ("canceled", ".0016", "done"), ("marginCanceled", ".0006", "done"), ("scheduledCancel", "0", "done"),
        ("iocCancelRejected", ".0016", "done"), ("tickRejected", ".0006", "halt"), ("canceled", ".0017", "halt"),
        ("open", ".0016", "wait"), ("triggered", ".0016", "wait"), ("Filled", "0", "halt"), ("", "0", "halt"),
        ("somethingRejected", ".0016", "halt"), ("somethingCanceled", ".0016", "halt"),
    ],
)  # fmt: skip
def test_r06_only_documented_and_consistent_statuses_settle_an_order(pair, status, left, result):
    w, b = pair
    intent = b.state.create_intent("BTC", True, D(".0016"), D(50000), False, 1000)
    row = {
        "coin": "BTC", "origSz": "0.0016", "sz": left, "cloid": intent.cloid, "side": "B", "timestamp": w.now,
    }  # fmt: skip
    w.orders[intent.cloid] = {"order": row, "status": status}
    b.executor._look_up(intent, b.engine._own, b.journal)
    expected = b.state.intent(intent.cloid).expected
    assert expected == (D(".0016") - D(left) if result == "done" else None)
    assert (b.state.halt_reason() == "contradiction") is (result == "halt") and "BTC" in b.state.pending()


@pytest.mark.parametrize("answer", [{}, {"status": "error"}, {"order": {"status": "filled"}}])
def test_r06_an_unexpected_envelope_settles_nothing(pair, answer):
    w, b = pair
    intent = b.state.create_intent("BTC", True, D(".0016"), D(50000), False, 1000)
    w.info_orderStatus = lambda user, body: answer
    b.tick(3)
    assert b.state.intent(intent.cloid).expected is None and "BTC" in b.state.pending()


@pytest.mark.parametrize(
    "old, new",
    [
        ("agent_address =", "'agent_address'   ="), ('agent_key_file = "agent.key"', "agent_key_file = '../agent.key'"),
        ('agent_key_file = "agent.key"', ""), ("[limits]", "[limits]\nmax_order_usd = 7 #"),
    ],
)  # fmt: skip
def test_r07_only_the_agent_changes_in_the_config(tmp_path, old, new):
    text = render_config(AGENT, ACCOUNT, (LEADER,), (LEADER2,), "testnet").replace(old, new)
    text = text.replace("max_order_usd = 100\n", "") if "= 7" in new else text
    path = tmp_path / "config.toml"
    before = parse_config(text, path)
    after = parse_config(with_agent(text, path, LEADER2.replace("c", "d"), tmp_path / "agent-1.key"), path)
    assert after.agent_key_file == tmp_path / "agent-1.key" and after.agent_address == LEADER2.replace("c", "d")
    assert (after.limits, after.leaders, after.network) == (before.limits, before.leaders, before.network)


def test_r07_a_config_that_cannot_be_edited_safely_stays_as_it_is(tmp_path, capsys):
    path, key = tmp_path / "config.toml", tmp_path / "agent.key"
    key.write_text(AGENT_KEY)
    text = render_config(AGENT, ACCOUNT, (LEADER,), (), "mainnet").replace("agent_address", '"agent\\u005faddress"')
    path.write_text(text)
    assert load_config(path).agent_address == AGENT
    assert cli.main(["init", "--rotate-agent", "--config", str(path)]) == 1
    assert "Nothing was changed" in capsys.readouterr().err
    assert path.read_text() == text and key.read_text() == AGENT_KEY and not list(tmp_path.glob("agent-*"))
    assert not (state.DATA_DIR / "signers.json").exists()  # the old agent still works


def test_r07_a_failed_write_keeps_the_old_agent_working(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    text = render_config(AGENT, ACCOUNT, (LEADER,), (), "mainnet")
    path.write_text(text)
    write = cli.write_private

    def full_disk(target, *args, **kwargs):
        if target == path:
            raise OSError("no space left")
        write(target, *args, **kwargs)

    monkeypatch.setattr(cli, "write_private", full_disk)
    with pytest.raises(OSError):
        cli.main(["init", "--rotate-agent", "--config", str(path)])
    assert path.read_text() == text and not (state.DATA_DIR / "signers.json").exists()


@pytest.mark.parametrize("end", ["removed", "expired", "approved again"])
def test_r08_an_agent_whose_approval_ended_signs_nothing(pair, caplog, end):
    w, b = pair
    b.engine.approvals = lambda: check_approvals(b.config, b.info, w.now, live=True)
    open_btc(w, b)
    if end == "removed":
        w.agents = []
    else:
        w.agents[0]["validUntil"] = w.now - 1 if end == "expired" else w.agents[0]["validUntil"] + DAY
    b.engine._approve_at = float("-inf")
    signed = len(w.sent)
    w.set(LEADER, "BTC", 0)
    w.set(LEADER, "ETH", 4)
    with caplog.at_level(logging.CRITICAL):
        b.tick(3)
    assert len(w.sent) == signed and "by hand" in caplog.text
    assert flatten(b.engine, attempts=2) == {"BTC": D(".0016")} and len(w.sent) == signed
    # The exit was not forgotten: a bot with a new agent makes it.
    b.approvals = None
    b.restart()
    b.tick()
    assert b.owned() == 0 and b.owned("ETH") == 0


def test_r09_an_unknown_bot_order_is_reported_and_blocks_only_its_coin(pair, caplog):
    w, b = pair
    foreign = {"coin": "BTC", "cloid": CLOID_PREFIX + "a" * 24}
    w.open_orders = [foreign]
    b.engine.recheck = True
    w.set(LEADER, "BTC", ".16")
    w.set(LEADER, "ETH", "4")
    b.tick(2)
    assert "not in this bot's records" in caplog.text and b.owned() == 0 and b.owned("ETH") == D(".04")
    state.kill_file().write_text("now")
    started = w.now
    with pytest.raises(Halted) as error:
        b.tick(seconds=0)
    assert not error.value.clean and "cancel them yourself" in str(error.value) and w.now == started
    assert w.open_orders == [foreign] and "cancelByCloid" not in json.dumps(w.sent)


def test_r09_the_same_id_in_another_coin_is_not_ours(pair):
    w, b = pair
    open_btc(w, b)
    w.open_orders = [{"coin": "ETH", "cloid": next(iter(w.orders))}]
    assert b.executor.cancel_open(b.engine.assets) == (0, ["ETH"]) and len(w.open_orders) == 1


def test_r10_open_positions_come_before_other_leaders(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    b.tick()
    w.set(LEADER2, "BTC", ".32")
    b.tick()
    assert b.owned() == D(".0016")
    b.info.budget = WeightBudget(clock=lambda: w.now / 1000)
    b.info.budget.charge(745)
    w.set(LEADER2, "BTC", 0)
    w.set(LEADER, "ETH", 4)
    b.tick()
    assert b.owned() == 0 and b.owned("ETH") == 0 and b.info.budget.used() <= 900
    w.step(61)
    b.tick()
    assert b.owned("ETH") != 0


def test_r10_a_new_entry_cannot_use_the_reserve(pair):
    w, b = pair
    open_btc(w, b)
    b.info.budget = WeightBudget(clock=lambda: w.now / 1000)
    b.info.budget.charge(745)
    w.set(LEADER, "ETH", 4)
    b.tick()
    assert b.owned("ETH") == 0
    w.set(LEADER, "BTC", 0)
    b.tick()
    assert b.owned() == 0


def test_r10_the_kill_switch_may_use_everything(pair):
    w, b = pair
    open_btc(w, b)
    b.info.budget = WeightBudget(clock=lambda: w.now / 1000)
    b.info.budget.charge(960)
    w.open_orders = [{"coin": "BTC", "cloid": next(iter(w.orders))}]
    with pytest.raises(Halted) as error:
        b.engine.shut_down(attempts=1)
    assert not error.value.clean or w.open_orders == []
    assert w.sent[-1]["action"]["type"] == "cancelByCloid" and w.open_orders == []


def test_r05_a_lost_unresolved_order_is_noticed_without_any_fill(pair, tmp_path):
    w, b = pair
    w.fail = "before"  # it may or may not have arrived, and nothing is listed
    open_btc(w, b)
    assert b.state.pending() and not w.fills
    b.state.close()
    (tmp_path / "bot.sqlite").rename(tmp_path / "moved.sqlite")
    b.start()
    b.tick()
    assert b.state.halt_reason() == "lost_history" and not b.journal.complete


def test_r06_a_valid_order_in_a_wrong_envelope_settles_nothing(pair):
    w, b = pair
    intent = b.state.create_intent("BTC", True, D(".0016"), D(50000), False, 1000)
    row = {"coin": "BTC", "origSz": ".0016", "sz": "0", "cloid": intent.cloid, "side": "B", "timestamp": w.now}
    w.info_orderStatus = lambda user, body: {"status": "stale", "order": {"order": row, "status": "filled"}}
    b.tick()
    assert b.state.intent(intent.cloid).expected is None
