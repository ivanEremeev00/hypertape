#!/usr/bin/env python3
"""Check this repository for common supply-chain tricks. Standard library only, no network access.

    python3 scripts/verify_supply_chain.py

It exits 0 when every check passes. Otherwise it prints file:line for each problem and exits 1.

  1. lockfile    Every download in uv.lock comes from PyPI over HTTPS and is pinned by SHA-256.
  2. hidden text No source file pushes code off screen with whitespace or uses invisible characters.
  3. copy bot    src/hypertape_copy names no unexpected host and runs no dynamic code or shell.
  4. connect     The script in docs/connect.html is the one its content security policy allows.

This is a set of heuristics. It finds known tricks, it does not prove that code is safe, and it does
not look inside the dependencies. It also ships with the code it checks, so read it before you rely
on it. SECURITY.md has commands that do part of the same job without this file.
"""

from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import io
import re
import subprocess
import sys
import tokenize
import unicodedata
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

LOCK_HOSTS = {"files.pythonhosted.org", "pypi.org"}

SOURCE_SUFFIXES = {".py", ".js", ".cjs", ".mjs", ".html", ".css", ".sh", ".yml", ".yaml", ".toml"}
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", "build", "dist"}
MAX_SPACES = 100

BOT = "src/hypertape_copy"
# Hosts the bot may name, with the path prefix that is allowed on shared hosts.
BOT_HOSTS = {
    "api.hyperliquid.xyz": "",
    "api.hyperliquid-testnet.xyz": "",
    "hypertape.tgharbor.fyi": "",
    "github.com": "/ivanEremeev00/hypertape",
    "t.me": "/HyperTapeHL",  # the channel, and the bot @HyperTapeHLBot
}
# Documentation links. Allowed in comments only, where nothing can request them.
COMMENT_HOSTS = {"hyperliquid.gitbook.io": "/hyperliquid-docs/"}
# Everything the bot imports. A new name here deserves a close look in review.
BOT_IMPORTS = {
    "argparse", "collections", "contextlib", "dataclasses", "datetime", "decimal", "fcntl", "hashlib", "json",
    "logging", "math", "os", "pathlib", "pwd", "random", "re", "secrets", "signal", "sqlite3", "stat", "sys",
    "threading", "time", "tomllib", "typing", "urllib",
    "coincurve", "msgpack", "tomli", "websocket",
}  # fmt: skip
DYNAMIC_NAMES = {"eval", "exec", "compile", "__import__", "__builtins__", "globals", "locals", "vars"}
OS_COMMANDS = re.compile(r"system|popen|startfile|fork|forkpty|exec[lv]p?e?|spawn[lv]p?e?|posix_spawnp?")

CONNECT_PAGE = "docs/connect.html"
CONNECT_HOSTS = {"https://api.hyperliquid.xyz", "https://api.hyperliquid-testnet.xyz"}

URL = re.compile(r"""([A-Za-z][A-Za-z0-9+.-]*)?://[^\s"'`<>\\]*""")
WHITESPACE_RUN = re.compile(rf"[^\S\r\n]{{{MAX_SPACES},}}(?=\S)")


class Problem(NamedTuple):
    path: str
    line: int
    text: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.text}"


def source_files(root: Path) -> list[str]:
    """Files git tracks or would add. Falls back to a directory walk in a downloaded archive."""
    if (root / ".git").exists():
        command = ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        names = subprocess.run(command, capture_output=True, check=True).stdout.decode("utf-8", "surrogateescape")
        found = set(filter(None, names.split("\0")))
    else:
        found = {path.relative_to(root).as_posix() for path in root.rglob("*")}
    return sorted(
        name for name in found
        if (root / name).is_file() and not SKIP_DIRS.intersection(Path(name).parts)
    )  # fmt: skip


def read(root: Path, name: str) -> tuple[str, list[Problem]]:
    raw = (root / name).read_bytes()
    try:
        return raw.decode("utf-8"), []
    except UnicodeDecodeError as error:
        line = raw.count(b"\n", 0, error.start) + 1
        return raw.decode("utf-8", "replace"), [Problem(name, line, "not valid UTF-8 text")]


