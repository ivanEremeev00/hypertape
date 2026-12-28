"""hypertape-copy --json, structured errors, the schema command and the agent documents. No network."""

import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import fields
from decimal import Decimal as D
from pathlib import Path

import pytest

from copybot_fakes import ACCOUNT, AGENT, AGENT_KEY, LEADER, World
from hypertape_copy import cli, output, schema, state
from hypertape_copy.api import InfoClient, WeightBudget
from hypertape_copy.config import Config, ConfigError, Limits, load_config, parse_config, render_config
from hypertape_copy.constants import BUILDER_ADDRESS
from hypertape_copy.engine import Engine
from hypertape_copy.execution import LiveExecutor

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
DAY = 86_400_000


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(cli, "setup_logging", lambda verbose: None)
    monkeypatch.delenv("HYPERTAPE_BUILDER_KEY", raising=False)


@pytest.fixture
def world(monkeypatch):
    """Send every network call of the CLI to the fake exchange."""
    world = World()
    world.now = cli.now_ms()
    world.on_post = lambda body: setattr(world, "now", max(world.now + 1, cli.now_ms()))
    world.agents[0]["validUntil"] = world.now + 90 * DAY
    monkeypatch.setattr(cli, "InfoClient", lambda network: InfoClient(network, world.post, WeightBudget(10**9)))
    original = LiveExecutor.__init__
    monkeypatch.setattr(
        LiveExecutor, "__init__", lambda self, *a, **k: original(self, *a, **{**k, "post": world.post})
    )
    monkeypatch.setattr(Engine.__init__, "__defaults__", (None, None, lambda seconds: None))
    return world


@pytest.fixture
def config(tmp_path):
    def write(mode="dry-run", key=AGENT_KEY, leaders=(LEADER,)):
        path = tmp_path / "config.toml"
        (tmp_path / "agent.key").write_text(key)
        (tmp_path / "agent.key").chmod(0o600)
        text = render_config(AGENT, ACCOUNT, leaders, (), "mainnet")
        path.write_text(text.replace('mode = "dry-run" ', f'mode = "{mode}" '))
        path.chmod(0o600)
        return str(path)

    return write


@pytest.fixture
def run(capsys):
    """Run one command. Stdout must be exactly one line of plain JSON."""

    def call(*words):
        capsys.readouterr()
        code = cli.main([str(word) for word in words])
        out = capsys.readouterr().out
        assert out.count("\n") == 1 and out.endswith("\n") and "\x1b" not in out
        data = json.loads(out)
        assert data["ok"] is (code == 0) and not output.REPORT.active
        if code:
            assert set(data) == {"ok", "command", "error_code", "message", "next_step", "exit_code", "data"}
            assert data["exit_code"] == code and data["next_step"] == output.NEXT_STEPS[data["error_code"]]
        else:
            assert set(data) == {"ok", "command", "data"}
        return code, data

    return call


def bot_position(world, coin="BTC", size="0.001"):
    db = cli.open_state(Config(path=None, account_address=ACCOUNT), True)
    db.book_fill("test:1", coin, db.clock_ms(), world.mids[coin], D(size), D(size), D(0), D(size))
    db.close()
    world.put(ACCOUNT, coin, size)


# Success


def test_init_reports_the_files_but_never_the_key(tmp_path, run):
    path = tmp_path / "new" / "config.toml"
    code, data = run("init", "--account", ACCOUNT, "--follow", LEADER, "--config", path, "--json")
    assert code == 0 and data["command"] == "init"
    result = data["data"]
    saved = load_config(path)
    key = saved.agent_key_file.read_text().strip()
    assert key.removeprefix("0x") not in json.dumps(data)
    assert (result["mode"], result["agent_address"], result["wallets"]) == ("dry-run", saved.agent_address, [LEADER])
    assert result["connect_url"] == saved.connect_url(saved.agent_address)
    assert Path(result["agent_key_file"]) == saved.agent_key_file and saved.agent_key_file.stat().st_mode & 0o77 == 0
    code, data = run("--json", "init", "--config", path)
    assert (code, data["error_code"]) == (1, "CONFIG_ERROR") and "Nothing was changed" in data["message"]


