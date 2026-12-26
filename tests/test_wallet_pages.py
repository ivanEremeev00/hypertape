"""The wallet page generator, run on a fixture feed. No network."""

import json
import re
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

from hypertape_copy.constants import BUILDER_FEE_TENTHS_BP, DEFAULT_TAKER_RATE

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import generate_wallet_pages as pages

SITE = "https://hypertape.tgharbor.fyi"
LOC = "{http://www.sitemaps.org/schemas/sitemap/0.9}loc"


def address(number: int) -> str:
    return f"0x{number:040x}"


def wallet(number: int, **changes) -> dict:
    row = {
        "addr": address(number), "rank": number, "style": "swing", "score": 100.0 - number, "av": 1_500_000.0,
        "pnl_30d": 20_000.0, "pnl_90d": 100_000.0, "max_dd": 0.1234, "turnover_30d": 40.0, "fills_day": 12.5,
        "median_hold_min": 600.0, "open_positions": [],
    }  # fmt: skip
    return {**row, **changes}


def feed(*wallets: dict, **changes) -> dict:
    counts = {"total": 76, "swing": 15, "intraday": 33, "scalp": 28}
    return {"schema_version": 1, "data_ts": 1798326000, "counts": counts, "wallets": list(wallets), **changes}


@pytest.fixture
def docs(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{SITE}/</loc><lastmod>2026-01-02</lastmod></url>"
        f"<url><loc>{SITE}/custom.html</loc><lastmod>2026-01-03</lastmod></url></urlset>"
    )
    (folder / "llms.txt").write_text("# HyperTape\n\n## Tools\n\n- one\n")
    return folder


def generate(docs: Path, data: dict, limit: int = 20) -> list[str]:
    source = docs.parent / "wallets.json"
    source.write_text(json.dumps(data))
    return pages.generate(source, docs, limit)


def page(docs: Path, number: int = 1) -> str:
    return (docs / "wallets" / f"{address(number)}.html").read_text(encoding="utf-8")


def test_writes_the_top_wallets_by_score(docs):
    names = generate(docs, feed(*(wallet(n) for n in (3, 1, 2))), limit=2)
    assert names == [f"{address(1)}.html", f"{address(2)}.html", "index.html"]
    assert sorted(path.name for path in (docs / "wallets").iterdir()) == names
    index = (docs / "wallets/index.html").read_text()
    assert index.index(address(1)) < index.index(address(2)) and address(3) not in index


def test_page_content(docs):
    generate(docs, feed(wallet(1)))
    html = page(docs)
    assert "<title>Is 0x0000...0001 Copyable on Hyperliquid? | HyperTape</title>" in html
    assert f'<link rel="canonical" href="{SITE}/wallets/{address(1)}.html">' in html
    assert f'<body data-wallet="{address(1)}">' in html
    for text in (
        "+$100.0K",
        "+$20.0K",
        "$1.50M",
        "12.3%",
        "10.0 hours",
        "12.5",
        "Swing",
        "26 December 2026, 23:00 UTC",
    ):
        assert text in html, text
    assert f"uv run hypertape-copy init --follow {address(1)} &amp;&amp; uv run hypertape-copy run" in html
    assert "do not predict returns" in html and "0.03% per fill" in html
    markup = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.DOTALL)[1])
    assert markup["itemListElement"][2]["name"] == "0x0000...0001"


def test_fee_estimate_uses_the_rates_of_the_bot(docs):
    assert pytest.approx(float(DEFAULT_TAKER_RATE)) == pages.TAKER_RATE
    assert pytest.approx(BUILDER_FEE_TENTHS_BP / 100_000) == pages.BUILDER_RATE
    generate(docs, feed(wallet(1)))  # 40 x 0.075%
    assert "about 3.0% of your equity a month" in page(docs)


