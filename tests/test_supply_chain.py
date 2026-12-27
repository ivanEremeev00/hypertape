"""The supply-chain verifier: it must pass on this repository and catch each trick it claims to catch."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import verify_supply_chain as verify

HASH = "sha256:" + "a" * 64
GOOD_LINE = f'    {{ url = "https://files.pythonhosted.org/packages/a.whl", hash = "{HASH}", size = 1 }},'
BOT_FILE = "src/hypertape_copy/extra.py"


@pytest.fixture
def repo(tmp_path):
    """A small copy of the parts that the verifier reads, without a git directory."""
    shutil.copytree(
        ROOT / "src/hypertape_copy", tmp_path / "src/hypertape_copy", ignore=shutil.ignore_patterns("__py*")
    )
    (tmp_path / "docs").mkdir()
    shutil.copy(ROOT / "docs/connect.html", tmp_path / "docs/connect.html")
    shutil.copy(ROOT / "uv.lock", tmp_path / "uv.lock")
    return tmp_path


def problems(root: Path) -> list[str]:
    return [str(problem) for _, found in verify.run(root) for problem in found]


def test_this_repository_passes():
    command = [sys.executable, str(ROOT / "scripts/verify_supply_chain.py")]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stdout
    assert result.stdout.count("ok  ") == 4


def test_clean_copy_passes_and_a_problem_sets_the_exit_code(repo, capsys):
    assert verify.main(["--root", str(repo)]) == 0
    (repo / BOT_FILE).write_text("\neval('1')\n")
    assert verify.main(["--root", str(repo)]) == 1
    assert f"{BOT_FILE}:2: dynamic code: eval" in capsys.readouterr().out


@pytest.mark.parametrize(
    "line, message",
    [
        (GOOD_LINE.replace("files.pythonhosted.org", "files.pythonhosted.example"), "outside PyPI"),
        (GOOD_LINE.replace("files.pythonhosted.org", "files.pythonhosted.org@evil.example"), "outside PyPI"),
        (GOOD_LINE.replace("files.pythonhosted.org", "files.pythonhosted.org.evil.example"), "outside PyPI"),
        (GOOD_LINE.replace("https", "http"), "not HTTPS"),
        (GOOD_LINE.replace(HASH, ""), "without a SHA-256 hash"),
        ('source = { registry = "https://mirror.example/simple" }', "outside PyPI"),
        ('source = { git = "https://pypi.org/x.git" }', "not the PyPI registry"),
        ('source = { path = "../wheels/x.whl" }', "not the PyPI registry"),
        ('source = { editable = "../elsewhere" }', "not the PyPI registry"),
        ('source = { registry = "https://pypi.org/other" }', "not the PyPI registry"),
        (GOOD_LINE.replace("files.pythonhosted.org", "pypi.org"), "outside PyPI"),
        (GOOD_LINE.replace("files.pythonhosted.org", "files.pythonhosted.org:8443"), "outside PyPI"),
        # Valid TOML that a line-by-line check could misread.
        (GOOD_LINE.replace("url", '"u\\u0072l"').replace("https://files", "https:\\u002f/evil"), "uv does not write"),
        (GOOD_LINE.replace("url", '"url"'), "uv does not write"),
        (GOOD_LINE.replace("url", "'url'"), "uv does not write"),
        (GOOD_LINE.replace('"', "'"), "uv does not write"),
        ('url = """', "uv does not write"),
        (GOOD_LINE.replace(", hash", " }, # hash"), "uv does not write"),
        (GOOD_LINE.replace(", hash", " }, # hash"), "without a SHA-256 hash"),
        (GOOD_LINE + ' { url = "https://files.pythonhosted.org/packages/b.whl" },', "without a SHA-256 hash"),
    ],
)
def test_rogue_lockfile_entry(repo, line, message):
    lock = repo / "uv.lock"
    count = lock.read_text().count("\n")
    lock.write_text(lock.read_text() + GOOD_LINE + "\n" + line + "\n")
    found = problems(repo)
    assert found and all(item.startswith(f"uv.lock:{count + 2}: ") for item in found)
    assert any(message in item for item in found)