def host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def check_lockfile(root: Path, name: str = "uv.lock") -> list[Problem]:
    if not (root / name).is_file():
        return []
    text, problems = read(root, name)
    for number, line in enumerate(text.split("\n"), 1):
        urls = [match.group() for match in URL.finditer(line)]
        for url in urls:
            if not url.startswith("https://"):
                problems.append(Problem(name, number, f"package URL is not HTTPS: {url}"))
            elif host_of(url) not in LOCK_HOSTS or urlsplit(url).netloc not in LOCK_HOSTS:
                problems.append(Problem(name, number, f"package URL outside PyPI: {url}"))
        if re.search(r"\burl\s*=", line) and not re.search(r'\bhash\s*=\s*"sha256:[0-9a-f]{64}"', line):
            problems.append(Problem(name, number, "download without a SHA-256 hash"))
        for kind, value in re.findall(r'\b(registry|git|path|directory|url)\s*=\s*"([^"]*)"', line):
            if kind in ("git", "path", "directory") or "://" not in value:
                problems.append(Problem(name, number, f"package source is not the PyPI registry: {kind} = {value}"))
    return problems


def is_hidden(char: str) -> bool:
    """Bidirectional controls, zero-width and other invisible characters, and most variation selectors."""
    code = ord(char)
    return (
        unicodedata.category(char) == "Cf"  # includes U+200B-200F, U+202A-202E, U+2066-2069 and U+FEFF
        or 0xFE00 <= code <= 0xFE0E  # U+FE0F is left out because ordinary emoji use it
        or 0xE0100 <= code <= 0xE01EF
    )


def check_hidden_text(root: Path, names: list[str]) -> list[Problem]:
    problems = []
    for name in names:
        if Path(name).suffix.lower() not in SOURCE_SUFFIXES and Path(name).name != "Dockerfile":
            continue
        text, bad = read(root, name)
        problems += bad
        for number, line in enumerate(text.split("\n"), 1):
            if run := WHITESPACE_RUN.search(line):
                width = run.end() - run.start()
                problems.append(Problem(name, number, f"code hidden behind {width} spaces: {line[run.end() :][:60]!r}"))
            for column, char in enumerate(line):
                if is_hidden(char) and not (char == "\ufeff" and number == 1 and column == 0):
                    label = unicodedata.name(char, "unnamed")
                    problems.append(Problem(name, number, f"invisible character U+{ord(char):04X} {label}"))
    return problems


def allowed(url: str, hosts: dict[str, str]) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    prefix = hosts.get(parts.netloc)
    if prefix is None or parts.scheme not in ("https", "wss"):
        return False
    if not prefix or prefix.endswith("/"):
        return parts.path.startswith(prefix)
    if parts.netloc == "t.me":
        return parts.path in (prefix, prefix + "Bot")
    return parts.path == prefix or parts.path.startswith(prefix + "/")


def check_code(name: str, text: str) -> list[Problem]:
    try:
        tree = ast.parse(text)
        comments = [t for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type == tokenize.COMMENT]
    except (SyntaxError, ValueError, tokenize.TokenError) as error:
        return [Problem(name, getattr(error, "lineno", None) or 1, f"cannot parse this file: {error}")]

    problems = []

    def add(line: int, message: str) -> None:
        problems.append(Problem(name, line, message))

    for token in comments:
        for match in URL.finditer(token.string):
            if not allowed(match.group().rstrip(".,)"), {**BOT_HOSTS, **COMMENT_HOSTS}):
                add(token.start[0], f"unexpected host in a comment: {match.group()}")

    for node in ast.walk(tree):
        line = getattr(node, "lineno", 1)
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            value = node.value if isinstance(node.value, str) else node.value.decode("latin-1")
            for match in URL.finditer(value):
                if not allowed(match.group(), BOT_HOSTS):
                    add(line, f"unexpected host: {match.group()}")
        elif isinstance(node, ast.Import):
            for item in node.names:
                if item.name.partition(".")[0] not in BOT_IMPORTS:
                    add(line, f"unexpected import: {item.name}")
        elif isinstance(node, ast.ImportFrom) and not node.level:
            if (node.module or "").partition(".")[0] not in BOT_IMPORTS:
                add(line, f"unexpected import: {node.module}")
            elif node.module == "os":
                for item in node.names:
                    if OS_COMMANDS.fullmatch(item.name):
                        add(line, f"runs a system command: os.{item.name}")
        elif isinstance(node, ast.Name) and node.id in DYNAMIC_NAMES:
            add(line, f"dynamic code: {node.id}")
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "os" and OS_COMMANDS.fullmatch(node.attr):
                add(line, f"runs a system command: os.{node.attr}")
            elif node.attr in ("__globals__", "__builtins__", "__subclasses__", "modules"):
                add(line, f"dynamic code: .{node.attr}")
        elif isinstance(node, ast.keyword) and node.arg == "shell":
            add(getattr(node.value, "lineno", 1), "shell argument")
    return problems


