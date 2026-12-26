"""Keys, approvals, dry-run isolation, signatures, configuration and the command line."""

import json
import logging
import os
import re
import stat
import subprocess
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

from copybot_fakes import ACCOUNT, AGENT, AGENT_KEY, LEADER, T0, Bot, World
from hypertape_copy import cli, signing, state
from hypertape_copy.api import ApiError, Asset, InfoClient, WeightBudget, wire
from hypertape_copy.config import Config, ConfigError, load_config, render_config
from hypertape_copy.constants import BUILDER_ADDRESS, fee_percent
from hypertape_copy.engine import Engine
from hypertape_copy.execution import LiveExecutor
from hypertape_copy.keys import KeyRefused, load_agent_key
from hypertape_copy.preflight import LiveRefused, check_approvals, expiry_warning, require_builder
from hypertape_copy.redact import RedactingFormatter, Secret, redact
from hypertape_copy.signing import Signer
from hypertape_copy.ws import LeaderStream

DAY = 86_400_000
BUILDER = "0x09aa514243B0c124E645b0c2D6f558251de248C8"


@pytest.fixture
def world():
    return World()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(cli, "setup_logging", lambda verbose: None)  # keep pytest's log capture
    monkeypatch.delenv("HYPERTAPE_BUILDER_KEY", raising=False)


def write(tmp_path, mode="dry-run", key=AGENT_KEY, account=ACCOUNT, leaders=(LEADER,)):
    path = tmp_path / "config.toml"
    (tmp_path / "agent.key").write_text(key)
    (tmp_path / "agent.key").chmod(0o600)
    text = render_config(AGENT, account, leaders, (), "mainnet").replace('mode = "dry-run" ', f'mode = "{mode}" ')
    path.write_text(text)
    path.chmod(0o600)
    return path


@pytest.fixture
def online(world, monkeypatch):
    """Send every network call from the CLI to the fake exchange."""
    world.now = cli.now_ms()
    world.on_post = lambda body: setattr(world, "now", max(world.now + 1, cli.now_ms()))
    world.agents[0]["validUntil"] = world.now + 90 * DAY
    monkeypatch.setattr(cli, "InfoClient", lambda network: InfoClient(network, world.post, WeightBudget(10**9)))
    original = LiveExecutor.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **{**kwargs, "post": world.post})

    monkeypatch.setattr(LiveExecutor, "__init__", init)
    monkeypatch.setattr(Engine.__init__, "__defaults__", (None, None, lambda seconds: None))  # no real waiting
    return world


# Keys and approvals


def live_config(tmp_path, **changes):
    return Config(**{"path": tmp_path, "account_address": ACCOUNT, "agent_address": AGENT, **changes})


def test_main_wallet_key_is_refused_everywhere(online, tmp_path, capsys):
    path = write(tmp_path, account=AGENT)
    for command in (["run", "--once"], ["run", "--live"], ["status"], ["kill"]):
        assert cli.main([*command, "--config", str(path)]) == 1
        assert "MAIN wallet key" in capsys.readouterr().err
    config = load_config(write(tmp_path, mode="live"))
    main_key = Config(**{**vars(config), "account_address": AGENT, "agent_address": LEADER})
    with pytest.raises(KeyRefused, match="MAIN wallet key"):
        load_agent_key(main_key)
    bot = Bot(online, tmp_path)
    with pytest.raises(ValueError, match="agent key"):
        LiveExecutor(main_key, bot.state, bot.gate, bot.info, Signer(Secret(AGENT_KEY), True))


def test_key_file_must_match_the_configured_agent(online, tmp_path, capsys):
    path = write(tmp_path, mode="live", key="0x" + "22" * 32)
    assert cli.main(["run", "--live", "--once", "--config", str(path)]) == 1
    assert "The key file belongs to" in capsys.readouterr().err and online.sent == []


