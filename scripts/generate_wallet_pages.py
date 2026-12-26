#!/usr/bin/env python3
"""Write one report page per top copyable wallet, from a wallets.json snapshot. Standard library only.

    python3 scripts/generate_wallet_pages.py [--input wallets.json] [--docs docs] [--limit 20]

It writes docs/wallets/index.html and docs/wallets/<address>.html, removes the pages of wallets that
left the list, and updates docs/sitemap.xml and docs/llms.txt. Same input, same output.
Feed values are validated and escaped before they reach a page.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = Path("/var/www/hypertape/feed/wallets.json")
SITE = "https://hypertape.tgharbor.fyi"
REPO = "https://github.com/ivanEremeev00/hypertape"
ASSETS = "1.3.1"  # changes the asset URLs, so browsers do not keep old files
LIMIT = 20
STYLES = {"swing": "Swing", "intraday": "Intraday"}
ADDRESS = re.compile(r"0x[0-9a-f]{40}")
PAGE_NAME = re.compile(r"0x[0-9a-f]{40}\.html")

# Hyperliquid's base taker fee plus the builder fee. tests/test_wallet_pages.py compares them with the bot.
TAKER_RATE = 0.00045
BUILDER_RATE = 0.0003

# Pages that are not generated here but belong in the sitemap.
STATIC_PAGES = [
    "/",
    "/llms.txt",
    "/connect.html",
    "/guides/",
    "/guides/why-top-hyperliquid-wallets-cant-be-copied.html",
    "/guides/audit-hyperliquid-copy-trading-bot.html",
]
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
LLMS_HEADING = "## Wallet reports"


class SnapshotError(ValueError):
    pass


def number(row: dict, key: str) -> float | None:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def load_snapshot(path: Path) -> dict:
    """Validate the parts of the feed that the pages use."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SnapshotError(f"Cannot read {path}: {error}") from None
    if not isinstance(raw, dict) or raw.get("schema_version") != 1 or not isinstance(raw.get("wallets"), list):
        raise SnapshotError("Unexpected feed format")
    stamp = number(raw, "data_ts")
    if not stamp or stamp < 0:
        raise SnapshotError("The feed has no data timestamp")
    counts = raw.get("counts")
    if not isinstance(counts, dict) or any(
        not isinstance(counts.get(k), int) for k in ("total", "swing", "intraday", "scalp")
    ):
        raise SnapshotError("The feed has no wallet counts")
    wallets, seen = [], set()
    for row in raw["wallets"]:
        if not isinstance(row, dict) or row.get("style") not in STYLES or not isinstance(row.get("addr"), str):
            continue
        address = row["addr"].lower()
        rank, score = number(row, "rank"), number(row, "score")
        if not ADDRESS.fullmatch(address) or address in seen or rank is None or score is None:
            continue
        seen.add(address)
        keys = ("av", "pnl_30d", "pnl_90d", "max_dd", "turnover_30d", "fills_day", "median_hold_min")
        values = {key: number(row, key) for key in keys}
        wallets.append({"addr": address, "style": row["style"], "rank": int(rank), "score": score, **values})
    if not wallets:
        raise SnapshotError("The feed lists no copyable wallet")
    wallets.sort(key=lambda w: (-w["score"], w["rank"]))
    return {"at": datetime.fromtimestamp(stamp, timezone.utc), "counts": counts, "wallets": wallets}


# Formatting


def usd(value: float | None, signed: bool = False) -> str:
    if value is None:
        return "—"
    size = abs(value)
    for limit, suffix, digits in ((1e9, "B", 2), (1e6, "M", 2), (1e3, "K", 1)):
        if size >= limit:
            text = f"${size / limit:.{digits}f}{suffix}"
            break
    else:
        text = f"${size:.0f}"
    return ("−" if value < 0 else "+" if signed and value > 0 else "") + text


def percent(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value * 100:.{digits}f}%"


def hold(minutes: float | None) -> str:
    if minutes is None:
        return "—"
    if minutes < 60:
        return f"{minutes:.0f} min"
    return f"{minutes / 60:.1f} hours" if minutes < 2880 else f"{minutes / 1440:.1f} days"


def fills(value: float | None) -> str:
    return "—" if value is None else "none seen" if value == 0 else f"{value:.1f}"


def day(at: datetime) -> str:
    return f"{at.day} {at:%B %Y}"


def short(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}"