def check_bot(root: Path, names: list[str]) -> list[Problem]:
    problems = []
    files = [name for name in names if name.startswith(BOT + "/")]
    if not files:
        return [Problem(BOT, 1, "the copy bot source is missing")]
    for name in files:
        if not name.endswith(".py"):
            problems.append(Problem(name, 1, "only .py files belong here"))
            continue
        text, bad = read(root, name)
        problems += bad + check_code(name, text)
    return problems


def check_connect_page(root: Path, name: str = CONNECT_PAGE) -> list[Problem]:
    if not (root / name).is_file():
        return [Problem(name, 1, "the connect page is missing")]
    page, problems = read(root, name)

    def line(position: int) -> int:
        return page.count("\n", 0, position) + 1

    policy = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', page)
    if not policy:
        return [*problems, Problem(name, 1, "no content security policy")]
    rules = {rule.split()[0]: rule.split()[1:] for rule in policy[1].split(";") if rule.strip()}
    scripts = list(re.finditer(r"<script\b([^>]*)>(.*?)</script\s*>", page, re.DOTALL | re.IGNORECASE))
    expected = []
    for script in scripts:
        if script[1].strip():
            problems.append(Problem(name, line(script.start()), f"unexpected script attributes:{script[1]}"))
        digest = base64.b64encode(hashlib.sha256(script[2].encode()).digest()).decode()
        expected.append(f"'sha256-{digest}'")
        if expected[-1] not in rules.get("script-src", []):
            problems.append(
                Problem(name, line(script.start()), f"script does not match its policy, it is {expected[-1]}")
            )
    where = line(policy.start())
    if sorted(rules.get("script-src", [])) != sorted(expected):
        problems.append(Problem(name, where, "script-src must list exactly the hash of the page's own script"))
    if rules.get("default-src") != ["'none'"]:
        problems.append(Problem(name, where, "default-src must be 'none'"))
    if set(rules.get("connect-src", [])) != CONNECT_HOSTS:
        problems.append(Problem(name, where, "connect-src must list only the two Hyperliquid API hosts"))
    return problems


def run(root: Path) -> list[tuple[str, list[Problem]]]:
    names = source_files(root)
    return [
        ("lockfile: PyPI over HTTPS only, every download hashed", check_lockfile(root)),
        ("hidden text: no off-screen code, no invisible characters", check_hidden_text(root, names)),
        ("copy bot: expected hosts and imports only, no dynamic code", check_bot(root, names)),
        ("connect page: script matches its content security policy", check_connect_page(root)),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check this repository for common supply-chain tricks.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="repository to check")
    root = parser.parse_args(argv).root
    failed = 0
    for title, problems in run(root):
        print(f"{'FAIL' if problems else 'ok  '} {title}")
        for problem in problems:
            print(f"     {problem}")
        failed += len(problems)
    if not (root / "uv.lock").is_file():
        print("note uv.lock is missing, so no dependency was checked")
    print(f"{failed} problem(s) found." if failed else "All checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
