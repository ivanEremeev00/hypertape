"""Focused offline checks for a75464a. Synthetic exchange, temporary state only."""

import random
import sqlite3
from dataclasses import replace
from decimal import Decimal as D

import pytest

from copybot_fakes import ACCOUNT, LEADER, LEADER2, Bot, World
from hypertape_copy import state
from hypertape_copy.api import ApiError


@pytest.mark.parametrize("exit_leader", [LEADER, LEADER2], ids=["first_exits", "second_exits"])
@pytest.mark.parametrize("drop", [False, True], ids=["unchanged", "equity_halves"])
def test_two_leaders_equity(tmp_path, exit_leader, drop):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    b.tick()
    w.set(LEADER, "BTC", ".32")
    b.tick()
    first = D(".0016")
    assert b.owned() == first

    def changed_balance(body):
        if body.get("type") == "frontendOpenOrders":
            w.step(8)
            if drop:
                w.equity[ACCOUNT] = D(500)

    w.on_post = changed_balance
    w.set(LEADER2, "BTC", ".32")
    b.tick()
    w.on_post = None
    second = first / 2 if drop else first
    assert b.owned() == first + second
    print("first & second leader targets after second buy", [row.target for row in b.state.contributors("BTC")])
    w.set(exit_leader, "BTC", 0)
    b.tick()
    wanted = first if exit_leader == LEADER2 else second
    print("exposure expected, actual", wanted * w.mids["BTC"], b.owned() * w.mids["BTC"])
    assert b.owned() == wanted