def fee_drag(wallet: dict) -> float | None:
    """Monthly fees as a share of equity when every trade is mirrored in proportion."""
    turnover = wallet["turnover_30d"]
    return None if turnover is None else turnover * (TAKER_RATE + BUILDER_RATE)


# Page parts, shared with the hand-written guides

MARK = "M0 40h9l4.5-18h-9zM13 40h9l7.5-30h-9zM26 40h9l10-40h-9z"


def brand(size: int) -> str:
    return (
        f'<a class="brand" href="/"><svg width="{size}" height="{round(size * 0.89)}" viewBox="0 0 45 40" '
        f'aria-hidden="true"><path fill="#0e7a56" d="{MARK}"/></svg>HyperTape</a>'
    )


def header(current: str = "") -> str:
    links = [("/#leaderboard", "Leaderboard"), ("/#copy-bot", "Copy bot"), ("/#verify", "Verify"),
             ("/guides/", "Guides"), (REPO, "GitHub")]  # fmt: skip
    items = "\n".join(
        f'        <li><a href="{url}"{" aria-current=" + chr(34) + "page" + chr(34) if name == current else ""}>{name}</a></li>'
        for url, name in links
    )
    return f"""\
  <header>
    <nav class="wrap nav" aria-label="Main">
      <ul>
{items}
      </ul>
      {brand(28)}
      <a class="button primary" href="/connect.html">Connect wallet</a>
    </nav>
  </header>"""


FOOTER = f"""\
  <footer>
    <div class="wrap">
      <div class="columns">
        <div>
          {brand(25)}
          <p style="margin-top:10px;max-width:34ch">Open-source copy trading and free wallet data for Hyperliquid.</p>
        </div>
        <div><h2>Copy trading</h2><ul><li><a href="/#leaderboard">Leaderboard</a></li><li><a href="/wallets/">Wallet reports</a></li><li><a href="/#copy-bot">Set up the bot</a></li><li><a href="/connect.html">Connect wallet</a></li></ul></div>
        <div><h2>Trust</h2><ul><li><a href="{REPO}">Source on GitHub</a></li><li><a href="{REPO}/blob/main/SECURITY.md">Security policy</a></li><li><a href="/guides/">Guides</a></li></ul></div>
        <div><h2>Free data</h2><ul><li><a href="https://t.me/HyperTapeHL">Telegram channel</a></li><li><a href="https://t.me/HyperTapeHLBot">Telegram bot</a></li><li><a href="/feed/wallets.json">JSON feed</a></li><li><a href="/#mcp">MCP server</a></li></ul></div>
      </div>
      <p class="small">HyperTape tracks a subset of public Hyperliquid wallets and is not affiliated with Hyperliquid. Data can be delayed. Copy trading can lose money. Nothing here is financial advice.</p>
    </div>
  </footer>"""


def layout(
    path: str, title: str, description: str, body: str, *, data: dict | None = None, current: str = "",
    kind: str = "website", scripts: str = "", attributes: str = "",
) -> str:  # fmt: skip
    markup = ""
    if data:
        # "</" cannot appear inside a script element.
        text = json.dumps(data, ensure_ascii=False, indent=2).replace("</", "<\\/")
        markup = f'  <script type="application/ld+json">\n{text}\n  </script>\n'
    title, description = escape(title), escape(description)
    return f"""\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#faf8f3">
  <title>{title}</title>
  <meta name="description" content="{description}">
  <link rel="canonical" href="{SITE}{path}">
  <link rel="icon" type="image/png" href="/assets/avatar.png">
  <meta property="og:type" content="{kind}">
  <meta property="og:site_name" content="HyperTape">
  <meta property="og:title" content="{title}">
  <meta property="og:description" content="{description}">
  <meta property="og:url" content="{SITE}{path}">
  <meta property="og:image" content="{SITE}/og.png">
  <meta name="twitter:card" content="summary_large_image">
  <link rel="stylesheet" href="/assets/site.css?v={ASSETS}">
{markup}</head>
<body{attributes}>
{header(current)}

{body}

{FOOTER}
{scripts}</body>
</html>
"""


# Wallet pages


def verdict(wallet: dict) -> str:
    rate, held = wallet["fills_day"], wallet["median_hold_min"]
    if wallet["style"] == "swing":
        text = "Probably, by pace. It has a Swing badge, the slowest group HyperTape tracks"
    elif rate is not None and rate >= 80:
        text = "Only with care. It has an Intraday badge, but it is one of the fastest wallets in that group"
    else:
        text = "Possibly. It has an Intraday badge: slow enough to follow, but a late entry costs more than with a swing trader"
    if held is not None:
        text += f". In the recent sample it held a position for {hold(held)} at the median"
    return text + "."