def test_agent_must_be_approved_and_active(world, tmp_path):
    config, info = live_config(tmp_path), InfoClient("mainnet", world.post)
    assert check_approvals(config, info, T0).agent == AGENT
    world.agents[0]["validUntil"] = T0
    with pytest.raises(LiveRefused, match="expired"):
        check_approvals(config, info, T0)
    world.agents = []
    with pytest.raises(LiveRefused, match="not an approved agent"):
        check_approvals(config, info, T0)
    world.broken.add("extraAgents")
    with pytest.raises(ApiError):
        check_approvals(config, info, T0)


def test_missing_builder_approval_prints_the_connect_url(world, tmp_path):
    config, info = live_config(tmp_path), InfoClient("mainnet", world.post)
    world.builder_fee = 29
    with pytest.raises(LiveRefused, match=r"https://hypertape\.tgharbor\.fyi/connect\.html"):
        require_builder(config, check_approvals(config, info, T0))
    world.broken.add("maxBuilderFee")
    with pytest.raises(LiveRefused, match="did not answer"):
        require_builder(config, check_approvals(config, info, T0))
    world.broken.clear()
    world.builder_fee = 30
    require_builder(config, check_approvals(config, info, T0))


def test_expiry_warnings_at_14_7_and_1_days():
    days = [expiry_warning(T0 + int(left * DAY), T0) for left in (14.1, 14, 7.5, 7, 1.5, 1, -1)]
    assert [item and item[0] for item in days] == [None, 14, 14, 7, 7, 1, 1]


def test_engine_warns_once_and_stops_entries_when_approvals_vanish(world, tmp_path, caplog):
    bot = Bot(world, tmp_path, live=True)
    bot.engine.approvals = lambda: check_approvals(bot.config, bot.info, world.now)
    world.agents[0]["validUntil"] = T0 + 7 * DAY
    bot.tick()
    bot.engine._approve_at = float("-inf")
    bot.tick()
    assert caplog.text.count("The agent approval expires") == 1
    world.set(LEADER, "BTC", "0.16")
    bot.tick()
    world.builder_fee = 0
    bot.engine._approve_at = float("-inf")
    world.set(LEADER, "ETH", 5)
    bot.tick(2)
    assert bot.owned("ETH") == 0 and bot.owned() > 0
    world.set(LEADER, "BTC", 0)
    bot.tick()
    assert bot.owned() == 0 and "builder" not in world.sent[-1]["action"]


def test_live_orders_carry_the_builder_fee_and_an_agent_signature(world, tmp_path):
    bot = Bot(world, tmp_path, live=True)
    bot.tick()
    world.set(LEADER, "BTC", "0.16")
    bot.tick()
    leverage, body = world.sent
    assert leverage["action"] == {"type": "updateLeverage", "asset": 0, "isCross": False, "leverage": 3}
    assert body["action"]["builder"] == {"b": BUILDER.lower(), "f": 30}
    assert body["action"]["orders"][0]["t"] == {"limit": {"tif": "Ioc"}}
    signer = Signer(Secret(AGENT_KEY), True)
    assert body["signature"] == signer.sign_l1_action(body["action"], body["nonce"], body["expiresAfter"])
    assert "11" * 32 not in json.dumps(world.sent)


# Dry-run isolation


def test_dry_run_never_builds_a_signer_or_posts_orders(online, tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "Signer", lambda *a: pytest.fail("dry-run built a signer"))
    monkeypatch.setattr(cli, "LiveExecutor", lambda *a: pytest.fail("dry-run built a live executor"))
    for mode in ("dry-run", "live"):  # mode = "live" without --live is still a dry-run
        path = write(tmp_path, mode)
        online.set(LEADER, "BTC", "0.16")
        assert cli.main(["run", "--once", "--config", str(path)]) == 0
    assert online.sent == []
    assert not list(state.DATA_DIR.glob("*live*"))