def test_interrupted_first_start(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True)
    b.tick()
    w.set(LEADER, "BTC", ".398")
    b.tick(3)
    assert b.owned() == D(".00398")
    b.state.close()
    (tmp_path / "bot.sqlite").rename(tmp_path / "backup.sqlite")
    (state.DATA_DIR / "checkpoints").rename(tmp_path / "old-checkpoints")
    w.step(31 * 86400)
    w.midnight["BTC"] = D(65000)
    b.start()
    # Connection-local, removed on restart. SQLite itself aborts just the lost-history transaction.
    b.state.db.execute("""CREATE TEMP TRIGGER fail_once BEFORE INSERT ON meta
        WHEN NEW.key = 'lost_open' BEGIN SELECT RAISE(ABORT, 'interrupted write'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted write"):
        b.tick()
    print("after interrupted startup", b.state.get("epoch_ms"), b.state.get("lost_open"))
    b.restart()
    b.tick()
    w.set(LEADER, "ETH", 4)
    b.tick()
    print("halt, pnl, new ETH", b.state.halt_reason(), b.state.daily_pnl(), b.owned("ETH"))
    assert not b.owned("ETH")


@pytest.mark.parametrize("delay", [1, 0], ids=["separate_ms", "same_ms"])
def test_funding_and_close(tmp_path, delay):
    w = World()
    b = Bot(w, tmp_path, live=True)
    b.tick()
    w.set(LEADER, "BTC", ".398")
    b.tick(3)
    assert b.owned() == D(".00398")
    w.step(3590 - w.now % state.HOUR_MS / 1000)
    b.engine.tick()
    hour = w.now + 10000
    w.now = hour - 300
    w.mids["BTC"] = D(37550)

    def pay_during_close(body):
        if body.get("action", {}).get("type") == "order":
            # Request sent 300 ms before the boundary. Payment occurs before the IOC fill.
            w.now = hour + 40
            rate = D(".50") / (w.mids["BTC"] * b.owned())
            w.pay_funding("BTC", "-0.50", b.owned(), w.now)
            w.funding_rates["BTC"] = [{"time": w.now, "fundingRate": str(rate)}]
            w.funding[-1]["delta"]["fundingRate"] = str(rate)
            w.now += delay

    w.on_post = pay_during_close
    w.set(LEADER, "BTC", 0)
    b.engine.tick()
    w.on_post = None
    assert not b.owned()
    assert w.fills[-1]["time"] == hour + 40 + delay
    w.set(LEADER, "ETH", "4")
    b.tick()
    print("booked funding, complete, new ETH", b.state.totals()[2], b.journal.complete, b.owned("ETH"))
    assert not b.owned("ETH")


@pytest.mark.parametrize("timing", ["before_read", "during_read"])
def test_direction_after_resizing(tmp_path, timing):
    w = World()
    third = "0x" + "dd" * 20
    w.positions[third] = {}
    w.equity[third] = D(100000)
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2, third))
    b.tick()
    w.set(LEADER, "BTC", ".48")
    b.tick()
    assert b.owned() == D(".00160")  # $80

    def withdrawal(body):
        if body.get("type") == "frontendOpenOrders":
            w.equity[ACCOUNT] = D(250)
            w.step(8)

    if timing == "before_read":
        w.equity[ACCOUNT] = D(250)
    w.on_post = withdrawal
    w.set(LEADER2, "BTC", ".48")
    b.tick()
    w.on_post = None
    assert b.owned() == D(".002")  # $80 originally filled and then $20 more
    print("first & second actual targets", [row.target * w.mids["BTC"] for row in b.state.contributors("BTC")])
    w.set(LEADER, "BTC", 0)
    w.set(third, "BTC", "-.84")
    b.tick(2)
    print("signed dollars, target, actual", b.state.target("BTC") * w.mids["BTC"], b.owned() * w.mids["BTC"])
    # Second leader +$20 and third -$35 leave a $15 short.
    assert b.owned() < 0


def test_subcent_funding_near_cap(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True)
    b.tick()
    w.set(LEADER, "BTC", ".398")
    b.tick(3)
    assert b.owned() == D(".00398")
    w.step(3590 - w.now % state.HOUR_MS / 1000)
    b.engine.tick()
    hour = w.now + 10000
    w.now = hour + 40
    w.mids["BTC"] = D(37476)
    rate = D("0.00005")
    payment = -(w.mids["BTC"] * b.owned() * rate).quantize(D(".000001"))
    w.pay_funding("BTC", payment, b.owned(), w.now)
    w.funding_rates["BTC"] = [{"time": w.now, "fundingRate": str(rate)}]
    w.funding[-1]["delta"]["fundingRate"] = str(rate)
    read = w.info_userFunding
    w.info_userFunding = lambda user, body: [] if w.now < hour + 12000 else read(user, body)
    pnl = b.state.value(w.mids)
    assert pnl > -50 and pnl + payment < -50
    w.set(LEADER, "ETH", "4")
    b.tick(seconds=8)
    print("pre-entry net, paid funding, true PnL, new ETH", pnl, payment, pnl + payment, b.owned("ETH"))
    assert not b.owned("ETH")


# Second round of the sign-off


@pytest.mark.parametrize("old_signal", [False, True], ids=["simultaneous", "unfilled"])
@pytest.mark.parametrize("direction", [1, -1], ids=["long_first", "short_first"])
def test_open_growth_uses_its_own_equity(tmp_path, old_signal, direction):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    b.tick()
    w.set(LEADER, "BTC", D(".32") * direction)
    if old_signal:
        w.broken.add("frontendOpenOrders")
        b.tick()
        assert b.state.target("BTC") == D(".00160") * direction
        assert not b.owned() and not w.fills
        w.broken.clear()
    w.equity[ACCOUNT] = D(250)
    w.set(LEADER2, "BTC", D("-.56") * direction)
    b.tick(2)
    # $250 equity / 2 leaders with $100k each. First contributes $20, second opposes with $35.
    expected = D("-.00030") * direction
    print(
        "expected, actual, leader targets USD",
        expected * w.mids["BTC"],
        b.owned() * w.mids["BTC"],
        [r.target * w.mids["BTC"] for r in b.state.contributors("BTC")],
    )
    assert b.owned() == expected


@pytest.mark.parametrize("balance", [1000, 750])
def test_multitick_buy_with_opposing_signal(tmp_path, balance):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    b.tick()
    w.set(LEADER, "BTC", ".96")
    b.tick()
    first = b.owned()
    assert first == D(".00199")
    assert b.state.target("BTC") == D(".0048")
    w.equity[ACCOUNT] = D(balance)
    # Opposing contribution stays at $225. Only the unfilled part of A's $240 can shrink.
    w.set(LEADER2, "BTC", D(-900) / balance)
    b.tick(3)
    target = first + (D(".0048") - first) * balance / 1000 - D(".0045")
    expected = b.engine.assets["BTC"].round_size(abs(target)).copy_sign(target)
    print(
        "expected, actual, leader targets USD",
        expected * w.mids["BTC"],
        b.owned() * w.mids["BTC"],
        [r.target * w.mids["BTC"] for r in b.state.contributors("BTC")],
    )
    assert b.owned() == expected


# Third round of the sign-off


@pytest.mark.parametrize("direction", [1, -1], ids=["long_first", "short_first"])
@pytest.mark.parametrize("peak,add", [(1000, False), (500, True), (1000, True)])
def test_same_leader_addition_at_peak(tmp_path, peak, add, direction):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    w.equity[ACCOUNT] = D(500)
    b.tick()
    w.set(LEADER, "BTC", D("2.12") * direction)
    b.tick()
    first = D(".00199") if direction > 0 else D("-.00200")
    assert b.owned() == first
    assert b.state.target("BTC") == D(".00530") * direction  # $265
    w.equity[ACCOUNT] = D(peak)
    if add:
        w.set(LEADER, "BTC", D("2.1204") * direction)  # $20 of leader growth, $0.05 to $0.10 here
    b.tick()
    assert b.owned() == first * 2
    print(
        "before return to $500",
        [(r.target * w.mids["BTC"], r.additions) for r in b.state.contributors("BTC")],
    )
    w.equity[ACCOUNT] = D(500)
    w.set(LEADER2, "BTC", D("-1.984") * direction)  # $248 the other way
    b.tick(3)
    print(
        "targets, owned USD", [r.target * w.mids["BTC"] for r in b.state.contributors("BTC")], b.owned() * w.mids["BTC"]
    )
    # The original $265 was sized at $500. The extra cannot change more than $0.10, below a lot.
    # A reduction rounds down and may leave an extra lot of the original position.
    assert D(17) <= direction * b.owned() * w.mids["BTC"] <= D("17.5")


# The same root causes from other directions


def two_leaders(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    b.tick()
    w.set(LEADER, "BTC", ".32")
    b.tick()
    assert b.owned() == D(".0016")
    return w, b


def test_a_dropped_addition_belongs_to_nobody(tmp_path):
    w, b = two_leaders(tmp_path)
    w.on_post = lambda body: w.broken.add("frontendOpenOrders")
    w.set(LEADER2, "BTC", ".32")
    b.tick()
    w.on_post = None
    w.broken.clear()
    b.state.halt("test", "stop")
    b.tick()
    assert b.state.target("BTC") == b.owned() == D(".0016")
    b.state.clear_halt()
    w.set(LEADER, "BTC", 0)  # its position was the only one that was copied
    b.tick(2)
    assert b.owned() == 0


@pytest.mark.parametrize("leader, size", [(LEADER, ".64"), (LEADER2, ".32")])
def test_a_hand_close_while_an_addition_is_sized_is_not_bought_back(tmp_path, leader, size):
    w, b = two_leaders(tmp_path)
    refresh, done = b.engine._refresh, []

    def close_by_hand(*args, **kwargs):
        if kwargs.get("entry") and not done:
            done.append(w.set(ACCOUNT, "BTC", 0))
        return refresh(*args, **kwargs)

    b.engine._refresh = close_by_hand
    w.set(leader, "BTC", size)
    b.tick(3)
    assert done and b.owned() == D(".0016")  # the addition alone


def test_less_than_one_lot_is_not_open_growth(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    b.tick()
    w.set(LEADER, "BTC", ".3219")  # .0016095, and one lot is .00001
    b.tick()
    assert b.owned() == D(".0016")
    assert [row.additions for row in b.state.contributors("BTC")] == [()]  # nothing is open, so nothing can be resized
    w.equity[ACCOUNT] = D(500)
    w.set(LEADER2, "BTC", ".32")
    b.tick()
    assert b.owned() == D(".0024")  # sized from 500 once, not cut a second time


@pytest.mark.parametrize("seed", range(20))
def test_leader_parts_always_add_up_to_the_position(tmp_path, seed):
    pick = random.Random(seed)
    db = state.State(tmp_path / "x.sqlite", clock_ms=lambda: 10**12)
    for step in range(60):
        db.share_fills("BTC")
        who = pick.choice("abc")
        row = db.leader_rows().get((who, "BTC"), state.LeaderRow(who, "BTC"))
        target = D(pick.randint(-9, 9))
        db.save_leader_row(replace(row, szi=D(1), target=target, changed_ms=1, additions=((target, D(2)),)))
        before = db.target("BTC")
        action = pick.choice(["fill", "part", "shrink", "scale", "hand"])
        owned = db.owned_size("BTC")
        if action == "shrink":
            size = before * pick.randint(1, 9) / 10
            db.shrink_target("BTC", size)
            assert abs(db.target("BTC") - size) < D("1e-20")
        elif action == "scale":
            old = {r.leader: (r, t, g) for r, t, g in db.share_fills("BTC")}
            db.fit_growth("BTC", D(1))
            for r in db.leader_rows().values():
                was, target, growth = old[r.leader]
                assert abs(r.filled - was.filled) < D("1e-20")
                cut = abs(target) - abs(r.target)
                assert D("-1e-20") < cut < abs(growth) / 2 + D("1e-20")
                if was.additions == ((target, D(2)),):  # a single addition, sized from twice as much
                    assert abs(cut - abs(growth) / 2) < D("1e-20")
        else:
            left = {"fill": before - owned, "part": (before - owned) / 4, "hand": -owned / 2}[action]
            left = left.quantize(D("1e-9"))
            db.book_fill(str(step), "BTC", step, D(1), left, left, D(0), owned + left)
        parts = [r.filled for r, _, _ in db.share_fills("BTC")]
        owned = db.owned_size("BTC")
        assert abs(sum(parts) - owned) < D("1e-9") or not sum(parts)
    db.close()


@pytest.mark.parametrize("key", ["lost_day", "halt", "halt_detail"])
def test_every_write_of_the_first_start_is_all_or_nothing(tmp_path, key):
    w = World()
    w.set(ACCOUNT, "BTC", D(".004"))
    b = Bot(w, tmp_path, live=True)
    b.state.db.execute(f"""CREATE TEMP TRIGGER fail_once BEFORE INSERT ON meta
        WHEN NEW.key = '{key}' BEGIN SELECT RAISE(ABORT, 'interrupted write'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        b.tick()
    assert b.state.get("epoch_ms") is None and not b.state.get("lost_open")
    b.restart()
    b.tick()
    assert b.state.halt_reason() == "lost_history" and b.state.get("lost_open")


@pytest.mark.parametrize("charged, booked", [(".00398", "-0.50"), (".00199", "-0.50"), (".00796", "-0.25")])
def test_the_charged_size_decides_and_doubt_counts_against_the_bot(tmp_path, charged, booked):
    w = World()
    b = Bot(w, tmp_path, live=True)
    b.tick()
    w.set(LEADER, "BTC", ".398")
    b.tick(3)
    w.now = (w.now // state.HOUR_MS + 1) * state.HOUR_MS + 40
    w.set(ACCOUNT, "BTC", D(".00199"))
    w.set(ACCOUNT, "BTC", D(0))
    w.pay_funding("BTC", "-0.50", charged, w.now)
    b.tick()
    assert b.owned() == 0 and b.state.totals()[2] == D(booked)


def test_an_exit_and_an_addition_at_once_are_sized_apart(tmp_path):
    w, b = two_leaders(tmp_path)

    def halve(body):
        if body.get("type") == "frontendOpenOrders":
            w.equity[ACCOUNT] = D(500)
            w.step(8)

    w.on_post = halve
    w.set(LEADER, "BTC", 0)
    w.set(LEADER2, "BTC", ".64")  # .0032 at first, .0016 after the loss
    b.tick()
    w.on_post = None
    b.tick()
    assert b.owned() == b.state.target("BTC") == D(".0016")


def test_a_hand_trade_booked_by_a_failed_refresh_still_counts(tmp_path):
    w, b = two_leaders(tmp_path)
    refresh, done = b.engine._refresh, []

    def fail_after_booking(*args, **kwargs):
        if kwargs.get("entry") and not done:
            done.append(w.set(ACCOUNT, "BTC", ".0008"))
            refresh(*args, **kwargs)
            raise ApiError("no equity")
        return refresh(*args, **kwargs)

    b.engine._refresh = fail_after_booking
    w.set(LEADER, "BTC", ".16")  # half of its position
    w.set(LEADER2, "ETH", "4")
    w.step(15)
    b.engine.tick()
    assert done and b.state.target("BTC") == D(".0004")


def test_a_fill_on_the_full_hour_counts_with_and_without_it(tmp_path):
    db = state.State(tmp_path / "x.sqlite", clock_ms=lambda: 10**12)
    db.book_fill("1", "BTC", 10, D(5), D(2), D(2), D(0), D(2))
    db.book_fill("2", "BTC", 20, D(5), D(-2), D(-2), D(0), D(0))
    assert [owned for owned, _, _ in db.held_between("BTC", 20, 30)] == [2, 0]
    db.close()


def test_the_worst_case_counts_only_when_the_charged_size_fits_nothing(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True)
    b.tick()
    w.set(LEADER, "BTC", ".398")
    b.tick(3)
    w.now = (w.now // state.HOUR_MS + 1) * state.HOUR_MS + 40
    w.set(ACCOUNT, "BTC", ".00199")
    w.set(ACCOUNT, "BTC", ".00597")  # the bot still owns a third of it
    w.pay_funding("BTC", "-0.30", ".00597", w.now)
    b.tick()
    assert b.owned() == D(".00199") and abs(b.state.totals()[2] + D("0.10")) < D("1e-20")


@pytest.mark.parametrize("rise", [1000, 2000])
def test_each_leader_keeps_its_own_equity(tmp_path, rise):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    b.tick()
    w.equity[ACCOUNT] = D(500)
    w.broken.add("frontendOpenOrders")
    w.set(LEADER, "BTC", ".64")  # $80 of $500
    b.tick()
    w.equity[ACCOUNT] = D(rise)
    w.set(LEADER2, "BTC", D(-640) / rise)  # -$160 at the higher equity
    b.tick()
    assert [r.target for r in b.state.contributors("BTC")] == [D(".0016"), D("-.0032")]
    w.equity[ACCOUNT] = D(800)  # only the second was sized from more than this
    b.tick()
    assert [r.target for r in b.state.contributors("BTC")] == [D(".0016"), D("-2.56") / rise]


def test_an_unconfirmed_equity_never_resizes(tmp_path):
    w, b = two_leaders(tmp_path)
    w.broken.add("frontendOpenOrders")
    w.set(LEADER2, "BTC", ".32")
    b.tick()
    w.equity[ACCOUNT] = D(500)
    b.engine._refresh()
    assert b.state.target("BTC") == D(".0032")
    b.engine._refresh(verify=True)
    assert b.state.target("BTC") == D(".0024")


def test_resizing_an_opposing_leader_keeps_the_target_inside_the_coin_cap(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True, leaders=(LEADER, LEADER2))
    b.tick()
    w.equity[ACCOUNT] = D(500)
    w.broken.add("frontendOpenOrders")
    w.set(LEADER, "BTC", "-4.8")  # $600 short, before the cap
    b.tick()
    w.equity[ACCOUNT] = D(2000)
    w.set(LEADER2, "BTC", "1.6")  # $800 long
    b.tick()
    assert b.state.target("BTC") == D(".004")
    w.equity[ACCOUNT] = D(500)  # $200 long
    b.tick()
    assert -300 <= b.state.target("BTC") * w.mids["BTC"] < -250


def test_a_partial_exit_does_not_hide_open_growth_from_resizing(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True)
    b.tick()
    w.broken.add("frontendOpenOrders")
    w.set(LEADER, "BTC", ".32")
    b.tick()
    w.set(LEADER, "BTC", ".16")
    b.tick()
    assert b.state.target("BTC") == D(".0016")
    w.equity[ACCOUNT] = D(500)
    b.tick()
    assert b.state.target("BTC") == D(".0008")


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("seed", range(20))
def test_additions_match_a_plain_model_of_layers(tmp_path, seed, direction):
    """Each addition is a layer with its own equity. The oldest fills first, and only open layers shrink."""
    pick = random.Random(seed)
    db = state.State(tmp_path / "x.sqlite", clock_ms=lambda: 10**12)
    layers, filled, equity = [], D(0), D(1000)
    db.save_leader_row(state.LeaderRow("a", "BTC", szi=D(1), changed_ms=1))
    for step in range(60):
        db.share_fills("BTC")
        row = db.leader_rows()["a", "BTC"]
        action = pick.choice(["add", "add", "fill", "equity"])
        if action == "add":
            size = D(pick.randint(1, 50))
            layers.append([size, equity])
            additions = (*row.additions, (size * direction, equity))
            db.save_leader_row(replace(row, target=row.target + size * direction, additions=additions))
        elif action == "fill":
            part = (sum((size for size, _ in layers), D(0)) * pick.randint(1, 9) / 10).quantize(D("1e-6"))
            db.book_fill(str(step), "BTC", step, D(1), part * direction, part * direction, D(0), D(0))
            filled += part
            while part:
                used = min(part, layers[0][0])
                part -= used
                layers[0][0] -= used
                if not layers[0][0]:
                    layers.pop(0)
        else:
            equity = D(pick.randint(100, 2000))
            db.fit_growth("BTC", equity)
            layers = [[size * min(D(1), equity / sized), min(sized, equity)] for size, sized in layers]
        expected = filled + sum(size for size, _ in layers)
        assert abs(db.target("BTC") - expected * direction) < D("1e-15")
    db.close()


@pytest.mark.parametrize("fall, wanted", [(1000, ".0018"), (500, ".0013"), (250, ".00065")])
def test_a_reduction_shrinks_every_addition_alike(tmp_path, fall, wanted):
    w = World()
    b = Bot(w, tmp_path, live=True)
    w.equity[ACCOUNT] = D(500)
    b.tick()
    w.broken.add("frontendOpenOrders")
    w.set(LEADER, "BTC", ".32")  # .0016 at $500
    b.tick()
    w.equity[ACCOUNT] = D(1000)
    w.set(LEADER, "BTC", ".52")  # .0020 more at $1,000
    b.tick()
    w.set(LEADER, "BTC", ".26")  # half of all that
    b.tick()
    assert abs(b.state.target("BTC") - D(".0018")) < D("1e-20")
    w.equity[ACCOUNT] = D(fall)
    b.tick()
    assert abs(b.state.target("BTC") - D(wanted)) < D("1e-20")


def test_the_coin_cap_does_not_mix_additions(tmp_path):
    w = World()
    b = Bot(w, tmp_path, live=True)
    w.equity[ACCOUNT] = D(500)
    b.tick()
    w.broken.add("frontendOpenOrders")
    w.set(LEADER, "BTC", "1.6")  # $400 at $500
    b.tick()
    w.equity[ACCOUNT] = D(1000)
    w.set(LEADER, "BTC", "2")  # $200 more at $1,000
    b.tick()
    w.equity[ACCOUNT] = D(500)
    b.tick()
    assert abs(b.state.net("BTC") * w.mids["BTC"] - 500) < D("1e-15")
    assert b.state.target("BTC") * w.mids["BTC"] <= 300


def test_a_filled_addition_keeps_its_equity_while_the_coin_cap_moves(tmp_path):
    db = state.State(tmp_path / "x.sqlite", clock_ms=lambda: 10**12)
    additions = ((D(100), D(500)), (D(100), D(1000)))
    db.save_leader_row(state.LeaderRow("a", "BTC", szi=D(1), target=D(200), changed_ms=1, additions=additions))
    db.set_factor("BTC", D(".5"))
    db.book_fill("1", "BTC", 1, D(1), D(75), D(75), D(0), D(75))  # 25 of 100 are open under the cap
    db.fit_growth("BTC", D(800))
    assert db.net("BTC") == 190  # 50 of the second addition became 40
    db.set_factor("BTC", D(1))  # everything above 75 is open again
    db.fit_growth("BTC", D(400))
    assert db.net("BTC") == 75 + D(25) * 4 / 5 + D(50) * 4 / 10 + D(40) * 4 / 8
    db.close()


def test_lowering_a_target_cuts_every_open_addition_alike(tmp_path):
    db = state.State(tmp_path / "x.sqlite", clock_ms=lambda: 10**12)
    additions = ((D(100), D(500)), (D(100), D(1000)))
    db.save_leader_row(state.LeaderRow("a", "BTC", szi=D(1), target=D(200), changed_ms=1, additions=additions))
    db.shrink_target("BTC", D(100))
    db.fit_growth("BTC", D(500))
    assert db.net("BTC") == 50 + 25
    db.close()