def observations(wallet: dict, total: int) -> list[str]:
    """Plain sentences about this wallet's own numbers, for someone who would copy it."""
    notes = []
    rate, turnover, drag = wallet["fills_day"], wallet["turnover_30d"], fee_drag(wallet)
    if drag is not None and turnover is not None:
        share = percent(drag, 1) if drag >= 0.001 else "less than 0.1%"
        size = f"{turnover:.0f}" if turnover >= 10 else f"{turnover:.1f}"
        notes.append(
            f"<strong>Fees.</strong> It traded {size} times its account value in 30 days. Mirroring all of that in "
            f"proportion would cost about {share} of your equity a month: 0.045% base taker fee plus the 0.03% builder "
            "fee on every fill. Slippage and funding come on top, and your hard limits may copy less."
        )
    if rate == 0:
        notes.append(
            "<strong>Pace.</strong> The recent sample held no fills, so there is no measured hold time. The badge rests "
            "on turnover and drawdown alone. Run the live check before you rely on it."
        )
    elif rate is not None:
        gap = 24 * 60 / rate
        every = (
            f"{gap:.0f} minutes" if gap < 90 else f"{gap / 60:.0f} hours" if gap < 2880 else f"{gap / 1440:.0f} days"
        )
        text = f"<strong>Pace.</strong> {rate:.1f} fills a day is one every {every} on average, and one order can fill in parts."
        if rate >= 80:
            text += " The live check below uses a stricter rule and calls anything from 80 fills a day HFT noise."
        elif rate >= 20:
            text += " The live check below uses a stricter rule and calls anything from 20 fills a day a borderline scalper."
        notes.append(text)
    if wallet["max_dd"] is not None:
        depth = percent(wallet["max_dd"], 0)
        notes.append(
            f"<strong>Drawdown.</strong> Its worst fall in the tracked period was {depth}. A copy in proportion "
            f"would have fallen about as far, before fees."
        )
    pnl_30, pnl_90 = wallet["pnl_30d"], wallet["pnl_90d"]
    if pnl_30 is not None and pnl_90 is not None and pnl_90 > 0 and pnl_30 >= 0.8 * pnl_90:
        notes.append(
            f"<strong>Consistency.</strong> {usd(pnl_30)} of its {usd(pnl_90)} 90-day profit came in the last 30 days, so the "
            f"rank {wallet['rank']} of {total} rests mostly on one month."
        )
    return notes


def stat(name: str, value: str, note: str = "") -> str:
    small = f"<small>{note}</small>" if note else ""
    return f"        <div><dt>{name}</dt><dd>{value}{small}</dd></div>"