def test_h05_dry_run_commands_never_open_the_key(online, tmp_path, monkeypatch):
    """Audit H05: run the real commands with a key file that must not be touched."""
    path = str(write(tmp_path))
    (tmp_path / "agent.key").chmod(0)
    monkeypatch.setattr(cli, "load_agent_key", lambda config: pytest.fail("the key was loaded"))
    monkeypatch.setattr(cli, "read_private", lambda path: pytest.fail("the key was read"))
    monkeypatch.setattr(signing, "address_from_key", lambda key: pytest.fail("an address was derived"))
    for command in (["run", "--once"], ["status"], ["flatten", "--confirm"], ["kill"], ["resume"]):
        assert cli.main([*command, "--config", path]) == 0


def test_h05_a_dry_run_process_loads_no_signing_library(tmp_path):
    write(tmp_path)
    code = (
        "import sys, pathlib; sys.path[:0] = ['src', 'tests']\n"
        "from hypertape_copy import cli, state, api\n"
        "state.DATA_DIR = pathlib.Path(sys.argv[1]) / 'data'\n"
        "opened = []\n"
        "sys.addaudithook(lambda e, a: opened.append(str(a[0])) if e == 'open' else None)\n"
        "def offline(url, body=None, timeout=10): raise api.ApiError('offline')\n"
        "cli.InfoClient = lambda network: api.InfoClient(network, offline)\n"
        "cli.Feed = lambda url: None\n"
        "code = cli.main(['run', '--once', '--config', sys.argv[1] + '/config.toml'])\n"
        "print(code, [m for m in ('coincurve', 'msgpack') if m in sys.modules], [o for o in opened if 'agent.key' in o])"
    )
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, check=True)
    assert result.stdout.strip().splitlines()[-1] == "0 [] []"


def test_dry_run_modules_do_not_import_signing_libraries(tmp_path):
    code = "import sys, hypertape_copy.cli; print([m for m in ('coincurve', 'msgpack') if m in sys.modules])"
    env = {**os.environ, "PYTHONPATH": "src"}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    assert result.stdout.strip() == "[]"


def test_live_needs_both_config_and_flag(online, tmp_path, capsys):
    path = str(write(tmp_path))
    assert cli.main(["run", "--live", "--once", "--config", path]) == 1
    assert 'mode = "live"' in capsys.readouterr().err
    path = str(write(tmp_path, mode="live"))
    assert cli.main(["run", "--live", "--once", "--config", path]) == 0
    out = capsys.readouterr().out
    assert "LIVE TRADING" in out and BUILDER in out
    assert "0.03% builder fee per fill, on top of Hyperliquid's fee" in out
    assert (state.DATA_DIR / f"mainnet-live-{ACCOUNT}.sqlite").exists()


def test_live_start_is_refused_without_approvals(online, tmp_path, capsys):
    path = str(write(tmp_path, mode="live"))
    online.builder_fee = 0
    assert cli.main(["run", "--live", "--once", "--config", path]) == 1
    assert "https://hypertape.tgharbor.fyi/connect.html" in capsys.readouterr().err
    online.builder_fee, online.agents = 30, []
    assert cli.main(["run", "--live", "--once", "--config", path]) == 1
    assert online.sent == []


# Signatures, compared with hyperliquid-python-sdk 0.24.1

ORDER = {
    "type": "order",
    "orders": [
        {"a": 0, "b": True, "p": "47000", "s": "0.0021", "r": False, "t": {"limit": {"tif": "Ioc"}},
         "c": "0x000102030405060708090a0b0c0d0e0f"}
    ],
    "grouping": "na",
    "builder": {"b": BUILDER.lower(), "f": 30},
}  # fmt: skip


