// Shared by the home page and the wallet pages. No dependencies, no storage, no keys.
"use strict";
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api; // tests/test_site.py
  else root.HyperTape = api;
})(typeof self === "undefined" ? this : self, function () {
  const INFO = "https://api.hyperliquid.xyz/info";
  const MAX_LEADERS = 10;
  const MIN_EQUITY = 1000; // MIN_LEADER_EQUITY of the copy bot
  // Defaults and bounds of src/hypertape_copy/config.py.
  const LIMITS = {
    max_order_usd: { value: 100, min: 10, max: 1e8 },
    max_coin_usd: { value: 300, min: 10, max: 1e8 },
    max_total_usd: { value: 500, min: 10, max: 1e8 },
    max_leverage: { value: 3, min: 0.1, max: 50 },
    max_daily_loss_usd: { value: 50, min: 1, max: 1e8 },
  };

  const known = (v) => typeof v === "number" && Number.isFinite(v);
  const isAddress = (text) => /^0x[0-9a-fA-F]{40}$/.test(text);
  const shortAddr = (a) => a.slice(0, 6) + "…" + a.slice(-4);

  function fmtUsd(v) {
    const sign = v < 0 ? "−" : "", a = Math.abs(v);
    if (a >= 1e9) return sign + "$" + (a / 1e9).toFixed(2) + "B";
    if (a >= 1e6) return sign + "$" + (a / 1e6).toFixed(2) + "M";
    if (a >= 1e3) return sign + "$" + (a / 1e3).toFixed(1) + "K";
    return sign + "$" + a.toFixed(2);
  }
  const holdTime = (m) => !known(m) ? "—" : m < 60 ? Math.round(m) + "m"
    : m < 2880 ? (m / 60).toFixed(1) + "h" : (m / 1440).toFixed(1) + "d";

  // Same sample, pairing, tiers and scores as copyability.py.
  function analyzeFills(fills, limit = 200) {
    const recent = fills.slice().sort((a, b) => a.time - b.time).slice(-limit);
    const count = recent.length;
    const hours = count ? (recent[count - 1].time - recent[0].time) / 3600000 : 0;
    const rate = count * 24 / Math.max(hours, 1);
    const opened = new Map(), holds = [];
    let closed = 0, wins = 0;
    for (const { coin, time, dir: direction, closedPnl } of recent) {
      const pnl = Number(closedPnl);
      if (!Number.isFinite(pnl) || !Number.isFinite(time)) throw new Error("Invalid fill");
      if (pnl !== 0) closed++;
      if (pnl > 0) wins++;
      const dir = direction.toLowerCase(), flip = dir.includes(" > ");
      if (flip || dir.startsWith("close") || dir.startsWith("reduce")) {
        if (opened.has(coin)) holds.push((time - opened.get(coin)) / 60000);
        opened.delete(coin);
      }
      if (flip || dir.startsWith("open") || dir.startsWith("increase")) opened.set(coin, time);
    }
    holds.sort((a, b) => a - b);
    const mid = Math.floor(holds.length / 2);
    const hold = !holds.length ? null : holds.length % 2 ? holds[mid] : (holds[mid - 1] + holds[mid]) / 2;
    let tier, score;
    if (count < 3) [tier, score] = ["INSUFFICIENT_DATA", 0];
    else if (rate >= 80 || (hold !== null && hold < 5)) [tier, score] = ["HFT_NOISE", Math.max(0, 19 - Math.floor(rate / 10))];
    else if (rate >= 20 || (hold !== null && hold < 30)) [tier, score] = ["SCALPER_BORDERLINE", 59 - Math.floor(rate / 2)];
    else if (rate < 5 || (hold !== null && hold >= 240)) [tier, score] = ["COPYABLE_POSITION", 100 - Math.floor(rate)];
    else [tier, score] = ["COPYABLE_SWING", 80 - Math.floor(rate)];
    return { count, rate, hold, tier, score, winRate: closed ? wins * 100 / closed : null };
  }
  const TIERS = {
    INSUFFICIENT_DATA: ["Not enough fills", ""], HFT_NOISE: ["HFT noise", "down"],
    SCALPER_BORDERLINE: ["Borderline scalper", "caution"], COPYABLE_POSITION: ["Copyable position trader", "up"],
    COPYABLE_SWING: ["Copyable swing trader", "up"],
  };

  // The copy bot reads the same limits. It refuses values outside these bounds.
  function checkLimits(values) {
    for (const [name, { min, max }] of Object.entries(LIMITS)) {
      const value = values[name];
      if (!known(value) || value < min || value > max) {
        return { field: name, text: name + " must be a number from " + min + " to " + max.toLocaleString("en-US") + "." };
      }
    }
    if (values.max_order_usd > values.max_coin_usd) return { field: "max_order_usd", text: "max_order_usd is above max_coin_usd, so the lower one decides.", soft: true };
    if (values.max_coin_usd > values.max_total_usd) return { field: "max_coin_usd", text: "max_coin_usd is above max_total_usd, so the lower one decides.", soft: true };
    return null;
  }
  const usesDefaults = (values) => Object.entries(LIMITS).every(([name, { value }]) => values[name] === value);

  function configToml(leaders, values) {
    if (!leaders.every(isAddress) || leaders.length > MAX_LEADERS) throw new Error("Invalid wallet list");
    const problem = checkLimits(values);
    if (problem && !problem.soft) throw new Error(problem.text);
    return `# ~/.config/hypertape-copy/config.toml
# No secrets here. The agent key stays in agent.key, which init creates on your computer.
mode = "dry-run"          # paper trading. Live also needs: run --live
network = "mainnet"
account_address = ""      # your public account address, needed for live trading
agent_address = ""        # keep the value that init wrote
agent_key_file = "agent.key"

# New entries stop if a wallet loses its Swing or Intraday badge.
feed_leaders = [${leaders.map((a) => `\n  "${a.toLowerCase()}",`).join("")}${leaders.length ? "\n" : ""}]

[limits]                  # hard caps, checked before every order
${Object.keys(LIMITS).map((name) => `${name} = ${values[name]}`).join("\n")}
`;
  }

  function quickStart(leaders) {
    if (!leaders.every(isAddress)) throw new Error("Invalid wallet list");
    return ["git clone https://github.com/ivanEremeev00/hypertape && cd hypertape",
      "uv sync --frozen",
      "uv run hypertape-copy init" + leaders.map((a) => " --follow " + a.toLowerCase()).join(""),
      "uv run hypertape-copy run"].join("\n");
  }

  async function postInfo(body) {
    const res = await fetch(INFO, {
      method: "POST", signal: AbortSignal.timeout(12000),
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }
  async function getFeed(name) {
    const res = await fetch("/feed/" + name + ".json", { cache: "no-cache", signal: AbortSignal.timeout(12000) });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    if (data.schema_version !== 1) throw new Error("Unsupported feed version");
    return data;
  }

  // Every outside value goes through here or textContent, never through innerHTML.
  function el(tag, className, ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.append(...children.filter((c) => c !== undefined && c !== null));
    return node;
  }

  // <button data-copy="id"> copies the text of that element.
  function wireCopyButtons() {
    document.querySelectorAll("[data-copy]").forEach((button) => {
      const label = button.textContent;
      let timer;
      button.addEventListener("click", async () => {
        const target = document.getElementById(button.dataset.copy);
        try {
          await navigator.clipboard.writeText(target.textContent);
          button.textContent = "Copied";
        } catch {
          window.getSelection().selectAllChildren(target);
          button.textContent = "Selected, copy it now";
        }
        clearTimeout(timer);
        timer = setTimeout(() => { button.textContent = label; }, 2200);
      });
    });
  }

  function positions(state, mids) {
    return (state.assetPositions || []).map((x) => x.position || {}).filter((p) => Number(p.szi || 0) !== 0).map((p) => {
      const size = Number(p.szi), entry = Number(p.entryPx || 0), mark = Number(mids[p.coin] || entry);
      const liq = p.liquidationPx ? Number(p.liquidationPx) : null;
      return {
        coin: String(p.coin), long: size > 0, notional: Math.abs(size) * mark, entry, upnl: Number(p.unrealizedPnl || 0),
        distance: liq && mark > 0 ? Math.abs(mark - liq) / mark * 100 : null,
      };
    }).sort((a, b) => b.notional - a.notional);
  }
  function table(headings, rows) {
    const head = el("tr", "", ...headings.map((h) => el("th", "", h)));
    return el("div", "scroll", el("table", "", el("thead", "", head), el("tbody", "", ...rows.map((cells) =>
      el("tr", "", ...cells.map((c) => Array.isArray(c) ? el("td", c[1], c[0]) : el("td", "", c)))))));
  }
  const positionTable = (rows) => table(["Market", "Side", "Size", "Entry", "To liquidation", "Unrealized"], rows.map((r) => [
    r.coin, r.long ? ["Long", "up"] : ["Short", "down"], fmtUsd(r.notional),
    "$" + r.entry.toLocaleString("en-US", { maximumFractionDigits: 4 }),
    r.distance === null ? "n/a" : r.distance.toFixed(1) + "%", [fmtUsd(r.upnl), r.upnl < 0 ? "down" : "up"],
  ]));
  const stats = (items) => el("dl", "stats", ...items.map(([name, value, tone]) =>
    el("div", "", el("dt", "", name), el("dd", tone, value))));

  // Equity the way the copy bot reads it: spot USDC in a unified account, perps value otherwise.
  async function readAccount(address) {
    const [mode, state] = await Promise.all([
      postInfo({ type: "userAbstraction", user: address }), postInfo({ type: "clearinghouseState", user: address }),
    ]);
    let equity = Number((state.marginSummary || {}).accountValue || 0), problem = "";
    if (mode === "unifiedAccount") {
      const spot = await postInfo({ type: "spotClearinghouseState", user: address });
      equity = Number(((spot.balances || []).find((b) => b.coin === "USDC") || {}).total || 0);
    }
    if (mode === "portfolioMargin") problem = "This wallet uses portfolio margin, which the copy bot does not support.";
    else if (equity < MIN_EQUITY) problem = "The copy bot reads less than $1,000 of equity here, so right now it would copy no new trades from this wallet. Vaults and tokens other than USDC do not count.";
    return { state, equity, problem };
  }

  // Reads one wallet live from Hyperliquid and returns the finished result.
  async function inspect(address) {
    const [account, mids, sample] = await Promise.all([
      readAccount(address), postInfo({ type: "allMids" }),
      postInfo({ type: "userFills", user: address }).then(analyzeFills).catch(() => null),
    ]);
    const { state, equity, problem } = account, rows = positions(state, mids);
    const box = el("div", "result");
    if (sample) {
      const enough = sample.tier !== "INSUFFICIENT_DATA", [label, tone] = TIERS[sample.tier];
      box.append(stats([
        ["Reaction-time score", enough ? sample.score + " / 100" : "—"], ["Verdict", label, tone],
        ["Fills per day", sample.count ? sample.rate.toFixed(1) : "—"], ["Median hold", holdTime(sample.hold)],
        ["Win rate", known(sample.winRate) ? sample.winRate.toFixed(1) + "%" : "—"], ["Equity the bot sees", fmtUsd(equity)],
      ]));
    } else {
      box.append(el("p", "caution", "Recent fills could not be loaded, so there is no score."));
    }
    if (problem) box.append(el("p", "caution", problem));
    box.append(rows.length ? positionTable(rows.slice(0, 12)) : el("p", "", "No open perpetual positions right now."));
    if (rows.length > 12) box.append(el("p", "", "And " + (rows.length - 12) + " smaller positions."));
    return box;
  }

  return { MAX_LEADERS, MIN_EQUITY, LIMITS, known, isAddress, shortAddr, fmtUsd, holdTime, analyzeFills, checkLimits, usesDefaults,
    configToml, quickStart, postInfo, getFeed, el, table, readAccount, inspect, wireCopyButtons };
});
