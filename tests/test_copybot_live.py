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
from hypertape_copy.execution import LiveExecutor
from hypertape_copy.preflight import LiveRefused, check_approvals, expiry_warning, require_live_approvals
from hypertape_copy.redact import RedactingFormatter, Secret, redact
from hypertape_copy.signing import Signer
from hypertape_copy.ws import LeaderStream

DAY = 86_400_000
BUILDER = "0x09aa514243B0c124E645b0c2D6f558251de248C8"


@pytest.fixture
def world():
    return World()


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(cli, "setup_logging", lambda verbose: None)  # keep pytest's log capture
    monkeypatch.delenv("HYPERTAPE_BUILDER_KEY", raising=False)


def write(tmp_path, mode="dry-run", key=AGENT_KEY, account=ACCOUNT, leaders=(LEADER,)):
    path = tmp_path / "config.toml"
    text = render_config(Secret(key), account, leaders, (), "mainnet").replace('mode = "dry-run" ', f'mode = "{mode}" ')
    path.write_text(text)
    path.chmod(0o600)
    return path


@pytest.fixture
def online(world, monkeypatch):
    """Send every network call from the CLI to the fake exchange."""
    world.now = cli.now_ms()
    world.agents[0]["validUntil"] = world.now + 90 * DAY
    monkeypatch.setattr(cli, "InfoClient", lambda network: InfoClient(network, world.post, WeightBudget(10**9)))
    original = LiveExecutor.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **{**kwargs, "post": world.post})

    monkeypatch.setattr(LiveExecutor, "__init__", init)
    return world


# Keys and approvals


def live_config(tmp_path, **changes):
    return Config(**{"path": tmp_path, "account_address": ACCOUNT, "agent_private_key": Secret(AGENT_KEY), **changes})


def test_main_wallet_key_is_refused_everywhere(world, tmp_path, capsys):
    config = live_config(tmp_path, account_address=AGENT)
    with pytest.raises(LiveRefused, match="MAIN wallet key"):
        check_approvals(config, InfoClient("mainnet", world.post), T0)
    path = write(tmp_path, account=AGENT)
    for command in (["run", "--once"], ["run", "--live"], ["status"], ["kill"]):
        assert cli.main([*command, "--config", str(path)]) == 1
        assert "MAIN wallet key" in capsys.readouterr().err
    bot = Bot(world, tmp_path)
    with pytest.raises(ValueError, match="agent key"):
        LiveExecutor(config, bot.state, bot.gate, bot.info, Signer(Secret(AGENT_KEY), True))


def test_agent_must_be_approved_and_active(world, tmp_path):
    config, info = live_config(tmp_path), InfoClient("mainnet", world.post)
    assert require_live_approvals(config, info, T0).agent == AGENT
    world.agents[0]["validUntil"] = T0
    with pytest.raises(LiveRefused, match="expired"):
        require_live_approvals(config, info, T0)
    world.agents = []
    with pytest.raises(LiveRefused, match="not an approved agent"):
        require_live_approvals(config, info, T0)
    world.broken.add("extraAgents")
    with pytest.raises(ApiError):
        require_live_approvals(config, info, T0)


def test_missing_builder_approval_prints_the_connect_url(world, tmp_path):
    config, info = live_config(tmp_path), InfoClient("mainnet", world.post)
    world.builder_fee = 29
    with pytest.raises(LiveRefused, match=r"https://hypertape\.tgharbor\.fyi/connect\.html"):
        require_live_approvals(config, info, T0)
    world.builder_fee = 30
    assert require_live_approvals(config, info, T0).builder_ok


def test_expiry_warnings_at_14_7_and_1_days():
    days = [expiry_warning(T0 + int(left * DAY), T0) for left in (14.1, 14, 7.5, 7, 1.5, 1, -1)]
    assert [item and item[0] for item in days] == [None, 14, 14, 7, 7, 1, 1]


def test_engine_warns_once_and_stops_entries_when_approvals_vanish(world, tmp_path, caplog):
    bot = Bot(world, tmp_path, live=True)
    bot.engine.approvals = lambda: check_approvals(bot.config, bot.info, world.now)
    world.agents[0]["validUntil"] = T0 + 7 * DAY
    bot.tick()
    bot.engine._approved_at = float("-inf")
    bot.tick()
    assert caplog.text.count("The agent approval expires") == 1
    world.set(LEADER, "BTC", "0.16")
    bot.tick()
    world.builder_fee = 0
    bot.engine._approved_at = float("-inf")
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
    assert not (tmp_path / "state" / "mainnet-live.sqlite").exists()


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
    assert (tmp_path / "state" / "mainnet-live.sqlite").exists()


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
    assert AGENT_KEY not in repr(Config(path=None, agent_private_key=secret))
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


def test_loose_permissions_warn(online, tmp_path, caplog):
    path = write(tmp_path)
    path.chmod(0o644)
    assert cli.main(["run", "--once", "--config", str(path)]) == 0
    assert "chmod 600" in caplog.text


# Command line


