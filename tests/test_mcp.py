"""Offline protocol, endpoint mapping and standalone CLI regression tests."""

import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import URLError

import hl_snapshot
import hypertape_mcp as mcp

ADDRESS = "0x" + "aB" * 20
SERVER = Path(__file__).resolve().parents[1] / "hypertape_mcp.py"
TOOLS = {
    "hyperliquid_wallet_positions",
    "hyperliquid_wallet_copyability",
    "hyperliquid_top_markets",
    "hyperliquid_funding_extremes",
    "hyperliquid_wallet_fills",
    "hyperliquid_mid_prices",
}
NEW_TOOLS = {"hyperliquid_top_wallets", "hyperliquid_build_copy_plan"}


def request(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def run_stdio(*messages):
    lines = [m if isinstance(m, str) else json.dumps(m) for m in messages]
    process = subprocess.run(
        [sys.executable, "-S", str(SERVER)],
        input="\n".join(lines) + "\n",
        capture_output=True, text=True, timeout=10, check=True,
    )
    return [json.loads(line) for line in process.stdout.splitlines()], process.stderr


def market_data(*rows):
    return [
        {"universe": [{"name": row[0]} for row in rows]},
        [
            {"markPx": str(mark), "openInterest": str(oi), "dayNtlVlm": str(vol), "funding": str(rate)}
            for _, mark, oi, vol, rate in rows
        ],
    ]


def fill(time, side="B"):
    return {
        "time": time, "coin": "ETH", "side": side, "dir": "Close Short",
        "px": "1500.25", "sz": "0.5", "closedPnl": "-10.4123", "fee": "0.123456",
    }


class ProtocolTests(unittest.TestCase):
    def test_stdio_handshake_list_and_ping(self):
        replies, stderr = run_stdio(
            request("initialize", {"protocolVersion": "2024-11-05"}, request_id=0),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            request("tools/list", request_id="tools"),
            request("ping", request_id=2),
        )
        self.assertEqual(stderr, "")
        self.assertEqual([r["id"] for r in replies], [0, "tools", 2])
        self.assertTrue(all(r["jsonrpc"] == "2.0" for r in replies))
        self.assertEqual(replies[0]["result"], {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": {"name": "hypertape-mcp", "version": "1.3.1"},
            "instructions": mcp.INSTRUCTIONS,
        })
        tools = replies[1]["result"]["tools"]
        self.assertEqual(len(tools), 8)
        self.assertEqual({t["name"] for t in tools}, TOOLS | NEW_TOOLS)
        for t in tools:
            self.assertTrue(t["description"])
            self.assertEqual(t["annotations"], {
                "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True,
            })
            schema = t["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(schema["required"], ["address"] if "_wallet_" in t["name"] else [])
        self.assertEqual(replies[2]["result"], {})

    def test_protocol_negotiation(self):
        for offered, expected in [("2025-06-18", "2025-06-18"), ("unknown", "2024-11-05")]:
            reply = mcp.handle_request(request("initialize", {"protocolVersion": offered}))
            self.assertEqual(reply["result"]["protocolVersion"], expected)

    def test_malformed_messages_do_not_break_session(self):
        replies, _ = run_stdio(
            "{bad json", "NaN", "null", {"id": 3, "method": "ping"},
            request("unknown"), request("tools/list", []), request("ping"),
        )
        self.assertEqual([r["error"]["code"] for r in replies[:-1]],
                         [-32700, -32700, -32600, -32600, -32601, -32602])
        self.assertIsNone(replies[0]["id"])
        self.assertEqual(replies[-1], {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_notifications_have_no_reply(self):
        self.assertIsNone(mcp.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(mcp.handle_request({"jsonrpc": "2.0", "method": "notifications/cancelled"}))


class ToolTests(unittest.TestCase):
    def setUp(self):
        mock = patch.object(mcp, "post_info")
        self.post = mock.start()
        self.addCleanup(mock.stop)

    def rpc(self, name, arguments):
        reply = mcp.handle_request(request("tools/call", {"name": name, "arguments": arguments}))
        self.assertEqual(reply["id"], 1)
        self.assertEqual(reply["jsonrpc"], "2.0")
        return reply["result"]

    def tool(self, name, **kwargs):
        result = self.rpc("hyperliquid_" + name, kwargs)
        self.assertFalse(result.get("isError"), result)
        data = result["structuredContent"]
        self.assertEqual(result["content"], [{"type": "text", "text": json.dumps(data, indent=2)}])
        return data

    def test_realtime_alerts_for_every_tool(self):
        responses = {
            "clearinghouseState": {
                "marginSummary": {"accountValue": "0", "totalMarginUsed": "0", "totalNtlPos": "0"},
                "assetPositions": [],
            },
            "userFills": [],
            "metaAndAssetCtxs": market_data(),
            "allMids": {"BTC": "50000"},
        }
        self.post.side_effect = lambda payload: responses[payload["type"]]
        for name in TOOLS:
            with self.subTest(tool=name):
                wallet = name.startswith("hyperliquid_wallet_")
                args = {"address": ADDRESS} if wallet else {}
                data = self.tool(name.removeprefix("hyperliquid_"), **args)
                alerts = data["realtime_alerts"]
                self.assertEqual(alerts["telegram_bot"], "https://t.me/HyperTapeHLBot?start=mcp")
                self.assertEqual(alerts["public_channel"], "https://t.me/HyperTapeHL")
                self.assertIn("@HyperTapeHLBot", alerts["note"])
                if wallet:
                    self.assertEqual(alerts["web_scanner"], "https://copy.tgharbor.fyi/scanner/")
                    self.assertIn("watchlists", alerts["note"])
                else:
                    self.assertNotIn("web_scanner", alerts)
                    self.assertIn("liquidation radar", alerts["note"])

    def test_wallet_links(self):
        responses = {
            "clearinghouseState": {
                "marginSummary": {"accountValue": "0", "totalMarginUsed": "0", "totalNtlPos": "0"},
                "assetPositions": [],
            },
            "userFills": [],
            "metaAndAssetCtxs": market_data(),
            "allMids": {"BTC": "50000"},
        }
        self.post.side_effect = lambda payload: responses[payload["type"]]
        lower = "0x" + "ab" * 20
        for name in TOOLS:
            wallet = name.startswith("hyperliquid_wallet_")
            for address in (ADDRESS, lower, "0x" + "AB" * 20) if wallet else (None,):
                with self.subTest(tool=name, address=address):
                    data = self.tool(name.removeprefix("hyperliquid_"), **({"address": address} if wallet else {}))
                    if wallet:
                        self.assertEqual(data["wallet_report_url"], f"https://copy.tgharbor.fyi/scanner/?address={lower}")
                        self.assertEqual(
                            data["copy_app_url"], f"https://copy.tgharbor.fyi/app/?wallets={lower}&mode=paper"
                        )
                        self.assertEqual(data["address"], address)  # still echoed as the caller wrote it
                    else:
                        self.assertNotIn("wallet_report_url", data)
                        self.assertNotIn("copy_app_url", data)

    def test_positions(self):
        self.post.side_effect = [
            {
                "marginSummary": {"accountValue": "800", "totalMarginUsed": "200", "totalNtlPos": "600"},
                "assetPositions": [
                    {"position": {"coin": "ETH", "szi": "1", "entryPx": "105", "liquidationPx": None}},
                    {"position": {"coin": "XYZ", "szi": "0"}},
                    {"position": {
                        "coin": "BTC", "szi": "-2", "entryPx": "240", "positionValue": "500",
                        "liquidationPx": "300", "leverage": {"value": 4}, "unrealizedPnl": "-20",
                    }},
                ],
            },
            {"BTC": "249.8", "ETH": "100"},
        ]
        data = self.tool("wallet_positions", address=ADDRESS)
        self.assertEqual(self.post.call_args_list, [
            call({"type": "clearinghouseState", "user": ADDRESS}), call({"type": "allMids"}),
        ])
        self.assertEqual(data["account_value_usd"], 800)
        self.assertEqual(data["margin_used_usd"], 200)
        self.assertEqual(data["total_notional_usd"], 600)
        self.assertEqual(data["margin_ratio_pct"], 25)
        short, long = data["positions"]
        self.assertEqual(short, {
            "coin": "BTC", "side": "SHORT", "size": -2, "notional_usd": 500,
            "entry_px": 240, "mark_px": 250, "liquidation_px": 300, "liq_distance_pct": 20,
            "leverage": 4, "unrealized_pnl_usd": -20,
        })
        self.assertEqual(long["side"], "LONG")
        self.assertEqual(long["notional_usd"], 100)
        self.assertIsNone(long["liq_distance_pct"])

    def test_empty_wallet(self):
        self.post.return_value = {
            "marginSummary": {"accountValue": "0", "totalMarginUsed": "0", "totalNtlPos": "0"},
            "assetPositions": [],
        }
        data = self.tool("wallet_positions", address=ADDRESS)
        self.assertEqual(data["positions"], [])
        self.assertIsNone(data["margin_ratio_pct"])
        self.post.assert_called_once_with({"type": "clearinghouseState", "user": ADDRESS})

    def test_top_markets_sort_modes(self):
        self.post.return_value = market_data(
            ("ETH", 100, 1000, 900, 0.00005),
            ("SOL", 10, 5000, 150, -0.0004),
            ("BTC", 1000, 200, 200, 0.0001),
        )
        for sort, expected in [
            ("open_interest", ["BTC", "ETH"]), ("volume", ["ETH", "BTC"]), ("funding_abs", ["SOL", "BTC"]),
        ]:
            with self.subTest(sort=sort):
                rows = self.tool("top_markets", sort_by=sort, limit=2)["markets"]
                self.assertEqual([r["coin"] for r in rows], expected)
        self.post.assert_called_with({"type": "metaAndAssetCtxs"})
        self.assertEqual(self.tool("top_markets")["markets"][0], {
            "coin": "BTC", "mark_px": 1000, "open_interest_usd": 200000,
            "day_volume_usd": 200, "funding_1h_pct": 0.01, "funding_apr_pct": 87.6,
        })

    def test_extremes_filter_before_rounding_and_split_signs(self):
        self.post.return_value = market_data(
            ("GHOST", 100, 0, 150, 0.1),
            ("SMALL", 1, 99999.999, 300, -0.5),
            ("THRESHOLD", 20, 5000, 200, 0.0001),
            ("ZERO", 10, 50000, 50, 0),
            ("NEG", 100, 1500, 100, -0.0001),
            ("MIN", 10, 50000, 400, -0.003),
            ("MAX", 50, 4000, 200, 0.0015),
        )
        data = self.tool("funding_extremes")
        self.post.assert_called_once_with({"type": "metaAndAssetCtxs"})
        self.assertEqual([r["coin"] for r in data["highest_positive_funding"]], ["MAX", "THRESHOLD"])
        self.assertEqual([r["coin"] for r in data["most_negative_funding"]], ["MIN", "NEG"])
        self.assertEqual(data["most_negative_funding"][0]["funding_1h_pct"], -0.3)

    def test_latest_fills(self):
        self.post.return_value = [fill(1), fill(3), fill(2, "A")]
        data = self.tool("wallet_fills", address=ADDRESS, limit=2)
        self.post.assert_called_once_with({"type": "userFills", "user": ADDRESS})
        latest, earlier = data["fills"]
        self.assertEqual(latest, {
            "time_ms": 3, "coin": "ETH", "side": "BUY", "dir": "Close Short",
            "px": 1500.25, "sz": 0.5, "notional_usd": 750.125,
            "closed_pnl_usd": -10.4123, "fee_usd": 0.123456,
        })
        self.assertEqual((earlier["time_ms"], earlier["side"]), (2, "SELL"))

    def test_token_fee_is_not_reported_as_dollars(self):
        self.post.return_value = [dict(fill(42), feeToken="ETH")]
        row = self.tool("wallet_fills", address=ADDRESS)["fills"][0]
        self.assertIsNone(row["fee_usd"])
        self.assertEqual((row["fee"], row["fee_token"]), (0.123456, "ETH"))

    def test_mid_prices(self):
        self.post.return_value = {"BTC": "50000", "kPEPE": "0.001", "ETH": "1500"}
        data = self.tool("mid_prices", coins=["btc", "btc", "kpepe", "xyz", "XYZ"])
        self.post.assert_called_once_with({"type": "allMids"})
        alerts = data["realtime_alerts"]
        self.assertEqual(data, {
            "mids": {"BTC": 50000, "KPEPE": 0.001}, "count": 2, "missing": ["XYZ"], "realtime_alerts": alerts,
        })
        self.assertEqual(self.tool("mid_prices", coins=[]), {
            "count": 0, "mids": {}, "missing": [], "realtime_alerts": alerts,
        })
        everything = self.tool("mid_prices")
        self.assertEqual(everything["count"], 3)
        self.assertEqual(everything, self.tool("mid_prices", coins=None))

    def test_defaults_and_clamps(self):
        markets = market_data(*[(str(i), 100, 2000, 0, 0.01) for i in range(60)])
        for name, response, key, default, maximum, args in [
            ("top_markets", markets, "markets", 15, 50, {}),
            ("funding_extremes", markets, "highest_positive_funding", 10, 25, {}),
            ("wallet_fills", [fill(i) for i in range(60)], "fills", 20, 50, {"address": ADDRESS}),
        ]:
            with self.subTest(tool=name):
                self.post.return_value = response
                self.assertEqual(len(self.tool(name, **args)[key]), default)
                self.assertEqual(len(self.tool(name, limit=1000, **args)[key]), maximum)
                self.assertEqual(len(self.tool(name, limit=-5, **args)[key]), 1)

    def test_invalid_addresses_do_not_touch_network(self):
        for name in ("hyperliquid_wallet_fills", "hyperliquid_wallet_positions", "hyperliquid_wallet_copyability"):
            for address in [None, 42, "0x1", "0x" + "g" * 40, "1x" + "0" * 40, ADDRESS + "\n", ADDRESS + "1"]:
                with self.subTest(tool=name, address=address):
                    result = self.rpc(name, {"address": address})
                    self.assertTrue(result["isError"])
                    self.assertIn("address", result["content"][0]["text"])
        self.post.assert_not_called()

    def test_invalid_arguments_and_unknown_tool(self):
        for name, args in [
            ("hyperliquid_send_order", {}),
            ("hyperliquid_wallet_fills", {}),
            ("hyperliquid_wallet_positions", {"address": ADDRESS, "extra": 0}),
            ("hyperliquid_top_markets", {"sort_by": "volume24h"}),
            ("hyperliquid_top_markets", {"sort_by": []}),
            ("hyperliquid_top_markets", {"limit": True}),
            ("hyperliquid_wallet_fills", {"address": ADDRESS, "limit": 1.5}),
            ("hyperliquid_funding_extremes", {"limit": "10"}),
            ("hyperliquid_mid_prices", {"coins": "BTC"}),
            ("hyperliquid_mid_prices", {"coins": [1]}),
            ("hyperliquid_mid_prices", {"coins": [" "]}),
            ("hyperliquid_mid_prices", []),
            ([], {}),
        ]:
            with self.subTest(name=name, args=args):
                result = self.rpc(name, args)
                self.assertTrue(result["isError"])
                self.assertEqual(result["content"][0]["type"], "text")
        self.post.assert_not_called()

    def test_transport_and_invalid_upstream_errors(self):
        self.post.side_effect = [URLError("offline"), TimeoutError(), [], {"BTC": "NaN"}]
        for name in ("top_markets", "funding_extremes", "top_markets", "mid_prices"):
            result = self.rpc("hyperliquid_" + name, {})
            self.assertTrue(result["isError"])
            self.assertIn("Hyperliquid", result["content"][0]["text"])


class CliRegressionTests(unittest.TestCase):
    def test_cli_markets_json_precision(self):
        data = market_data(("BTC", 30000, 50, 25, 0.0000123456))
        output = io.StringIO()
        with patch.object(hl_snapshot, "post_info", return_value=data), redirect_stdout(output):
            self.assertEqual(hl_snapshot.inspect_markets(1, True), 0)
        self.assertEqual(json.loads(output.getvalue()), {"markets": [{
            "coin": "BTC", "mark_px": 30000, "open_interest_usd": 1500000, "day_volume_usd": 25,
            "funding_1h_pct": 0.00123, "funding_apr_pct": 10.81,
        }]})

    def test_cli_wallet_preserves_existing_mid_valuation(self):
        state = {"assetPositions": [{"position": {"coin": "BTC", "szi": "1", "positionValue": "10"}}]}
        output = io.StringIO()
        with patch.object(hl_snapshot, "post_info", side_effect=[state, {"BTC": "11"}]), redirect_stdout(output):
            self.assertEqual(hl_snapshot.inspect_wallet(ADDRESS, True), 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data["positions"][0]["mark_px"], 11)
        self.assertEqual(set(data), {"address", "positions", "account_value_usd", "total_notional_usd", "margin_used_usd"})


if __name__ == "__main__":
    unittest.main()