@pytest.mark.parametrize(
    "mainnet, action, expires, r, s, v",
    [
        (True, ORDER, 1798000015000, "ae2d154792ecc8da5b26d621b0b0e1985999ea63396e996d682de2896673df95",
         "44086c366cff8834fd182c35fbabe27fa17195c79f4a9047855be633eced7fdc", 27),
        (False, ORDER, 1798000015000, "4807bb3da3c9fbc9ef3eab00fccf472795af6698f290c8661dfa2dbabb65ab24",
         "1f0404b887b18dcaab8f4463c4191cce38ab52428fe35af0b5e526097d739f10", 27),
        (True, {"type": "claimRewards"}, None, "64e1c4ad1ad2a5613149d23b1fc39ba84aec724ae84c0f4e26650f8b362b254e",
         "15242c8011f2fc0b327584a1eaeb991d079e9af1872d6f83182b3166299609b", 27),
        (False, {"type": "claimRewards"}, None, "64605d6d9575efe80332694b739b9f5d1db1c65c4c7f49c6c1fda3ccb7e649d6",
         "3855d2df24f734a13ec4eaf28ec5ca60df11c935f30d9af1842e1dbb00909aae", 28),
    ],
)  # fmt: skip
def test_l1_signatures_match_the_official_sdk(mainnet, action, expires, r, s, v):
    signature = Signer(Secret("11" * 32), mainnet).sign_l1_action(action, 1798000000000, expires)
    assert signature == {"r": "0x" + r, "s": "0x" + s, "v": v}


def test_hashes_and_addresses():
    assert signing.keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert signing.keccak256(b"abc").hex() == "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"
    expected = "833f72b3d1a855d3404b8d88f9473c48d674ccb8a621f193533742c914ed1f00"
    assert signing.action_hash({"type": "claimRewards"}, 1798000000000).hex() == expected
    assert AGENT == "0x19e7e376e7c213b7e7e7e46cc70a5dd086daff2a"
    signer = Signer(Secret(AGENT_KEY), True)
    assert len({signer.next_nonce() for _ in range(50)}) == 50


@pytest.mark.parametrize("bad", ["", "0x12", "zz" * 32, "00" * 32, "ff" * 32])
def test_bad_keys_fail_without_echo(bad):
    with pytest.raises(ValueError, match="not a valid") as error:
        signing.address_from_key(Secret(bad))
    assert not bad or bad not in str(error.value)


# Secrets and configuration


def test_secrets_are_redacted_everywhere():
    secret = Secret(AGENT_KEY)
    assert AGENT_KEY not in f"{secret} {secret!r} {[secret]}"
    for text in (AGENT_KEY, AGENT_KEY[2:], f"key={AGENT_KEY}", f'agent_private_key = "{AGENT_KEY}"', "secret: hunter2"):
        assert "11" * 32 not in redact(text) and "hunter2" not in redact(text)
    assert AGENT in redact(AGENT)
    try:
        raise RuntimeError(AGENT_KEY)
    except RuntimeError:
        record = logging.LogRecord("x", 40, "", 0, "failed %s", (AGENT_KEY,), sys.exc_info())
    assert "11" * 32 not in RedactingFormatter("%(message)s").format(record)


def test_config_rejects_main_keys_typos_and_bad_values(tmp_path):
    path = tmp_path / "c.toml"
    for text, message in [
        (f'main_private_key = "{AGENT_KEY}"', "Never store a main wallet key"),
        (f'agent_private_key = "{AGENT_KEY}"', "agent_key_file"),
        ('mnemonic = "a b c"', "Never store a main wallet key"),
        ("[limits]\nmax_order = 5", "Unknown setting in"),
        ("[limits]\nmax_order_usd = 0", "between"),
        ("[limits]\nmax_daily_loss_usd = nan", "between"),
        ('mode = "LIVE"', "mode"),
        ("builder_fee_tenths_bp = 101", "between 0 and 100"),
        ('feed_url = "http://example.com"', "https"),
        ("poll_interval_s = 60", "between 15 and 30"),
        (f'leaders = ["{AGENT_KEY}"]', "40 hex digits"),
        (f'account_address = "{LEADER}"\nleaders = ["{LEADER}"]', "cannot also be a leader"),
    ]:
        path.write_text(text)
        with pytest.raises(ConfigError, match=message) as error:
            load_config(path)
        assert "11" * 32 not in str(error.value)