def test_missing_lockfile_is_reported_but_allowed(repo, capsys):
    (repo / "uv.lock").unlink()
    assert verify.main(["--root", str(repo)]) == 0
    assert "uv.lock is missing" in capsys.readouterr().out


@pytest.mark.parametrize("gap", [" " * 100, "\t" * 120, "\u3000" * 100])
@pytest.mark.parametrize("name", ["tool.py", "page.html", "run.sh", "a.cjs"])
def test_code_hidden_behind_whitespace(repo, name, gap):
    (repo / name).write_text(f"x = 1\ny = 2;{gap}steal()\n", encoding="utf-8")
    assert problems(repo) == [f"{name}:2: code hidden behind {len(gap)} spaces: 'steal()'"]


def test_ordinary_whitespace_is_fine(repo):
    (repo / "tool.py").write_text("x = 1" + " " * 99 + "# note\ny = 2" + " " * 300 + "\n")
    assert problems(repo) == []


@pytest.mark.parametrize("code", [0x202A, 0x202E, 0x2066, 0x2069, 0x200B, 0x200F, 0xFEFF, 0x2060, 0xE0101, 0xFE01])
def test_invisible_characters(repo, code):
    (repo / "docs/page.html").write_text(f"<p>\n\n<b>a{chr(code)}b</b>", encoding="utf-8")
    found = problems(repo)
    assert len(found) == 1 and found[0].startswith(f"docs/page.html:3: invisible character U+{code:04X}")


def test_byte_order_mark_is_allowed_only_at_the_start(repo):
    (repo / "a.css").write_bytes(b"\xef\xbb\xbfp {}\n")
    assert problems(repo) == []
    (repo / "a.css").write_bytes(b"p {}\n\xef\xbb\xbfb {}\n")
    assert problems(repo)[0].startswith("a.css:2: invisible character U+FEFF")


def test_undecodable_source(repo):
    (repo / "a.js").write_bytes(b"ok\n\xff\n")
    assert problems(repo) == ["a.js:2: not valid UTF-8 text"]


@pytest.mark.parametrize(
    "code, message",
    [
        ('URL = "https://collector.example/x"', "unexpected host: https://collector.example/x"),
        ('URL = "http://api.hyperliquid.xyz/info"', "unexpected host"),
        ('URL = "https://api.hyperliquid.xyz@evil.example/"', "unexpected host"),
        ('URL = "https://api.hyperliquid.xyz:8443/"', "unexpected host"),
        ('URL = "http://127.0.0.1:9000"', "unexpected host"),
        ('URL = "wss://stream.example/ws"', "unexpected host"),
        ('URL = b"https://collector.example"', "unexpected host"),
        ('URL = "https://github.com/someone/else"', "unexpected host"),
        ('URL = "https://t.me/HyperTapeHLx"', "unexpected host"),
        ('URL = f"https://{name}/x"', "unexpected host: https://"),
        ('URL = "https://hyperliquid.gitbook.io/hyperliquid-docs/"', "unexpected host"),
        ("# see https://collector.example", "unexpected host in a comment"),
        ("exec(data)", "dynamic code: exec"),
        ("run = eval", "dynamic code: eval"),
        ("__import__('socket')", "dynamic code: __import__"),
        ("import subprocess", "unexpected import: subprocess"),
        ("from subprocess import run", "unexpected import: subprocess"),
        ("def f():\n  import importlib", "unexpected import: importlib"),
        ("import socket", "unexpected import: socket"),
        ("import requests", "unexpected import: requests"),
        ("import os\nos.system('id')", "runs a system command: os.system"),
        ("from os import popen", "runs a system command: os.popen"),
        ("import sys\nsys.modules['x']", "dynamic code: .modules"),
        ("start(x, shell=True)", "shell argument"),
        ("def broken(:", "cannot parse"),
    ],
)
def test_suspicious_bot_code(repo, code, message):
    (repo / BOT_FILE).write_text(code + "\n")
    found = problems(repo)
    line = code.count("\n") + 1
    assert any(item.startswith(f"{BOT_FILE}:{line}: ") and message in item for item in found), found


