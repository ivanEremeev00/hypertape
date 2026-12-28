"""Offline copyability examples and validation through the MCP tool contract."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import call, patch

import hl_snapshot
import hypertape_mcp as mcp
from copyability import analyze_fills, classify

ADDRESS = "0x" + "ab" * 20
TOOL = "hyperliquid_wallet_copyability"


def fill(minutes, direction="Open Long", coin="ETH", pnl="0"):
    return {"coin": coin, "time": minutes * 60_000, "dir": direction,
            "closedPnl": pnl, "px": "10.5", "sz": "2"}


EXAMPLES = [
    ("INSUFFICIENT_DATA", []),
    ("INSUFFICIENT_DATA", [fill(0), fill(1, "Close Long")]),
    ("HFT_NOISE", [fill(0), fill(4, "Close Long"), fill(1440)]),
    ("HFT_NOISE", [fill(0)] * 4),
    ("SCALPER_BORDERLINE", [fill(0), fill(5, "Close Long"), fill(1440)]),
    ("SCALPER_BORDERLINE", [fill(0), fill(30), fill(60)]),
    ("COPYABLE_SWING", [fill(360), fill(30, "Close Long", pnl="10"), fill(0)]),
    ("COPYABLE_SWING", [fill(0), fill(30), fill(360)]),
    ("COPYABLE_POSITION", [fill(0), fill(240, "Close Long"), fill(360)]),
    ("COPYABLE_POSITION", [fill(0), fill(30), fill(1440)]),
]


class CopyabilityTests(unittest.TestCase):
    def setUp(self):
        mock = patch.object(mcp, "post_info")
        self.post = mock.start()
        self.addCleanup(mock.stop)

    def evaluate(self, fills, **options):
        self.post.side_effect = [fills, {"assetPositions": [{"position": {"szi": "-2"}}]}]
        result = mcp.call_tool({"name": TOOL, "arguments": {"address": ADDRESS, **options}})
        self.assertFalse(result.get("isError"), result)
        return result["structuredContent"]

    def test_examples(self):
        for tier, fills in EXAMPLES:
            with self.subTest(tier=tier, fills=fills):
                data = self.evaluate(fills)
                self.assertEqual(data["classification"], tier)
                self.assertIs(type(data["copyability_score"]), int)
                self.assertIn(data["copyability_score"], range(101))
                self.assertTrue(data["verdict_summary"])
                self.assertIn("@HyperTapeHLBot", data["next_step"])
                self.assertIn("https://copy.tgharbor.fyi/scanner/", data["next_step"])
                self.assertEqual(data["fills_analyzed"], len(fills))

    def test_boundaries(self):
        for rate, hold, tier in [
            (80, 240, "HFT_NOISE"), (79.99, None, "SCALPER_BORDERLINE"),
            (20, 240, "SCALPER_BORDERLINE"), (19.99, 30, "COPYABLE_SWING"),
            (5, None, "COPYABLE_SWING"), (4.99, None, "COPYABLE_POSITION"),
            (1, 4.99, "HFT_NOISE"), (1, 29.99, "SCALPER_BORDERLINE"),
        ]:
            with self.subTest(rate=rate, hold=hold):
                self.assertEqual(classify(20, rate, hold)[0], tier)

    def test_per_coin_hold_increase_flip_and_partial_reduction(self):
        fills = [
            fill(0), fill(10, "Open Short", "BTC"), fill(20, "Open Long"),
            fill(30, "Close Long", pnl="3.25"), fill(40, "Close Long", pnl="-1"),
            fill(60, "Short > Long", "BTC"), fill(90, "Close Long", "BTC", "1.25"),
            fill(1440, "Close Long", "SOL"),
        ]
        data = self.evaluate(fills[::-1])
        self.assertEqual(self.post.call_args_list, [
            call({"type": "userFills", "user": ADDRESS}),
            call({"type": "clearinghouseState", "user": ADDRESS}),
        ])
        self.assertEqual(data["open_positions_count"], 1)
        self.assertEqual(data["time_span_hours"], 24)
        self.assertEqual(data["fills_per_day"], 8)
        self.assertEqual(data["estimated_hold_minutes"], 30)  # 10, 50, 30
        self.assertEqual(data["closed_trades_count"], 3)
        self.assertEqual(data["win_rate_pct"], 66.67)
        self.assertEqual(data["net_closed_pnl_usd"], 3.5)
        self.assertEqual(data["total_volume_usd"], 168)
        self.assertEqual(data["unique_coins"], 3)

    def test_no_observable_hold_or_realized_pnl(self):
        data = analyze_fills([fill(0), fill(0), fill(0, "Close Long", "BTC")], 200)
        self.assertEqual(data["time_span_hours"], 0)
        self.assertEqual(data["fills_per_day"], 72)
        self.assertIsNone(data["estimated_hold_minutes"])
        self.assertIsNone(data["win_rate_pct"])

    def test_newest_fills_and_clamping(self):
        fills = [fill(0, pnl="100")] + [fill(i) for i in range(1, 501)]
        for args, count in [({}, 200), ({"max_fills": -1}, 20), ({"max_fills": 510}, 500)]:
            data = self.evaluate(fills, **args)
            self.assertEqual(data["fills_analyzed"], count)
            self.assertEqual(data["closed_trades_count"], 0)

    def test_invalid_args_do_not_call_upstream(self):
        for args in [{}, {"address": ADDRESS, "other": 1}] + [
            {"address": ADDRESS, "max_fills": value} for value in [False, 1.5, None, "200", []]
        ]:
            with self.subTest(args=args):
                self.assertTrue(mcp.call_tool({"name": TOOL, "arguments": args})["isError"])
        self.post.assert_not_called()

    def test_cli_and_mcp_use_same_scoring(self):
        fills = [fill(i * 60) for i in range(30)]
        expected = self.evaluate(fills, max_fills=20)
        for key in ("realtime_alerts", "wallet_report_url", "copy_app_url", "copyharbor_actions"):  # Only MCP responses include links.
            expected.pop(key)
        upstream = [fills, {"assetPositions": [{"position": {"szi": "-2"}}]}]
        args = ["hypertape-cli", ADDRESS, "--copyability", "--max-fills", "20", "--json"]
        output = io.StringIO()
        with patch.object(hl_snapshot, "post_info", side_effect=upstream), patch("sys.argv", args), redirect_stdout(output):
            self.assertEqual(hl_snapshot.main(), 0)
        self.assertEqual(json.loads(output.getvalue()), expected)