def test_defaults_disclose_builder_and_use_dry_run(tmp_path):
    config = load_config(write(tmp_path))
    assert (config.mode, config.builder_address, config.builder_fee_tenths_bp) == ("dry-run", BUILDER, 30)
    assert BUILDER_ADDRESS == BUILDER and fee_percent(30) == "0.03%" and fee_percent(100) == "0.1%"
    assert config.copy_existing_on_start is False


def test_loose_permissions_warn_and_a_writable_config_stops_live(online, tmp_path, caplog, capsys):
    path = write(tmp_path)
    path.chmod(0o644)
    assert cli.main(["run", "--once", "--config", str(path)]) == 0
    assert "chmod 600" in caplog.text
    path = write(tmp_path, mode="live")
    path.chmod(0o620)
    assert cli.main(["run", "--live", "--once", "--config", str(path)]) == 1
    assert "needs a private config" in capsys.readouterr().err
    path.chmod(0o640)  # R11: reading it is enough to be refused, for every command that trades
    for command in (["run", "--live", "--once"], ["flatten", "--confirm"]):
        assert cli.main([*command, "--config", str(path)]) == 1
        assert "needs a private config" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["run", "--live", "--once"], ["kill"], ["flatten", "--confirm"]])
def test_b10_live_commands_refuse_a_shared_agent_key(online, tmp_path, capsys, command):
    path = str(write(tmp_path, mode="live"))
    assert cli.main(["run", "--live", "--once", "--config", path]) == 0
    (tmp_path / "agent.key").chmod(0o644)
    assert cli.main([*command, "--config", path]) == 1
    assert "The key was not read" in capsys.readouterr().err


# Command line


def test_init_creates_private_files_and_prints_the_link(tmp_path, capsys):
    path, key_file = tmp_path / "home" / "config.toml", tmp_path / "home" / "agent.key"
    assert cli.main(["init", "--config", str(path), "--account", ACCOUNT, "--follow", LEADER]) == 0
    out = capsys.readouterr().out
    config, key = load_config(path), key_file.read_text().strip()
    agent = signing.address_from_key(Secret(key))
    assert config.agent_address == agent and config.agent_key_file == key_file
    assert {stat.S_IMODE(p.stat().st_mode) for p in (path, key_file)} == {0o600}
    assert f"https://hypertape.tgharbor.fyi/connect.html?agent={agent}\n" in out
    assert key[2:] not in out + path.read_text() and BUILDER in out and "only this bot trades" in out
    assert config.mode == "dry-run" and config.feed_leaders == (LEADER,)

    assert cli.main(["init", "--config", str(path)]) == 1  # never overwrites
    assert key_file.read_text().strip() == key
    assert cli.main(["init", "--rotate-agent", "--config", str(path)]) == 0
    rotated = load_config(path)
    new_file = rotated.agent_key_file
    assert new_file != key_file and key_file.read_text().strip() == key  # the old file is never written
    assert signing.address_from_key(Secret(new_file.read_text().strip())) == rotated.agent_address != agent
    assert rotated.feed_leaders == (LEADER,)
    assert {stat.S_IMODE(p.stat().st_mode) for p in (path, new_file)} == {0o600}


def test_h06_a_replaced_agent_key_is_refused(online, tmp_path, capsys):
    path = write(tmp_path, mode="live")
    assert cli.main(["init", "--rotate-agent", "--config", str(path)]) == 0
    write(tmp_path, mode="live")  # someone restores the old key
    assert cli.main(["run", "--live", "--once", "--config", str(path)]) == 1
    assert "retired" in capsys.readouterr().err


def test_h06_an_agent_approved_again_after_removal_is_refused(online, tmp_path, capsys):
    path = str(write(tmp_path, mode="live"))
    run = ["run", "--live", "--once", "--config", path]
    assert cli.main(run) == 0
    agents, online.agents = online.agents, []
    assert cli.main(run) == 1
    online.agents = agents
    capsys.readouterr()
    assert cli.main(run) == 1
    assert "retired" in capsys.readouterr().err