def test_init_and_status_carry_direction_and_stops(tmp_path, world, run):
    path, plain = tmp_path / "a" / "config.toml", tmp_path / "b" / "config.toml"
    flags = ("--direction", "fade", "--stop-loss-pct", "7.5", "--take-profit-pct", "20", "--leader", LEADER)
    want = {"direction": "fade", "stop_loss_pct": 7.5, "take_profit_pct": 20}
    data = run("init", *flags, "--config", path, "--json")[1]["data"]
    assert {name: data[name] for name in want} == want
    data = run("run", "--once", "--config", path, "--json")[1]["data"]
    assert {name: data[name] for name in want} == want and data["triggered_exits"] == []
    db = cli.open_state(load_config(path), False)
    db.latch_exit("BTC", "short", "stop_loss", D("-8.137"))
    db.close()
    data = run("status", "--config", path, "--json")[1]["data"]
    assert {name: data[name] for name in want} == want
    (latch,) = data["triggered_exits"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", latch.pop("triggered_at"))
    assert latch == {"coin": "BTC", "blocked_side": "short", "reason": "stop_loss", "trigger_pct": -8.14}
    assert any("FADE" in text and "-7.5%" in text for text in data["messages"])

    data = run("init", "--config", plain, "--json")[1]["data"]
    assert (data["direction"], data["stop_loss_pct"], data["take_profit_pct"]) == ("copy", None, None)
    assert load_config(plain).stop_loss_pct is None


@pytest.mark.parametrize("flags, code", [
    (("--direction", "up"), "USAGE_ERROR"), (("--stop-loss-pct", "0.5"), "CONFIG_ERROR"),
    (("--stop-loss-pct", "nan"), "CONFIG_ERROR"), (("--take-profit-pct", "501"), "CONFIG_ERROR"),
    (("--take-profit-pct", "off"), "CONFIG_ERROR"),
])  # fmt: skip
def test_bad_direction_or_stop_creates_nothing(tmp_path, run, flags, code):
    data = run("init", *flags, "--config", tmp_path / "new" / "config.toml", "--json")[1]
    assert data["error_code"] == code and flags[1] not in data["message"].split("between")[0]
    assert not (tmp_path / "new").exists()


def test_status_and_dry_run(world, config, run):
    path = config()
    data = run("status", "--json", "--config", path)[1]["data"]
    assert data["has_trading_state"] is False and data["limits"]["max_order_usd"] == 100
    assert data["agent"]["approved"] is True and data["agent"]["builder_fee_approved"] is True
    code, data = run("run", "--once", "--json", "--config", path)
    assert code == 0 and data["data"]["mode"] == "dry-run" and data["data"]["positions"] == []
    assert world.sent == []
    data = run("--json", "status", "--config", path)[1]["data"]
    assert data["has_trading_state"] is True and data["halt"] is None and data["kill_switch"] is False
    assert any("Builder fee: 0.03%" in text for text in data["messages"])


def test_flag_position_does_not_matter():
    for words in (["--json", "status"], ["status", "--json"], ["--json", "status", "--json"]):
        assert cli.parser().parse_args(words).json is True
    assert cli.parser().parse_args(["status"]).json is False


def test_live_commands_keep_every_check(world, config, run):
    path = config("live")
    assert run("run", "--once", "--json", "--config", path)[1]["data"]["mode"] == "dry-run"  # no --live
    assert world.sent == []
    code, data = run("run", "--live", "--once", "--json", "--config", path)
    assert code == 0 and data["data"]["mode"] == "live"
    bot_position(world)
    code, data = run("flatten", "--json", "--config", path)
    assert (code, data["error_code"]) == (2, "CONFIRMATION_REQUIRED") and world.order_actions() == []
    assert data["data"]["positions"] == [{"coin": "BTC", "size": 0.001}] and data["data"]["confirmed"] is False
    code, data = run("kill", "--json", "--config", path)
    assert code == 0 and data["data"]["no_open_orders_confirmed"] is True and state.kill_file().exists()
    code, data = run("run", "--live", "--once", "--json", "--config", path)
    assert (code, data["error_code"]) == (1, "KILL_SWITCH_ON") and "Ask the user" in data["next_step"]
    code, data = run("flatten", "--confirm", "--json", "--config", path)
    assert code == 0 and data["data"]["all_closed"] is True and world.order_actions()[0]["r"] is True
    code, data = run("resume", "--json", "--config", path)
    assert code == 0 and data["data"]["kill_switch"] is False and not state.kill_file().exists()


def test_feed(monkeypatch, tmp_path, run):
    rows = [
        {"addr": LEADER, "style": "swing", "pnl_90d": 5, "max_dd": 0.1},
        {"addr": ACCOUNT, "style": "scalp"}, {"addr": AGENT, "style": "intraday", "pnl_90d": "0x" + "ab" * 32},
    ]  # fmt: skip
    monkeypatch.setattr(cli, "http_json", lambda url: {"schema_version": 1, "data_ts": 1_790_000_000, "wallets": rows})
    wallets = run("feed", "--json", "--config", tmp_path / "none.toml")[1]["data"]["wallets"]
    assert [w["address"] for w in wallets] == [LEADER, AGENT] and wallets[0]["pnl_90d_usd"] == 5
    assert wallets[1]["pnl_90d_usd"] == "[REDACTED]"  # anything that looks like a key is hidden


# Errors


@pytest.mark.parametrize("words", [["status"], ["run", "--once"], ["resume"], ["flatten"]])
def test_missing_config(tmp_path, run, words):
    code, data = run(*words, "--json", "--config", tmp_path / "none.toml")
    assert (code, data["command"], data["error_code"]) == (1, words[0], "CONFIG_NOT_FOUND")


def test_kill_switches_on_before_a_broken_config_is_read(tmp_path, run):
    code, data = run("kill", "--json", "--config", tmp_path / "none.toml")
    assert (code, data["error_code"], data["data"]["kill_switch"]) == (1, "CONFIG_NOT_FOUND", True)
    assert state.kill_file().exists() and "Kill switch is ON" in data["data"]["messages"][0]


def test_error_codes(world, config, run, monkeypatch):
    path = config("live")  # no live history yet
    assert run("flatten", "--json", "--config", path)[1]["error_code"] == "STATE_ERROR"
    path = config()
    assert run("run", "--live", "--json", "--config", path)[1]["error_code"] == "LIVE_REFUSED"
    Path(path).write_text("mode = 5")
    assert run("status", "--json", "--config", path)[1]["error_code"] == "CONFIG_ERROR"
    path = config("live", key="0x" + "22" * 32)
    assert run("run", "--live", "--once", "--json", "--config", path)[1]["error_code"] == "KEY_REFUSED"
    path = config("live")
    world.agents = []
    code, data = run("run", "--live", "--once", "--json", "--config", path)
    assert data["error_code"] == "LIVE_REFUSED" and "connect.html" in data["message"] and world.sent == []
    path = config()
    with state.file_lock(cli.account_name(load_config(Path(path)), False)):
        assert run("run", "--once", "--json", "--config", path)[1]["error_code"] == "ALREADY_RUNNING"
    for error, code, status in (
        (cli.ApiError("HTTP 500"), "API_ERROR", 1), (ModuleNotFoundError("x", name="coincurve"), "MISSING_DEPENDENCY", 1),
        (KeyboardInterrupt(), "INTERRUPTED", 130), (OSError("0x" + "ab" * 32), "INTERNAL_ERROR", 1),
        (cli.StateError("key 0x" + "ab" * 32), "STATE_ERROR", 1),
    ):  # fmt: skip
        monkeypatch.setattr(cli, "load", lambda args, error=error: (_ for _ in ()).throw(error))
        found, data = run("status", "--json", "--config", path)
        assert (found, data["error_code"]) == (status, code) and "abab" not in json.dumps(data)


def test_a_failed_run_is_an_error(world, config, run, monkeypatch):
    monkeypatch.setattr(Engine, "tick", lambda self: 1 / 0)
    code, data = run("run", "--once", "--json", "--config", config())
    assert (code, data["error_code"]) == (1, "RUN_FAILED") and data["data"]["positions"] == []


@pytest.mark.parametrize("words", [[], ["stauts"], ["status", "--jsn"], ["init", "--account"], ["kill", "--wait", "soon"]])
def test_usage_errors_never_echo_the_input(run, words):
    code, data = run("--json", *words)
    assert (code, data["error_code"]) == (2, "USAGE_ERROR")
    code, data = run("--json", *words, "0x" + "ab" * 32)
    assert code in (1, 2) and "abab" not in json.dumps(data)


def test_help_and_version_are_json_too(run):
    assert run("--version", "--json")[1]["data"]["text"] == cli.__version__
    assert "--once" in run("run", "--help", "--json")[1]["data"]["text"]


def test_stray_output_and_logs_stay_off_stdout(config, tmp_path):
    """In a real process, with real logging and a dependency that prints."""
    code = (
        "import sys, pathlib; from hypertape_copy import cli, state; state.DATA_DIR = pathlib.Path(sys.argv[2]);"
        "cli._agent_status = lambda config: (print('noise'), cli.log.warning('careful'));"
        "sys.exit(cli.main(['status', '--json', '--config', sys.argv[1]]))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, config(), str(tmp_path / "data")], check=False, capture_output=True, text=True,
        timeout=20, env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    assert done.returncode == 0 and json.loads(done.stdout)["ok"] is True
    assert "noise" in done.stderr and "careful" in done.stderr


def test_text_mode_is_unchanged_after_json(world, config, run, capsys):
    path = config()
    run("status", "--json", "--config", path)
    assert cli.main(["status", "--config", path]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Mode: dry-run on mainnet\n") and "{" not in out


def test_redaction_keeps_the_json_valid():
    text = output.success("x", {"seed": "abc", "note": 'secret="hunter2", next', "n": D("0.10"), "big": D(200)})
    assert json.loads(text)["data"] == {"seed": "abc", "note": 'secret="[REDACTED]", next', "n": 0.1, "big": 200}


# Schema


def test_schema_describes_every_command_and_flag(run):
    code, data = run("schema")
    assert code == 0 and data == run("schema", "--json")[1]
    result = data["data"]
    assert tuple(result["commands"]) == cli.COMMANDS == tuple(schema.EFFECTS)
    for name, command in result["commands"].items():
        flags = {flag for item in command["flags"] for flag in item["flags"]}
        assert {"--json", "--config"} <= flags
        shown = set(re.findall(r"--[a-z][a-z-]+", run(name, "--help", "--json")[1]["data"]["text"]))
        assert flags <= shown, name
    flags = {f["flags"][0]: f for f in result["commands"]["init"]["flags"]}
    assert flags["--direction"]["choices"] == ["copy", "fade"] and flags["--stop-loss-pct"]["default"] is None
    settings = result["config"]["settings"]
    assert settings["direction"]["default"] == "copy" and settings["stop_loss_pct"]["default"] is None
    assert (settings["take_profit_pct"]["minimum"], settings["take_profit_pct"]["maximum"]) == (1, 500)
    assert flags["--leader"]["repeatable"] is True and flags["--testnet"]["type"] == "flag"
    assert result["commands"]["run"]["ask_user_first"] and "--live" in result["commands"]["run"]["sends_orders"]
    assert result["fee"]["builder_address"] == BUILDER_ADDRESS and result["fee"]["builder_fee_per_live_fill"] == "0.03%"
    assert "main wallet" in result["safety"][0]
    assert result["json_output"]["error_codes"] == output.NEXT_STEPS


def test_schema_covers_the_whole_config(tmp_path):
    """Every setting is there, with the bounds that the parser really enforces."""
    assert set(schema.SETTINGS) == {f.name for f in fields(Config)} - {"path", "limits"}
    assert set(schema.LIMITS) == {f.name for f in fields(Limits)}
    for table, prefix in ((schema.SETTINGS, ""), (schema.LIMITS, "[limits]\n")):
        for name, (kind, low, high, _) in table.items():
            if low is None:
                continue
            step = D(1) if kind == "integer" else D("0.0001")
            for value in (low, high):
                parse_config(f"{prefix}{name} = {value}", tmp_path / "c.toml")
            for value in (D(low) - step, D(high) + step):
                with pytest.raises(ConfigError):
                    parse_config(f"{prefix}{name} = {value}", tmp_path / "c.toml")


# Documents for agents


def test_skill_format():
    text = (ROOT / "skills/copyharbor/SKILL.md").read_text(encoding="utf-8")
    head = text.split("---\n")[1]
    values = dict(line.split(": ", 1) for line in head.splitlines())
    assert values["name"] == "copyharbor" and 1 <= len(values["description"]) <= 1024
    assert len(values["compatibility"]) <= 500 and text.count("\n") < 500


@pytest.mark.parametrize("name", ["AGENTS.md", "skills/copyharbor/SKILL.md"])
def test_agent_documents_are_true(name):
    import hypertape_mcp as mcp

    text = (ROOT / name).read_text(encoding="utf-8")
    assert re.search(r"\*\*Never ask for[^*]*main wallet", text)
    assert "https://copy.tgharbor.fyi/mcp" in text and "https://copy.tgharbor.fyi/app/?wallets=" in text
    assert set(re.findall(r"hyperliquid_\w+", text)) <= mcp.TOOLS.keys()
    for link in re.findall(r"\]\(([^)#]+)\)", text):
        assert link.startswith("https://") or (ROOT / name).parent.joinpath(link).is_file(), link
    for line in re.findall(r"^hypertape-copy .*$", text, re.MULTILINE):
        words = shlex.split(line, comments=True)[1:]
        cli.parser().parse_args(words)


def test_new_modules_are_packaged():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    modules = project["tool"]["setuptools"]["py-modules"]
    assert set(modules) == {path.stem for path in ROOT.glob("*.py")}