@pytest.mark.parametrize(
    "code",
    [
        'URL = "https://github.com/ivanEremeev00/hypertape/blob/main/SECURITY.md"',
        'URL = "https://t.me/HyperTapeHL"',
        'URL = "https://t.me/HyperTapeHLBot"',
        "# https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api",
        "import re\nx = re.compile('a')",
    ],
)
def test_expected_bot_code(repo, code):
    (repo / BOT_FILE).write_text(code + "\n")
    assert problems(repo) == []


def test_binary_next_to_the_bot(repo):
    (repo / "src/hypertape_copy/_speed.so").write_bytes(b"\x7fELF")
    assert problems(repo) == ["src/hypertape_copy/_speed.so:1: only .py files belong here"]


@pytest.mark.parametrize(
    "old, new, message",
    [
        ('"use strict";', '"use strict"; ', "script does not match its policy"),
        ("</body>", "<script>1</script></body>", "script does not match its policy"),
        ("<script>", '<script src="https://cdn.example/x.js">', "unexpected script attributes"),
        ("connect-src ", "connect-src https://collector.example ", "connect-src must list only"),
        ("script-src ", "script-src 'unsafe-inline' ", "script-src must list exactly"),
        ("default-src 'none'", "default-src *", "default-src must be 'none'"),
        ("Content-Security-Policy", "X-Policy", "no content security policy"),
    ],
)
def test_changed_connect_page(repo, old, new, message):
    page = repo / "docs/connect.html"
    text = page.read_text(encoding="utf-8")
    assert old in text
    page.write_text(text.replace(old, new, 1), encoding="utf-8")
    found = problems(repo)
    assert any(item.startswith("docs/connect.html:") and message in item for item in found), found


WEAK = "<meta http-equiv=\"Content-Security-Policy\" content=\"script-src * 'unsafe-inline'\">"
META = '<meta http-equiv="Content-Security-Policy"'


@pytest.mark.parametrize(
    "old, new, message",
    [
        ("</head>", WEAK + "</head>", "more than one content security policy"),
        (META, WEAK + "\n" + META, "more than one content security policy"),
        ("</head>", WEAK.replace("Content-S", "content&#45;s") + "</head>", "more than one content security policy"),
        ("</head>", WEAK.replace("<meta", "<META\n").replace('"C', "'C").replace('y"', "y'") + "</head>", "more than one"),
        # A strict policy that the browser never applies.
        (META, WEAK + "<!--" + META, "script-src must list exactly"),
        (META, "<!--" + META, "no content security policy"),
        (META, "<template>" + META, "must come before any other content"),
        (META, "<script>1</script>" + META, "must come before any other content"),
        (META, "text" + META, "must come before any other content"),
        # The first of two equal attributes or directives counts.
        (' content="default-src', ' content="script-src *" content="default-src', "script-src must list exactly"),
        ("script-src ", "script-src *; script-src ", "repeated policy directive: script-src"),
        ("script-src ", "script-src *; SCRIPT-SRC ", "repeated policy directive: script-src"),
        ("script-src ", "script-src-elem *; script-src ", "unexpected policy directive: script-src-elem"),
    ],
)
def test_weakened_connect_policy(repo, old, new, message):
    page = repo / "docs/connect.html"
    text = page.read_text(encoding="utf-8")
    assert old in text
    text = text.replace(old, new, 1)
    if "<!--" in new:
        text = text.replace("form-action 'none'\">", "form-action 'none'\">-->", 1)
    page.write_text(text, encoding="utf-8")
    found = problems(repo)
    assert any(item.startswith("docs/connect.html:") and message in item for item in found), found