def bot_position(online, coin="BTC", size="0.001"):
    """Give the live database and the exchange the same bot-owned position."""
    db = cli.open_state(Config(path=None, account_address=ACCOUNT), True)
    now, price = db.clock_ms(), online.mids[coin]
    db.book_fill("test:1", coin, now, price, D(size), D(size), D(0), D(size))
    db.close()
    online.put(ACCOUNT, coin, size)


def test_kill_resume_and_flatten_commands(online, tmp_path, capsys):
    path = str(write(tmp_path, mode="live"))
    assert cli.main(["run", "--live", "--once", "--config", path]) == 0
    bot_position(online)
    assert cli.main(["kill", "--config", path]) == 0
    assert "Confirmed: no bot orders are open" in capsys.readouterr().out
    assert state.kill_file().exists() and online.order_actions() == []
    assert cli.main(["run", "--live", "--once", "--config", path]) == 1
    assert cli.main(["flatten", "--config", path]) == 2 and online.order_actions() == []
    out = capsys.readouterr().out
    assert f"LIVE account {ACCOUNT}" in out and "close 0.001 BTC long" in out and "0.03%" in out
    assert cli.main(["flatten", "--confirm", "--config", path]) == 0
    assert online.positions[ACCOUNT] == {} and online.order_actions()[0]["r"] is True
    assert cli.main(["resume", "--config", path]) == 0
    assert not state.kill_file().exists()
    capsys.readouterr()
    assert cli.main(["status", "--config", path]) == 0
    out = capsys.readouterr().out
    for text in ("Mode: live", "100 USD/order", "Halt: none", "PnL today (UTC)", "positions: none", "90.0 days"):
        assert text in out


@pytest.mark.parametrize("text", [None, "not toml [", "mode = 5"])
def test_h02_kill_writes_the_signal_before_anything_can_fail(tmp_path, text):
    path = tmp_path / "config.toml"
    if text:
        path.write_text(text)
    assert cli.main(["kill", "--config", str(path)]) == 1
    assert state.kill_file().exists()


@pytest.mark.parametrize("fee", ["revoked", "unreadable"])
def test_h02_exits_never_depend_on_the_fee_service(online, tmp_path, caplog, fee):
    path = str(write(tmp_path, mode="live"))
    run = ["run", "--live", "--once", "--config", path]
    assert cli.main(run) == 0
    online.builder_fee = 0
    online.broken |= {"userFees"} | ({"maxBuilderFee"} if fee == "unreadable" else set())
    assert cli.main(run) == 1  # nothing is open, so there is no reason to start
    bot_position(online)
    assert cli.main(run) == 0  # exits only
    assert "Starting for exits only" in caplog.text
    assert online.positions[ACCOUNT] == {}  # no leader holds it
    order = online.sent[-1]["action"]
    assert order["orders"][0]["r"] is True and "builder" not in order
    assert cli.main(["kill", "--config", path]) == 0
    assert cli.main(["flatten", "--confirm", "--config", path]) == 0


def test_b08_kill_reports_failure_when_an_order_stays_open(online, tmp_path, capsys, monkeypatch):
    path = str(write(tmp_path, mode="live"))
    assert cli.main(["run", "--live", "--once", "--config", path]) == 0
    db = cli.open_state(load_config(tmp_path / "config.toml"), True)
    ours = db.create_intent("BTC", True, D("0.001"), D(50000), False, 1000).cloid
    db.finish(ours)
    db.close()
    online.open_orders = [{"coin": "BTC", "cloid": ours}]
    monkeypatch.setattr(online, "exchange", lambda body: {"status": "err", "response": "no"})
    capsys.readouterr()
    assert cli.main(["kill", "--config", path]) == 1
    result = capsys.readouterr()
    assert "still open" in result.err and "Confirmed" not in result.out and state.kill_file().exists()


