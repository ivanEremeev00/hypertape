"""Exercise the actual HTTP listener on loopback with an offline upstream."""

import json
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from threading import Event, Thread
from unittest.mock import patch

from hypertape_http import MCPServer, RateLimiter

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
        self.assertEqual(info, {"status": "ok", "server": "hypertape-mcp", "version": "1.3.1", "tools": 8})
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
        self.assertEqual(reply["result"]["serverInfo"]["version"], "1.3.1")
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