def test_missing_data_is_never_shown_as_zero(docs):
    empty = dict.fromkeys(("av", "pnl_30d", "pnl_90d", "max_dd", "turnover_30d", "fills_day", "median_hold_min"))
    generate(docs, feed(wallet(1, **empty), wallet(2, fills_day=0.0, median_hold_min=None)))
    first = page(docs, 1)
    assert first.count("<dd>—") == 7 and not re.search(r"\b(None|nan)\b", first)
    assert "none seen" in page(docs, 2) and "held no fills" in page(docs, 2)


@pytest.mark.parametrize("rate, text", [(85.0, "HFT noise"), (25.0, "borderline scalper")])
def test_fast_wallets_carry_a_warning(docs, rate, text):
    generate(docs, feed(wallet(1, style="intraday", fills_day=rate)))
    assert text in page(docs)
    assert ("Only with care" in page(docs)) == (rate >= 80)


def test_hostile_rows_are_skipped(docs):
    bad = [
        wallet(2, addr='0x"><script>alert(1)</script>'), wallet(3, addr="../../etc/passwd"), wallet(4, style="scalp"),
        wallet(5, style="<b>"), wallet(6, score="1<2"), wallet(7, rank=None), wallet(8, addr=None), "row", None,
    ]  # fmt: skip
    names = generate(docs, feed(wallet(1, pnl_90d="<script>", av=True), *bad, wallet(1)))
    assert names == [f"{address(1)}.html", "index.html"]
    assert "alert(1)" not in page(docs) and page(docs).count("<script") == 3


def test_sitemap_and_llms_keep_other_entries_and_rerun_cleanly(docs):
    generate(docs, feed(wallet(1), wallet(2)))
    generate(docs, feed(wallet(2), wallet(3)))
    root = ElementTree.parse(docs / "sitemap.xml").getroot()
    found = {node.findtext(LOC): node[1].text for node in root}
    assert found[f"{SITE}/"] == "2026-01-02" and found[f"{SITE}/custom.html"] == "2026-01-03"
    assert {SITE + path for path in pages.STATIC_PAGES} < set(found)
    reports = {url for url in found if "/wallets/" in url}
    assert reports == {f"{SITE}/wallets/", *(f"{SITE}/wallets/{address(n)}.html" for n in (2, 3))}
    assert not (docs / "wallets" / f"{address(1)}.html").exists()

    guide = (docs / "llms.txt").read_text()
    assert guide.startswith("# HyperTape\n\n## Tools\n\n- one\n") and guide.count("## Wallet reports") == 1
    assert address(1) not in guide and address(3) in guide
    before = {path: path.read_bytes() for path in docs.rglob("*") if path.is_file()}
    generate(docs, feed(wallet(2), wallet(3)))
    assert before == {path: path.read_bytes() for path in docs.rglob("*") if path.is_file()}


def test_llms_section_in_the_middle_is_replaced_in_place(docs):
    (docs / "llms.txt").write_text("# A\n\n## Wallet reports\n\nold\n\n## After\n\n- kept\n")
    generate(docs, feed(wallet(1)))
    guide = (docs / "llms.txt").read_text()
    assert "old" not in guide and guide.endswith("\n\n## After\n\n- kept\n")


@pytest.mark.parametrize(
    "data",
    [
        [], feed(), feed(wallet(1), schema_version=2), feed(wallet(1), data_ts=None), feed(wallet(1), counts={}),
        feed(wallet(1, style="scalp")),
    ],
)  # fmt: skip
def test_bad_feed_changes_nothing(docs, data, capsys):
    source = docs.parent / "wallets.json"
    source.write_text(json.dumps(data))
    before = (docs / "sitemap.xml").read_bytes()
    assert pages.main(["--input", str(source), "--docs", str(docs)]) == 1
    assert "Error:" in capsys.readouterr().err
    assert before == (docs / "sitemap.xml").read_bytes() and not (docs / "wallets").exists()


def test_missing_input(docs, capsys):
    assert pages.main(["--input", str(docs / "none.json"), "--docs", str(docs)]) == 1
    assert "Cannot read" in capsys.readouterr().err