def test_b08_kill_never_signs_next_to_a_running_bot(online, tmp_path, capsys):
    path = str(write(tmp_path, mode="live"))
    assert cli.main(["run", "--live", "--once", "--config", path]) == 0
    with state.file_lock(cli.account_name(load_config(tmp_path / "config.toml"), True)):
        assert cli.main(["kill", "--wait", "0", "--config", path]) == 1
    assert "did not stop" in capsys.readouterr().err and online.sent == []


def test_resume_cannot_bypass_todays_loss_limit(online, tmp_path, capsys):
    path = str(write(tmp_path))
    assert cli.main(["run", "--once", "--config", path]) == 0
    db = cli.open_state(load_config(tmp_path / "config.toml"), False)
    db.book_fill("1", "BTC", db.clock_ms(), D(50), D(1), D(1), D(60), D(1))
    db.book_fill("2", "BTC", db.clock_ms(), D(50), D(-1), D(-1), D(0), D(0))
    db.mark({})
    db.halt("exposure", "test")  # whatever halted first
    assert cli.main(["resume", "--config", path]) == 1
    assert "00:00 UTC" in capsys.readouterr().err and db.halt_reason()
    db.close()


def test_resume_can_hand_a_position_over_to_the_user(online, tmp_path):
    path = str(write(tmp_path, mode="live"))
    assert cli.main(["run", "--live", "--once", "--config", path]) == 0
    bot_position(online)
    assert cli.main(["resume", "--release", "ETH", "--config", path]) == 1
    assert cli.main(["resume", "--release", "BTC", "--config", path]) == 0
    assert cli.main(["run", "--live", "--once", "--config", path]) == 0
    assert online.positions[ACCOUNT] == {"BTC": D("0.001")} and online.order_actions() == []


def test_h06_another_config_shares_the_same_history_and_lock(online, tmp_path, capsys):
    path = write(tmp_path, mode="live")
    other = tmp_path / "other"
    other.mkdir()
    second = write(other, mode="live")
    assert cli.state_path(load_config(path), True) == cli.state_path(load_config(second), True)
    with state.file_lock(cli.account_name(load_config(path), True)):
        for target in (path, second):
            assert cli.main(["run", "--live", "--once", "--config", str(target)]) == 1
            assert "Another hypertape-copy process" in capsys.readouterr().err
        assert cli.main(["flatten", "--confirm", "--config", str(path)]) == 1
        assert "nothing can be confirmed" in capsys.readouterr().err  # no history yet
    assert cli.main(["run", "--live", "--once", "--config", str(path)]) == 0
    second.write_text(second.read_text() + '\n[extra]\nstate_dir = "x"')
    with pytest.raises(ConfigError):
        load_config(second)


def test_lock_blocks_another_process():
    code = (
        "import sys, pathlib; from hypertape_copy import state; state.DATA_DIR = pathlib.Path(sys.argv[1])\n"
        "try:\n with state.file_lock('x'): print('got it')\nexcept state.AlreadyRunning: print('refused')"
    )

    def attempt():
        command = [sys.executable, "-c", code, str(state.DATA_DIR)]
        env = {**os.environ, "PYTHONPATH": "src"}
        return subprocess.run(command, capture_output=True, text=True, env=env, check=True).stdout.strip()

    with state.file_lock("x"):
        assert attempt() == "refused"
    assert attempt() == "got it"


def test_state_cannot_be_reused_for_another_account(tmp_path):
    state.State(tmp_path / "s.sqlite", "one").close()
    with pytest.raises(state.StateError, match="another account"):
        state.State(tmp_path / "s.sqlite", "two")
    assert stat.S_IMODE((tmp_path / "s.sqlite").stat().st_mode) == 0o600


def claim(world_answer, unclaimed, args, monkeypatch):
    posted = []

    class Info:
        def referral(self, user):
            return {"unclaimedRewards": unclaimed}

    def post(url, body):
        posted.append((url, body))
        return world_answer

    parsed = cli.parser().parse_args(["claim-fees", *args])
    return cli.cmd_claim_fees(parsed, post, Info()), posted


