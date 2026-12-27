"""The static site: links, metadata, and the shared script against the Python code it mirrors."""

import base64
import hashlib
import json
import random
import re
import shutil
import subprocess
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree

import pytest

from copyability import analyze_fills
from hypertape_copy.cli import parser
from hypertape_copy.config import Limits, parse_config
from hypertape_copy.constants import BUILDER_ADDRESS, MAX_LEADERS
from hypertape_copy.engine import MIN_LEADER_EQUITY

DOCS = Path(__file__).resolve().parents[1] / "docs"
SITE = "https://hypertape.tgharbor.fyi"
APP = "https://copy.tgharbor.fyi"  # CopyHarbor, where docs/index.html redirects
PAGES = sorted(DOCS.rglob("*.html"))
INDEXED = [path for path in PAGES if path.name != "connect.html"]
# Sections of the old home page that other pages link to. docs/index.html forwards them to the live site.
FORWARDED = {"copy-bot", "leaderboard", "mcp", "verify"}
WALLETS = ["0x" + "Ab" * 20, "0x" + "12" * 20]


def run_js(expression: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    script = json.dumps(str(DOCS / "assets/hypertape.js"))
    code = f"const H = require({script}); console.log(JSON.stringify({expression}))"
    # Through stdin, because the samples are longer than a command line may be.
    result = subprocess.run([node, "-"], input=code, capture_output=True, text=True, check=True, timeout=20)
    return json.loads(result.stdout)


def name(path: Path) -> str:
    return path.relative_to(DOCS).as_posix()


def url_path(path: Path) -> str:
    return "/" + name(path).removesuffix("index.html")


def target(link: str) -> Path:
    path = urlsplit(link).path
    return DOCS / (path.lstrip("/") + ("index.html" if path.endswith("/") else ""))


def samples() -> list[list[dict]]:
    rng = random.Random(7)
    actions = ["Open Long", "Close Long", "Open Short", "Close Short", "Long > Short", "Short > Long", "Buy"]
    out = [[]]
    for gap in (20_000, 900_000, 5_000_000, 20_000_000, 90_000_000):
        for count in (1, 3, 40, 260):
            time, fills = 1_798_000_000_000, []
            for _ in range(count):
                time += rng.randrange(1, gap)
                pnl = rng.choice(["0.0", "12.5", "-3.25"])
                fills.append({
                    "coin": rng.choice(["BTC", "ETH", "HYPE"]), "time": time, "dir": rng.choice(actions),
                    "closedPnl": pnl, "px": "10", "sz": "2",
                })  # fmt: skip
            out.append(fills)
    return out


def test_browser_score_matches_python():
    data = samples()
    results = run_js(f"{json.dumps(data)}.map((fills) => H.analyzeFills(fills))")
    tiers = set()
    for fills, got in zip(data, results, strict=True):
        want = analyze_fills(fills, 200)
        tiers.add(want["classification"])
        assert (got["tier"], got["score"], got["count"]) == (
            want["classification"], want["copyability_score"], want["fills_analyzed"],
        )  # fmt: skip
        assert round(got["rate"], 2) == pytest.approx(want["fills_per_day"], abs=0.011)
        for mine, theirs in ((got["hold"], want["estimated_hold_minutes"]), (got["winRate"], want["win_rate_pct"])):
            assert (mine is None) == (theirs is None)
            assert mine is None or mine == pytest.approx(theirs, abs=0.011)
    assert len(tiers) == 5  # the samples reach every tier


def test_builder_defaults_match_the_bot():
    limits = run_js("H.LIMITS")
    assert {key: item["value"] for key, item in limits.items()} == {
        key: float(getattr(Limits(), key)) for key in limits
    }
    assert run_js("[H.MAX_LEADERS, H.MIN_EQUITY]") == [MAX_LEADERS, int(MIN_LEADER_EQUITY)]


def test_generated_config_is_accepted_by_the_bot(tmp_path):
    values = {
        "max_order_usd": 40, "max_coin_usd": 80.5, "max_total_usd": 200, "max_leverage": 1.5, "max_daily_loss_usd": 25,
    }  # fmt: skip
    config = parse_config(
        run_js(f"H.configToml({json.dumps(WALLETS)}, {json.dumps(values)})"), tmp_path / "config.toml"
    )
    assert config.mode == "dry-run" and config.feed_leaders == tuple(item.lower() for item in WALLETS)
    assert {key: float(getattr(config.limits, key)) for key in values} == values
    # The extremes the page accepts are inside the bounds of the bot.
    for end in ("min", "max"):
        text = run_js(f"H.configToml([], Object.fromEntries(Object.entries(H.LIMITS).map(([k, v]) => [k, v.{end}])))")
        parse_config(text, tmp_path / "config.toml")


@pytest.mark.parametrize("value", ["NaN", "0", "-5", "1e9", "null", '"100"', "Infinity"])
def test_bad_limits_and_addresses_never_reach_the_config(value):
    attempt = "(() => { try { %s; return 'accepted'; } catch { return 'refused'; } })()"
    changed = (
        f"{{...Object.fromEntries(Object.entries(H.LIMITS).map(([k, v]) => [k, v.value])), max_order_usd: {value}}}"
    )
    assert run_js(attempt % f"H.configToml([], {changed})") == "refused"
    assert run_js(attempt % "H.quickStart(['0x12; rm x'])") == "refused"


def test_quick_start_uses_real_commands():
    lines = run_js(f"H.quickStart({json.dumps(WALLETS)})").split("\n")
    assert len(lines) == 4 and lines[1] == "uv sync --frozen"
    args = parser().parse_args(lines[2].removeprefix("uv run hypertape-copy ").split())
    assert args.command == "init" and args.follow == [item.lower() for item in WALLETS]
    args = parser().parse_args(lines[3].removeprefix("uv run hypertape-copy ").split())
    assert args.command == "run" and not args.live


@pytest.mark.parametrize("path", PAGES, ids=name)
def test_links_and_assets_resolve(path):
    page = path.read_text(encoding="utf-8")
    for link in re.findall(r'(?:href|src)="([^"]+)"', page):
        parts = urlsplit(unescape(link))
        if parts.scheme or parts.path.startswith("/feed/"):
            assert parts.scheme in ("", "https"), link
            continue
        other = path if not parts.path else target(parts.path)
        assert other.is_file(), f"{name(path)} links to {link}"
        if other == DOCS / "index.html" and other != path:
            assert parts.fragment in FORWARDED | {""}, link
        elif parts.fragment and parts.fragment != "mark":
            assert f'id="{parts.fragment}"' in other.read_text(encoding="utf-8"), link


@pytest.mark.parametrize("path", PAGES, ids=name)
def test_pages_load_nothing_from_other_hosts(path):
    page = path.read_text(encoding="utf-8")
    assert not re.search(r'<(?:script|img|iframe)[^>]+src="(?:https?:)?//', page)
    assert not re.search(r'<link rel="(?:stylesheet|preload|preconnect)"[^>]+href="(?:https?:)?//', page)
    assert not re.search(r"@import|url\([\"']?(?:https?:)?//", page)
    ids = re.findall(r'\sid="([^"]+)"', page)
    assert len(ids) == len(set(ids)), "duplicate id"


@pytest.mark.parametrize("path", INDEXED, ids=name)
def test_metadata(path):
    page = path.read_text(encoding="utf-8")
    url = (APP if path == DOCS / "index.html" else SITE) + url_path(path)
    assert f'<link rel="canonical" href="{url}">' in page and f'<meta property="og:url" content="{url}">' in page
    title = unescape(re.search(r"<title>(.*?)</title>", page)[1])
    description = unescape(re.search(r'<meta name="description" content="([^"]+)"', page)[1])
    assert len(title) <= 75 and 70 <= len(description) <= 200
    assert page.count("<h1") == 1 and 'name="viewport"' in page and 'property="og:title"' in page
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.DOTALL):
        json.loads(block)


