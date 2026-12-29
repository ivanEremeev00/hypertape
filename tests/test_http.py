"""Exercise the actual HTTP listener on loopback with an offline upstream."""

import json
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from threading import Event, Lock, Thread
from unittest.mock import Mock, patch

from copyharbor import BusyError
from hypertape_http import (
    MAX_WEIGHT_ENV,
    InfoCache,
    MCPServer,
    RateLimiter,
    WeightBudget,
    answer_weight,
    request_weight,
)

ADDRESS = "0x" + "a" * 40


def rpc(method, **params):
    return {"jsonrpc": "2.0", "id": 0, "method": method, "params": params}


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.server = MCPServer(("127.0.0.1", 0))
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, body=None, path="/mcp", method="POST", **headers):
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        connection = HTTPConnection(*self.server.server_address, timeout=4)
        try:
            connection.request(method, path, body, {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json; charset=utf-8", **headers,
            })
            response = connection.getresponse()
            raw = response.read()
            if raw:
                self.assertEqual(response.headers["Content-Type"], "application/json")
            return response.status, response.headers, json.loads(raw) if raw else None
        finally:
            connection.close()

    def test_health_and_discovery(self):
        status, _, info = self.request(method="GET", path="/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(info, {"status": "ok", "server": "hypertape-mcp", "version": "1.4.2", "tools": 8})
        for method in ("GET", "DELETE"):
            status, headers, _ = self.request(method=method)
            self.assertEqual(status, 405)
            self.assertEqual(headers["Allow"], "POST, OPTIONS")
        self.assertEqual(self.request(path="/other", method="GET")[0], 404)

    def raw(self, method, path, **headers):
        """The bytes on the wire, because http.client hides a body that HEAD must not have."""
        lines = [f"{method} {path} HTTP/1.1", "Host: localhost", *(f"{k}: {v}" for k, v in headers.items()), "", ""]
        with socket.create_connection(self.server.server_address, timeout=4) as connection:
            connection.sendall("\r\n".join(lines).encode())
            with connection.makefile("rb") as stream:
                head, _, body = stream.read().partition(b"\r\n\r\n")
        status, *fields = head.decode().split("\r\n")
        return int(status.split()[1]), [f for f in fields if not f.startswith("Date:")], body

    def test_head_matches_get_without_a_body(self):
        for path, want, headers in (
            ("/healthz", 200, {}),
            ("/mcp/manifest.json", 200, {}),
            ("/.well-known/mcp.json", 200, {}),
            ("/healthz?probe=1", 200, {"Origin": "https://copy.tgharbor.fyi"}),
            ("/healthz", 403, {"Origin": "https://evil.example"}),
            ("/other", 404, {}),
            ("/mcp", 405, {}),
        ):
            with self.subTest(path=path, want=want):
                status, fields, body = self.raw("HEAD", path, **headers)
                get_status, get_fields, get_body = self.raw("GET", path, **headers)
                self.assertEqual((status, body), (want, b""))
                self.assertEqual((status, fields), (get_status, get_fields))
                self.assertTrue(get_body)
                self.assertIn(f"Content-Length: {len(get_body)}", fields)
                for field in ("Content-Type: application/json", "Cache-Control: no-store",
                              "Access-Control-Allow-Origin: *"):
                    self.assertIn(field, fields)

    def test_preflight_and_origin(self):
        status, headers, _ = self.request(method="OPTIONS", Origin="http://localhost:6274")
        self.assertEqual(status, 204)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertEqual(headers["Access-Control-Allow-Methods"], "GET, POST, OPTIONS")
        self.assertEqual(headers["Access-Control-Allow-Headers"],
                         "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version")
        for origin, want in (
            ("https://copy.tgharbor.fyi", 200),
            ("https://hypertape.tgharbor.fyi", 200),
            ("http://127.0.0.1:6274", 200),
            ("https://evil.example", 403),
            ("https://localhost.invalid", 403),
            ("http://copy.tgharbor.fyi", 403),
            ("https://copy.tgharbor.fyi.evil.example", 403),
            ("https://evil-copy.tgharbor.fyi", 403),
            ("https://copyxtgharbor.fyi", 403),
            ("https://other.tgharbor.fyi", 403),
            ("null", 403),
        ):
            with self.subTest(origin=origin):
                self.assertEqual(self.request(rpc("ping"), Origin=origin)[0], want)

    def test_initialize_then_stateless_and_session_calls(self):
        status, headers, reply = self.request(rpc("initialize", protocolVersion="2025-03-26"), path="/mcp/")
        self.assertEqual(status, 200)
        self.assertEqual(reply["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(reply["result"]["serverInfo"]["version"], "1.4.2")
        session = {"Mcp-Session-Id": headers["Mcp-Session-Id"], "MCP-Protocol-Version": "2025-03-26"}
        status, headers, data = self.request({"jsonrpc": "2.0", "method": "notifications/initialized"}, **session)
        self.assertEqual((status, headers["Content-Length"], data), (202, "0", None))
        status, _, reply = self.request(rpc("tools/list"), **session)
        self.assertEqual(status, 200)
        self.assertEqual(len(reply["result"]["tools"]), 8)
        for method, result in [("ping", {}), ("resources/templates/list", {"resourceTemplates": []})]:
            self.assertEqual(self.request(rpc(method))[2], {"jsonrpc": "2.0", "id": 0, "result": result})
        self.assertEqual(self.request(rpc("ping"), **{"MCP-Protocol-Version": "invalid"})[0], 400)

    def test_march_batches(self):
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self.assertEqual(self.request([notification, notification])[0], 202)
        self.assertEqual(self.request([rpc("ping"), notification])[2], [{"jsonrpc": "2.0", "id": 0, "result": {}}])
        self.assertEqual(self.request([rpc("ping")], **{"MCP-Protocol-Version": "2025-11-25"})[0], 400)

    def test_invalid_input_and_recovery(self):
        for raw in (b"{", b"NaN", b"\xff", b"[" * 1500):
            status, _, error = self.request(raw)
            self.assertEqual((status, error["error"]["code"]), (400, -32700))
        self.assertEqual(self.request({})[2]["error"]["code"], -32600)
        self.assertEqual(self.request(rpc("unknown"))[2]["error"]["code"], -32601)
        self.assertEqual(self.request(b"x" * 65537)[0], 413)
        self.assertEqual(self.request(b"{}" + b" " * 65534)[2]["error"]["code"], -32600)
        self.assertEqual(self.request(b"{}", **{"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request(rpc("ping"))[0], 200)

    @patch("hypertape_mcp.post_info")
    def test_copyability_cache_and_expiry(self, upstream):
        self.server.cache.budget.limit = 1000
        upstream.side_effect = [[], {"assetPositions": []}] * 2
        message = rpc("tools/call", name="hyperliquid_wallet_copyability", arguments={"address": ADDRESS})
        with patch("hypertape_http.monotonic", return_value=0) as now:
            for t, calls in [(0, 2), (14.99, 2), (15, 4)]:
                now.return_value = t
                status, _, response = self.request(message)
                self.assertEqual(status, 200)
                self.assertEqual(response["result"]["structuredContent"]["classification"], "INSUFFICIENT_DATA")
                self.assertEqual(upstream.call_count, calls)

    @patch("hypertape_mcp.post_info")
    def test_upstream_error_is_retryable(self, upstream):
        upstream.side_effect = [TimeoutError(), {"ETH": "2250"}]
        message = rpc("tools/call", name="hyperliquid_mid_prices")
        self.assertTrue(self.request(message)[2]["result"]["isError"])
        self.assertEqual(self.request(message)[2]["result"]["structuredContent"]["mids"], {"ETH": 2250})

    def test_parallel_lookups_share_upstream(self):
        started, release = Event(), Event()

        def load(payload):
            started.set()
            release.wait(2)
            return {"BTC": "42"}

        with patch("hypertape_mcp.post_info", side_effect=load) as upstream, ThreadPoolExecutor(4) as pool:
            jobs = [pool.submit(self.request, rpc("tools/call", name="hyperliquid_mid_prices")) for _ in range(4)]
            self.assertTrue(started.wait(2))
            self.assertEqual(self.request(rpc("ping"))[0], 200)
            release.set()
            for job in jobs:
                self.assertEqual(job.result()[2]["result"]["structuredContent"]["mids"], {"BTC": 42})
            upstream.assert_called_once()

    def test_all_clients_together_stay_under_the_weight_cap(self):
        """Every client has its own IP address and ten new wallets, and all of them ask at once."""
        weights = {"userFills": 40, "userAbstraction": 20, "clearinghouseState": 2, "spotClearinghouseState": 2}
        fills = [{"time": i * 86_400_000, "coin": "BTC", "dir": "Open Long", "px": "1", "sz": "1", "closedPnl": "0"}
                 for i in range(400)]  # 40 of the 120 reserved
        answers = {
            "userFills": fills, "userAbstraction": "unifiedAccount",
            "clearinghouseState": {"marginSummary": {"accountValue": "0"}, "assetPositions": []},
            "spotClearinghouseState": {"balances": [{"coin": "USDC", "total": "5000"}]},
        }
        sent, lock = [], Lock()

        def upstream(payload):
            with lock:
                sent.append((clock.return_value, weights[payload["type"]]))
            return answers[payload["type"]]

        def plan(client):
            wallets = [f"0x{client:020x}{i:020x}" for i in range(10)]
            message = rpc("tools/call", name="hyperliquid_build_copy_plan", arguments={"wallets": wallets})
            status, _, reply = self.request(message, **{"CF-Connecting-IP": f"192.0.2.{client % 250}"})
            self.assertEqual(status, 200)
            return reply["result"]["structuredContent"]

        self.assertEqual(self.server.cache.budget.limit, 80)
        with (patch("hypertape_http.monotonic", return_value=1000.0) as clock,
              patch("hypertape_mcp.post_info", side_effect=upstream), ThreadPoolExecutor(8) as pool):
            client = 1
            for now in (1000.0, 1030.0, 1059.9, 1060.0, 1100.0, 1120.0):
                clock.return_value = now
                plans = list(pool.map(plan, range(client, client + 8)))
                client += 8
                eligible = sum(len(p["eligible_wallets"]) for p in plans)
                self.assertEqual(eligible, 1 if now in (1000.0, 1060.0, 1120.0) else 0)
                for item in plans:
                    self.assertEqual(len(item["eligible_wallets"]) + len(item["excluded_wallets"]), 10)
                    self.assertEqual({w["reason_code"] for w in item["excluded_wallets"]}, {"CHECK_FAILED"})
                    self.assertEqual(item["hosted_launch_url"] is None, not item["eligible_wallets"])
        for start, _ in sent:
            self.assertLessEqual(sum(w for at, w in sent if start <= at < start + 60), 80)
        self.assertEqual(sum(w for _, w in sent), 3 * 64)

    @patch("hypertape_mcp.post_info")
    def test_a_busy_server_answers_without_calling_upstream(self, upstream):
        upstream.return_value = {"BTC": "1"}
        prices = rpc("tools/call", name="hyperliquid_mid_prices")
        self.assertFalse(self.request(prices)[2]["result"].get("isError"))
        self.server.cache.budget.limit = 3
        self.assertFalse(self.request(prices)[2]["result"].get("isError"))  # from the cache
        for name, arguments in (
            ("wallet_copyability", {"address": ADDRESS}), ("wallet_positions", {"address": ADDRESS}),
            ("wallet_fills", {"address": ADDRESS}), ("top_markets", {}), ("funding_extremes", {}),
        ):
            with self.subTest(tool=name):
                status, _, reply = self.request(rpc("tools/call", name="hyperliquid_" + name, arguments=arguments))
                self.assertEqual((status, reply["result"]["isError"]), (200, True))
                self.assertRegex(reply["result"]["content"][0]["text"], r"busy.*Try again in \d+ seconds")
        upstream.assert_called_once()

    def test_weight_budget(self):
        budget = WeightBudget(150)
        with patch("hypertape_http.monotonic", return_value=0) as now:
            with budget.spend(120):
                now.return_value = 100  # A slow request keeps its weight, however long it takes.
                with self.assertRaisesRegex(BusyError, "in 60 seconds"), budget.spend(31):
                    self.fail("must not run")
                with self.assertRaises(OSError), budget.spend(30):
                    raise OSError  # Hyperliquid may have counted a failed request too.
            now.return_value = 159.5
            with self.assertRaisesRegex(BusyError, "in 1 seconds"), budget.spend(1):
                self.fail("must not run")
            now.return_value = 160
            with budget.spend(150):
                pass
        self.assertEqual(budget.running, 0)

    def test_a_request_above_the_cap_runs_alone(self):
        budget = WeightBudget(80)
        with patch("hypertape_http.monotonic", return_value=0) as now:
            with budget.spend(120) as settle:
                for weight in (2, 120):
                    with self.assertRaisesRegex(BusyError, "in 60 seconds"), budget.spend(weight):
                        self.fail("must not run")
                settle(22)
            now.return_value = 10
            with budget.spend(58):  # what is left once the real weight is known
                pass
            with self.assertRaises(BusyError), budget.spend(1):
                self.fail("must not run")
            now.return_value = 60  # the first is gone, but the second still counts
            with self.assertRaisesRegex(BusyError, "in 10 seconds"), budget.spend(120):
                self.fail("must not run")
            now.return_value = 70
            with budget.spend(120):  # a full answer blocks the rest of its minute
                pass
            with self.assertRaisesRegex(BusyError, "in 60 seconds"), budget.spend(1):
                self.fail("must not run")
        self.assertEqual(budget.running, 0)

    def test_heavy_requests_in_parallel_never_overlap(self):
        budget, sent = WeightBudget(80), []

        def ask(weight):
            try:
                with budget.spend(weight):
                    sent.append(weight)
            except BusyError:
                pass

        with ThreadPoolExecutor(16) as pool:
            list(pool.map(ask, [120, 2, 20, 120] * 200))
        self.assertTrue(sent == [120] or 120 not in sent and sum(sent) <= 80, sent)

    @patch("hypertape_mcp.post_info")
    def test_wallet_fills_work_with_the_default_cap(self, upstream):
        upstream.return_value = []
        message = rpc("tools/call", name="hyperliquid_wallet_fills", arguments={"address": ADDRESS})
        self.assertFalse(self.request(message)[2]["result"].get("isError"))

    def test_unused_weight_is_released_after_the_answer(self):
        cache = InfoCache(WeightBudget(150))
        spent = lambda: cache.budget.running + sum(w for _, w in cache.budget.ended)

        def fills(count):
            def load(payload):
                self.assertEqual(cache.budget.running, 120)  # the worst case, while nobody knows better
                return [{}] * count
            return load

        with patch("hypertape_http.monotonic", return_value=0) as now:
            cache.fetch({"type": "userFills", "user": "a"}, fills(21))
            self.assertEqual(spent(), 22)
            with self.assertRaises(BusyError):
                cache.fetch({"type": "userFills", "user": "b"}, fills(0))
                cache.fetch({"type": "userFills", "user": "c"}, fills(0))
            self.assertEqual(spent(), 42)
            now.return_value = 60
            with self.assertRaises(OSError):
                cache.fetch({"type": "userFills", "user": "d"}, Mock(side_effect=OSError))
            self.assertEqual(spent(), 120)  # a failed request may have counted in full
        for kind, answer, weight in (
            ("userFills", [], 20), ("userFills", [{}] * 20, 21), ("userFills", [{}] * 2000, 120),
            ("userFills", [{}] * 9000, 120), ("userFills", {"error": 1}, 120), ("userFillsByTime", [{}], 21),
            ("allMids", [{}] * 100, 2), ("userAbstraction", "default", 20),
        ):
            self.assertEqual(answer_weight(kind, answer), weight, kind)

    def test_a_burst_of_connections_fits_the_accept_queue(self):
        self.assertEqual(MCPServer.request_queue_size, 128)
        server = MCPServer(("127.0.0.1", 0))  # nobody accepts yet
        self.addCleanup(server.server_close)
        for _ in range(40):
            client = socket.create_connection(server.server_address, timeout=2)
            self.addCleanup(client.close)

    def test_request_weights(self):
        for kind, weight in (
            ("userFills", 120), ("userFillsByTime", 120), ("userAbstraction", 20), ("metaAndAssetCtxs", 20),
            ("clearinghouseState", 2), ("spotClearinghouseState", 2), ("allMids", 2), ("userRole", 60), ("new", 20),
        ):
            self.assertEqual(request_weight(kind), weight, kind)

    def test_weight_cap_from_the_environment(self):
        with patch.dict("os.environ", {MAX_WEIGHT_ENV: "300"}):
            self.assertEqual(WeightBudget().limit, 300)
        for value in ("", "0", "-5", "1201", "150.5", "many", "٣"):
            with (self.subTest(value=value), patch.dict("os.environ", {MAX_WEIGHT_ENV: value}),
                  self.assertRaisesRegex(ValueError, MAX_WEIGHT_ENV)):
                WeightBudget()

    def test_sliding_limit_and_proxy_addresses(self):
        self.assertEqual(self.server.limiter.limit, 60)
        self.server.limiter = RateLimiter(limit=2)
        forwarded = {"X-Forwarded-For": "192.0.2.1, 127.0.0.1"}
        with patch("hypertape_http.monotonic", return_value=0) as now:
            self.assertEqual(self.request(rpc("ping"), **forwarded)[0], 200)
            now.return_value = 15
            self.assertEqual(self.request(rpc("ping"), **forwarded)[0], 200)
            status, headers, _ = self.request(rpc("ping"), **forwarded)
            self.assertEqual((status, headers["Retry-After"]), (429, "45"))
            self.assertEqual(self.request(rpc("ping"), **{"CF-Connecting-IP": "192.0.2.1"})[0], 429)
            self.assertEqual(self.request(rpc("ping"))[0], 200)
            now.return_value = 60
            self.assertEqual(self.request(rpc("ping"), **forwarded)[0], 200)
            self.assertEqual(self.request(rpc("ping"), **forwarded)[1]["Retry-After"], "15")
