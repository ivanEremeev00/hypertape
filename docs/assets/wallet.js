// The live check on wallet reports: today's feed entry plus a direct reading from Hyperliquid.
"use strict";
(function () {
  const { el } = HyperTape;
  const button = document.getElementById("live-check"), out = document.getElementById("live-result");
  const address = document.body.dataset.wallet;
  HyperTape.wireCopyButtons();

  async function badgeToday() {
    const feed = await HyperTape.getFeed("wallets");
    const row = feed.wallets.find((w) => w.addr === address);
    if (!row) return el("p", "caution", "This wallet is no longer in the copyable feed. The copy bot opens nothing new for a wallet without a Swing or Intraday badge.");
    return el("p", "", "In the feed now: ", el("strong", "", row.style === "swing" ? "Swing" : "Intraday"), ", rank " + row.rank + " of " + feed.counts.total + ".");
  }

  button.addEventListener("click", async () => {
    button.disabled = true;
    out.hidden = false;
    out.replaceChildren(el("p", "", "Reading Hyperliquid…"));
    const [today, live] = await Promise.allSettled([badgeToday(), HyperTape.inspect(address)]);
    out.replaceChildren(
      today.status === "fulfilled" ? today.value : el("p", "caution", "The HyperTape feed did not answer."),
      live.status === "fulfilled" ? live.value : el("p", "down", "Hyperliquid did not answer. Try again in a moment."),
    );
    button.disabled = false;
    button.textContent = "Check again";
  });
})();