def wallet_page(wallet: dict, snapshot: dict) -> str:
    address, at, total = wallet["addr"], snapshot["at"], snapshot["counts"]["total"]
    dotted = f"{address[:6]}...{address[-4:]}"
    style = STYLES[wallet["style"]]
    stats = "\n".join(
        [
            stat("Copyability", style, "hold time and pace"),
            stat("Score", f"{wallet['score']:.2f}", f"rank {wallet['rank']} of {total}, Calmar-style"),
            stat("Max drawdown", percent(wallet["max_dd"])),
            stat("90-day PnL", usd(wallet["pnl_90d"], True)),
            stat("30-day PnL", usd(wallet["pnl_30d"], True)),
            stat("Account value", usd(wallet["av"]), "from the feed"),
            stat("Median hold", hold(wallet["median_hold_min"]), "recent sample"),
            stat("Fills per day", fills(wallet["fills_day"]), "recent sample"),
            stat("Fee cost of copying", percent(fee_drag(wallet)), "of equity a month, estimate"),
        ]
    )
    notes = "\n".join(f"      <li>{note}</li>" for note in observations(wallet, total))
    path = f"/wallets/{address}.html"
    data = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "HyperTape", "item": SITE + "/"},
            {"@type": "ListItem", "position": 2, "name": "Wallet reports", "item": SITE + "/wallets/"},
            {"@type": "ListItem", "position": 3, "name": dotted, "item": SITE + path},
        ],
    }
    body = f"""\
  <main class="article">
    <p class="crumbs"><a href="/wallets/">Wallet reports</a></p>
    <h1>Is {short(address)} copyable?</h1>
    <p class="lede">{verdict(wallet)}</p>
    <div class="snippet"><code id="address">{address}</code><button class="chip" type="button" data-copy="address">Copy address</button></div>

    <dl class="stats">
{stats}
    </dl>
    <p class="meta">Snapshot of {day(at)}, {at:%H:%M} UTC. The score is the 90-day profit divided by peak account value and by the worst drawdown. Past results do not predict returns.</p>

    <h2>What it is doing now</h2>
    <p>Reads the feed and Hyperliquid's public API from your browser. You get the current badge, win rate, open positions and the equity that the copy bot would scale from.</p>
    <button class="button primary" type="button" id="live-check" style="margin-top:18px">Run the live check</button>
    <div class="card" id="live-result" aria-live="polite" hidden></div>

    <h2>What a copier should know</h2>
    <ul>
{notes}
    </ul>

    <h2>Try it on paper</h2>
    <p>After <a href="/#copy-bot">installing the open-source bot</a>, this command sets it up for this wallet and starts a dry-run. It uses live prices and sends no orders.</p>
    <pre class="wrapped" id="command" tabindex="0">uv run hypertape-copy init --follow {address} &amp;&amp; uv run hypertape-copy run</pre>
    <div class="actions" style="margin-top:14px">
      <button class="chip" type="button" data-copy="command">Copy command</button>
      <a href="/?copy={address}#copy-bot">Set limits for it in the config builder</a>
    </div>
    <p>Already have a config? Add the address to <code>feed_leaders</code> instead, because <code>init</code> never overwrites one. Live trading needs your approval on the <a href="/connect.html">connect page</a> and costs 0.03% per fill on top of Hyperliquid's fee.</p>
  </main>"""
    description = (
        f"{style} wallet, rank {wallet['rank']} of {total} on HyperTape. 90-day PnL {usd(wallet['pnl_90d'], True)}, "
        f"max drawdown {percent(wallet['max_dd'])}. See its pace, fee cost and a live check before you copy it."
    )
    scripts = f'  <script src="/assets/hypertape.js?v={ASSETS}"></script>\n  <script src="/assets/wallet.js?v={ASSETS}"></script>\n'
    return layout(
        path, f"Is {dotted} Copyable on Hyperliquid? | HyperTape", description, body, data=data, scripts=scripts,
        attributes=f' data-wallet="{address}"',
    )  # fmt: skip


def index_page(wallets: list[dict], snapshot: dict) -> str:
    counts, at = snapshot["counts"], snapshot["at"]
    copyable = counts["swing"] + counts["intraday"]
    rows = "\n".join(
        f'          <tr><td class="num">#{w["rank"]}</td>'
        f'<td><a class="mono" href="/wallets/{w["addr"]}.html">{short(w["addr"])}</a></td>'
        f'<td><span class="pill{"" if w["style"] == "swing" else " intraday"}">{STYLES[w["style"]]}</span></td>'
        f"<td>{usd(w['pnl_90d'], True)}</td><td>{percent(w['max_dd'])}</td><td>{percent(fee_drag(w))}</td></tr>"
        for w in wallets
    )
    body = f"""\
  <main class="article">
    <h1>Copyable wallet reports</h1>
    <p class="lede">The {len(wallets)} highest-ranked Hyperliquid wallets that trade slowly enough to follow, each with its pace, drawdown and what copying it would cost in fees.</p>
    <p class="meta">Snapshot of {day(at)}. HyperTape tracks {counts["total"]} wallets: {copyable} are copyable and {counts["scalp"]} are left out as too fast. The <a href="/#leaderboard">live leaderboard</a> has all {copyable}.</p>
    <div class="scroll">
      <table>
        <thead><tr><th>Rank</th><th>Wallet</th><th>Style</th><th>90-day PnL</th><th>Max drawdown</th><th>Fees a month</th></tr></thead>
        <tbody>
{rows}
        </tbody>
      </table>
    </div>
    <p>“Fees a month” estimates the cost of mirroring every trade, as a share of your equity: 0.045% base taker fee plus the 0.03% builder fee on each fill, at the wallet's 30-day turnover.</p>
    <p>Gaps in the ranks are wallets that were left out. <a href="/guides/why-top-hyperliquid-wallets-cant-be-copied.html">Why a high rank is not enough</a></p>
  </main>"""
    return layout(
        "/wallets/", "Copyable Hyperliquid Wallets: Reports and Fee Costs | HyperTape",
        f"Reports on the top {len(wallets)} Hyperliquid wallets that are slow enough to copy, with trading pace, "
        "drawdown, 90-day PnL and the monthly fee cost of mirroring each one.",
        body,
    )  # fmt: skip


