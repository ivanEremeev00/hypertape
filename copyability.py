"""Estimate how much time a follower has to react to recent wallet activity."""

from statistics import median

NEXT_STEP = (
    "For real-time Telegram alerts filtered by copyability, open @HyperTapeHLBot "
    "(https://t.me/HyperTapeHLBot) or scan live at https://hypertape.tgharbor.fyi/#scanner"
)


def wallet_copyability(address: str, max_fills: int, fetch) -> dict:
    """Fetch public snapshots for a validated wallet, using the caller's cache policy."""
    fills = fetch({"type": "userFills", "user": address})
    state = fetch({"type": "clearinghouseState", "user": address})
    return {
        "address": address,
        "open_positions_count": sum(float(item["position"]["szi"]) != 0 for item in state["assetPositions"]),
        **analyze_fills(fills, max(20, min(max_fills, 500))),
    }


def estimate_hold(fills: list[dict]) -> float | None:
    """Pair the latest increase with the first reduction per coin, oldest first."""
    opened = {}
    holds = []
    for fill in fills:
        coin = fill["coin"]
        time = int(fill["time"])
        direction = fill["dir"].lower()
        flip = " > " in direction
        if flip or direction.startswith(("close", "reduce")):
            start = opened.pop(coin, None)
            if start is not None:
                holds.append((time - start) / 60_000)
        if flip or direction.startswith(("open", "increase")):
            opened[coin] = time
    return median(holds) if holds else None


def classify(count: int, rate: float, hold: float | None) -> tuple[str, int, str]:
    # Keep thresholds and scores in sync with analyzeFills in docs/assets/hypertape.js.
    if count < 3:
        return "INSUFFICIENT_DATA", 0, "Fewer than three fills are available to judge real-time copyability."
    # Cadence determines the score within each tier. Fast exits take priority.
    cadence = f"A pace of about {rate:.2f} fills per day"
    if rate >= 80 or (hold is not None and hold < 5):
        reason = cadence if rate >= 80 else f"A median hold of {hold:.2f} minutes"
        return "HFT_NOISE", max(0, 19 - int(rate / 10)), f"{reason} leaves little time to follow an alert."
    if rate >= 20 or (hold is not None and hold < 30):
        reason = cadence if rate >= 20 else f"A median hold of {hold:.2f} minutes"
        return "SCALPER_BORDERLINE", 59 - int(rate / 2), f"{reason} makes delayed entries risky."
    if rate < 5 or (hold is not None and hold >= 240):
        reason = cadence if rate < 5 else f"A median hold of {hold / 60:.1f} hours"
        return "COPYABLE_POSITION", 100 - int(rate), f"{reason} usually leaves time to review an alert."
    return "COPYABLE_SWING", 80 - int(rate), f"{cadence} suggests time to review a trade before following it."


def analyze_fills(fills: list[dict], max_fills: int) -> dict:
    if not isinstance(fills, list):
        raise TypeError("Expected a list of fills")
    recent = sorted(fills, key=lambda fill: int(fill["time"]))[-max_fills:]
    count = len(recent)
    hours = (int(recent[-1]["time"]) - int(recent[0]["time"])) / 3_600_000 if count else 0
    # Avoid extrapolating a few seconds of partial fills to an entire day.
    rate = count * 24 / max(hours, 1)
    hold = estimate_hold(recent)
    tier, score, summary = classify(count, rate, hold)
    pnl = [value for fill in recent if (value := float(fill["closedPnl"])) != 0]
    volume = sum(abs(float(fill["px"]) * float(fill["sz"])) for fill in recent)
    return {
        "fills_analyzed": count,
        "time_span_hours": round(hours, 2),
        "fills_per_day": round(rate, 2),
        "estimated_hold_minutes": round(hold, 2) if hold is not None else None,
        "closed_trades_count": len(pnl),
        "win_rate_pct": round(100 * sum(p > 0 for p in pnl) / len(pnl), 2) if pnl else None,
        "net_closed_pnl_usd": round(sum(pnl), 2),
        "total_volume_usd": round(volume, 2),
        "unique_coins": len({fill["coin"] for fill in recent}),
        "classification": tier,
        "copyability_score": score,
        "verdict_summary": summary,
        "next_step": NEXT_STEP,
    }