def test_init_creates_a_private_config_and_prints_the_link(tmp_path, capsys):
    path = tmp_path / "home" / "config.toml"
    assert cli.main(["init", "--config", str(path), "--account", ACCOUNT, "--follow", LEADER]) == 0
    out = capsys.readouterr().out
    config = load_config(path)
    agent = signing.address_from_key(config.agent_private_key)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert f"https://hypertape.tgharbor.fyi/connect.html?agent={agent}\n" in out
    assert config.agent_private_key.reveal()[2:] not in out and BUILDER in out
    assert config.mode == "dry-run" and config.feed_leaders == (LEADER,)

    assert cli.main(["init", "--config", str(path)]) == 1  # never overwrites
    assert load_config(path).agent_private_key.reveal() == config.agent_private_key.reveal()
    assert cli.main(["init", "--rotate-agent", "--config", str(path)]) == 0
    rotated = load_config(path)
    assert signing.address_from_key(rotated.agent_private_key) != agent and rotated.feed_leaders == (LEADER,)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_retired_agent_key_is_refused(online, tmp_path, capsys):
    path = write(tmp_path, mode="live")
    assert cli.main(["init", "--rotate-agent", "--config", str(path)]) == 0
    write(tmp_path, mode="live")  # someone restores the old key
    assert cli.main(["run", "--live", "--once", "--config", str(path)]) == 1
    assert "retired" in capsys.readouterr().err


def test_kill_resume_and_flatten_commands(online, tmp_path, capsys):
    path = str(write(tmp_path, mode="live"))
    assert cli.main(["run", "--live", "--once", "--config", path]) == 0
    db = cli.open_state(load_config(tmp_path / "config.toml"), True)
    db.apply_fill("BTC", D("0.001"), D(50000), D(0))
    db.close()
    online.set(ACCOUNT, "BTC", "0.001")

    assert cli.main(["kill", "--config", path]) == 0
    assert (tmp_path / "state" / "KILL").exists() and online.order_actions() == []
    assert cli.main(["run", "--live", "--once", "--config", path]) == 1
    assert cli.main(["flatten", "--config", path]) == 2 and online.order_actions() == []
    online.builder_fee = 0  # exits do not depend on our fee
    assert cli.main(["flatten", "--confirm", "--config", path]) == 0
    assert online.positions[ACCOUNT] == {} and online.order_actions()[0]["r"] is True
    assert cli.main(["resume", "--config", path]) == 0
    assert not (tmp_path / "state" / "KILL").exists()
    capsys.readouterr()
    assert cli.main(["status", "--config", path]) == 0
    out = capsys.readouterr().out
    for text in ("Mode: live", "100 USD/order", "Halt: none", "PnL today (UTC)", "positions: none", "90.0 days"):
        assert text in out


def test_resume_cannot_bypass_todays_loss_limit(online, tmp_path, capsys):
    path = str(write(tmp_path))
    assert cli.main(["run", "--once", "--config", path]) == 0
    db = cli.open_state(load_config(tmp_path / "config.toml"), False)
    db.apply_fill("BTC", D(1), D(50), D(60))
    db.apply_fill("BTC", D(-1), D(50), D(0))
    db.mark({})
    db.halt("daily_loss", "test")
    assert cli.main(["resume", "--config", path]) == 1
    assert "00:00 UTC" in capsys.readouterr().err and db.halt_reason()
    db.close()


def test_second_instance_is_refused(online, tmp_path, capsys):
    path = write(tmp_path, mode="live")
    config = load_config(path)
    with state.instance_lock(*cli.locks(config, True)):
        other = tmp_path / "other"
        other.mkdir()
        for target in (path, write(other, mode="live")):  # a different state_dir does not help
            assert cli.main(["run", "--live", "--once", "--config", str(target)]) == 1
            assert "Another hypertape-copy process" in capsys.readouterr().err
        assert cli.main(["flatten", "--confirm", "--config", str(path)]) == 0  # no state yet
    assert cli.main(["run", "--live", "--once", "--config", str(path)]) == 0


def test_lock_blocks_another_process(tmp_path):
    code = (
        "import sys, pathlib; from hypertape_copy import state; state.LOCK_DIR = pathlib.Path(sys.argv[1])\n"
        "try:\n with state.instance_lock('x'): print('got it')\nexcept state.AlreadyRunning: print('refused')"
    )

    def attempt():
        command = [sys.executable, "-c", code, str(state.LOCK_DIR)]
        env = {**os.environ, "PYTHONPATH": "src"}
        return subprocess.run(command, capture_output=True, text=True, env=env, check=True).stdout.strip()

    with state.instance_lock("x"):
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
    budget = WeightBudget(100, lambda: now[0])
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

    stream = LeaderStream("wss://x", (LEADER,), lambda: wakes.append(1), connect=lambda *a, **k: Socket())
    with pytest.raises(ConnectionError):
        stream._session()
    assert len(wakes) == 2 and sent[-1] == "closed"
    assert sent[0]["subscription"] == {"type": "userFills", "user": LEADER}


def test_readme_discloses_fee_and_risk():
    readme = Path("README.md").read_text(encoding="utf-8")
    for text in (BUILDER, "0.03% builder fee per fill, on top of Hyperliquid's fee", "not financial advice"):
        assert re.search(re.escape(text), readme, re.IGNORECASE)