def update_sitemap(path: Path, wallets: list[dict], date: str) -> None:
    """Keep every existing entry and its date. Replace only the wallet entries."""
    ElementTree.register_namespace("", SITEMAP_NS)
    dates: dict[str, str] = {}
    if path.exists():
        for entry in ElementTree.parse(path).getroot().iterfind(f"{{{SITEMAP_NS}}}url"):
            address = (entry.findtext(f"{{{SITEMAP_NS}}}loc") or "").strip()
            if address and not address.startswith(f"{SITE}/wallets/"):
                dates[address] = (entry.findtext(f"{{{SITEMAP_NS}}}lastmod") or date).strip()
    for page in STATIC_PAGES:
        dates.setdefault(SITE + page, date)
    dates[f"{SITE}/wallets/"] = date
    dates.update({f"{SITE}/wallets/{w['addr']}.html": date for w in wallets})
    root = ElementTree.Element(f"{{{SITEMAP_NS}}}urlset")
    for address, changed in dates.items():
        entry = ElementTree.SubElement(root, f"{{{SITEMAP_NS}}}url")
        ElementTree.SubElement(entry, f"{{{SITEMAP_NS}}}loc").text = address
        ElementTree.SubElement(entry, f"{{{SITEMAP_NS}}}lastmod").text = changed
    ElementTree.indent(root)
    text = ElementTree.tostring(root, encoding="unicode")
    path.write_text(f'<?xml version="1.0" encoding="UTF-8"?>\n{text}\n', encoding="utf-8")


def update_llms(path: Path, wallets: list[dict], at: datetime) -> None:
    """Replace only the wallet section. Everything else in the file is written by hand."""
    lines = "\n".join(
        f"- [{w['addr']}]({SITE}/wallets/{w['addr']}.html) {STYLES[w['style']]}, rank {w['rank']}" for w in wallets
    )
    section = (
        f"{LLMS_HEADING}\n\n[All reports]({SITE}/wallets/), snapshot of {day(at)}. Ranks and badges change, so read "
        f"[wallets.json]({SITE}/feed/wallets.json) for current values.\n\n{lines}\n"
    )
    text = path.read_text(encoding="utf-8") if path.exists() else "# HyperTape\n"
    pattern = re.compile(rf"^{re.escape(LLMS_HEADING)}\n.*?(?=^## |\Z)", re.MULTILINE | re.DOTALL)
    if pattern.search(text):
        text = pattern.sub(lambda match: section + ("\n" if match.end() < len(text) else ""), text)
    else:
        text = text.rstrip("\n") + "\n\n" + section
    path.write_text(text, encoding="utf-8")


def generate(source: Path, docs: Path, limit: int = LIMIT) -> list[str]:
    snapshot = load_snapshot(source)
    wallets = snapshot["wallets"][:limit]
    # Render everything first, so a failure leaves the old pages alone.
    pages = {f"{w['addr']}.html": wallet_page(w, snapshot) for w in wallets}
    pages["index.html"] = index_page(wallets, snapshot)
    folder = docs / "wallets"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.iterdir():
        if PAGE_NAME.fullmatch(old.name) and old.name not in pages:
            old.unlink()
    for name, text in pages.items():
        (folder / name).write_text(text, encoding="utf-8")
    update_sitemap(docs / "sitemap.xml", wallets, f"{snapshot['at']:%Y-%m-%d}")
    update_llms(docs / "llms.txt", wallets, snapshot["at"])
    return sorted(pages)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the wallet report pages from a wallets.json snapshot.")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help=f"default: {DEFAULT_INPUT}")
    parser.add_argument("--docs", type=Path, default=ROOT / "docs", help="site folder to write to")
    parser.add_argument("--limit", type=int, default=LIMIT, help=f"number of wallet pages (default {LIMIT})")
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit must be at least 1")
    try:
        pages = generate(args.input, args.docs, args.limit)
    except SnapshotError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(f"Wrote {len(pages)} pages to {args.docs / 'wallets'} and updated sitemap.xml and llms.txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