def test_titles_are_unique():
    titles = [re.search(r"<title>(.*?)</title>", path.read_text(encoding="utf-8"))[1] for path in PAGES]
    assert len(titles) == len(set(titles))


@pytest.mark.parametrize("path", sorted((DOCS / "guides").glob("[!i]*.html")), ids=name)
def test_guides_have_article_and_visible_faq(path):
    page = path.read_text(encoding="utf-8")
    graph = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.DOTALL)[1])["@graph"]
    nodes = {item["@type"]: item for item in graph}
    assert f"<h1>{nodes['Article']['headline']}</h1>" in page
    for question in nodes["FAQPage"]["mainEntity"]:
        assert f"<summary>{question['name']}</summary>\n      <p>{question['acceptedAnswer']['text']}</p>" in page


def test_sitemap_matches_the_files():
    found = [node.text for node in ElementTree.parse(DOCS / "sitemap.xml").findall(".//{*}loc")]
    assert len(found) == len(set(found)) and all(target(url).is_file() for url in found)
    assert {SITE + url_path(path) for path in PAGES} <= set(found)


def test_disclosures_in_the_llms_guide():
    guide = (DOCS / "llms.txt").read_text(encoding="utf-8")
    for text in (BUILDER_ADDRESS, "0.03% per fill", "can lose money"):
        assert text in guide


def test_home_page_redirects_to_the_live_site():
    page = (DOCS / "index.html").read_text(encoding="utf-8")
    assert len(page) < 5_000
    assert page.count('<link rel="canonical" href="https://copy.tgharbor.fyi/">') == 1
    assert re.findall(r'<meta http-equiv="refresh" content="([^"]*)">', page) == ["0; url=https://copy.tgharbor.fyi/"]
    # Without a redirect, these links are all a visitor has.
    assert re.findall(r'<a href="([^"]+)"', page) == [
        APP + "/", APP + "/app/", "https://github.com/ivanEremeev00/hypertape",
    ]  # fmt: skip
    assert {urlsplit(url).netloc for url in re.findall(r"https?://[^\s\"'<>]+", page)} == {
        "copy.tgharbor.fyi", "github.com",
    }  # fmt: skip
    # The policy allows exactly this script, which must run before the refresh drops the query and hash.
    [script] = re.findall(r"<script>(.*?)</script>", page, re.DOTALL)
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"default-src 'none'; script-src 'sha256-{digest}';" in page
    assert page.index("Content-Security-Policy") < page.index("<script>") < page.index('http-equiv="refresh"')


@pytest.mark.parametrize("suffix", ["", "?copy=0x12#copy-bot", "?next=//evil.example#//evil.example"])
def test_home_page_script_keeps_the_query_and_hash(suffix):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    page = (DOCS / "index.html").read_text(encoding="utf-8")
    script = re.search(r"<script>(.*?)</script>", page, re.DOTALL)[1]
    old = json.dumps("https://ivaneremeev00.github.io/hypertape/" + suffix)
    code = f"""const url = new URL({old});
    const location = {{ search: url.search, hash: url.hash, replace: (to) => console.log(to) }};
    {script}"""
    result = subprocess.run([node, "-"], input=code, capture_output=True, text=True, check=True, timeout=20)
    assert result.stdout.strip() == APP + "/" + suffix