def test_claim_fees(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HYPERTAPE_BUILDER_KEY", AGENT_KEY)
    ok = {"status": "ok", "response": {"type": "default"}}
    code, posted = claim(ok, "12.5", ["--builder", AGENT, "--testnet"], monkeypatch)
    url, body = posted[0]
    assert code == 0 and url == "https://api.hyperliquid-testnet.xyz/exchange"
    assert body["action"] == {"type": "claimRewards"} and "expiresAfter" not in body
    assert body["signature"] == Signer(Secret(AGENT_KEY), False).sign_l1_action(body["action"], body["nonce"])
    assert claim(ok, "1.0", ["--builder", AGENT], monkeypatch) == (0, [])
    with pytest.raises(LiveRefused, match="not to the builder"):
        claim(ok, "12.5", [], monkeypatch)
    with pytest.raises(ApiError, match="refused"):
        claim({"status": "err", "response": "no"}, "12.5", ["--builder", AGENT], monkeypatch)
    path = tmp_path / "builder.key"
    path.write_text(AGENT_KEY)
    path.chmod(0o644)
    with pytest.raises(ConfigError, match="chmod 600"):
        claim(ok, "12.5", ["--builder", AGENT, "--key-file", str(path)], monkeypatch)
    path.chmod(0o600)
    assert claim(ok, "12.5", ["--builder", AGENT, "--key-file", str(path)], monkeypatch)[0] == 0
    assert "11" * 32 not in "".join(capsys.readouterr())


# Market rules and transport


@pytest.mark.parametrize(
    "decimals, mid, is_buy, expected",
    [
        (5, "50000", True, "50250"),
        (5, "123456.5", True, "124073"),
        (2, "59.6263", False, "59.329"),
        (0, "0.0123456", True, "0.012407"),
        (1, "0.0123456", False, "0.01229"),
        (4, "2000.05", True, "2010.0"),
    ],
)
def test_limit_prices_are_valid_ticks_inside_the_limit(decimals, mid, is_buy, expected):
    price = Asset(0, "X", decimals, 10).limit_price(D(mid), is_buy, D(50))
    assert price == D(expected)
    assert abs(price - D(mid)) * 10_000 <= 50 * D(mid)


def test_wire_format():
    assert [wire(D(x)) for x in ("50000", "0.00160", "1.0", "1E+3", "10.10")] == [
        "50000",
        "0.0016",
        "1",
        "1000",
        "10.1",
    ]


def test_weight_budget_refuses_and_recovers():
    now = [0.0]
    budget = WeightBudget(100, 0, lambda: now[0])
    for _ in range(5):
        budget.spend(20)
    with pytest.raises(ApiError):
        budget.spend(2)
    now[0] = 61
    budget.spend(100)


def test_stream_wakes_only_on_new_fills_and_after_connecting():
    def message(channel, **data):
        return json.dumps({"channel": channel, "data": data})

    assert LeaderStream.is_fill(message("userFills", user=LEADER, fills=[{}]))
    for other in (message("userFills", isSnapshot=True), message("pong"), "[]", "junk", '{"channel":"userFills"}'):
        assert not LeaderStream.is_fill(other)

    wakes, sent = [], []

    frames = [message("userFills", isSnapshot=True), message("userFills", fills=[]), ""]

    class Socket:
        def send(self, text):
            sent.append(json.loads(text))

        def recv(self):
            return frames.pop(0)

        def close(self):
            sent.append("closed")

    stream = LeaderStream("wss://x", (LEADER,), lambda: wakes.append(1), lambda: None, connect=lambda *a, **k: Socket())
    with pytest.raises(ConnectionError):
        stream._session()
    assert len(wakes) == 2 and sent[-1] == "closed"
    assert sent[0]["subscription"] == {"type": "userFills", "user": LEADER}


def test_readme_discloses_fee_and_risk():
    readme = Path("README.md").read_text(encoding="utf-8")
    for text in (BUILDER, "0.03% builder fee per fill, on top of Hyperliquid's fee", "not financial advice"):
        assert re.search(re.escape(text), readme, re.IGNORECASE)
