"""Stateless, JSON-only Streamable HTTP transport for HyperTape."""

import json
import re
import secrets
import signal
import sys
from collections import OrderedDict, deque
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from math import ceil
from threading import Lock
from time import monotonic

import hypertape_mcp as mcp

BODY_LIMIT = 64 * 1024
MCP_PATHS = ("/mcp", "/mcp/")
MANIFEST_PATHS = ("/.well-known/mcp.json", "/mcp/manifest.json")
ORIGIN = re.compile(
    r"https://(?:copy|hypertape)\.tgharbor\.fyi|https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?",
    re.IGNORECASE,
)


class InfoCache:
    """Share in-flight lookups without blocking unrelated wallets or caching failures."""

    def __init__(self):
        self.lock = Lock()
        self.entries = OrderedDict()
        self.pending = {}

    def fetch(self, payload, load):
        key = (payload["type"], payload.get("user", "").lower())
        with self.lock:
            now = monotonic()
            while self.entries and next(iter(self.entries.values()))[0] <= now:
                self.entries.popitem(last=False)
            if key in self.entries:
                return self.entries[key][1]
            future = self.pending.get(key)
            if future is None:
                self.pending[key] = pending = Future()
        if future is not None:
            return future.result(timeout=12)
        try:
            result = load(payload)
            with self.lock:
                self.entries[key] = (monotonic() + 15, result)
                if len(self.entries) > 64:
                    self.entries.popitem(last=False)
            pending.set_result(result)
            return result
        except Exception as exc:
            pending.set_exception(exc)
            raise
        finally:
            with self.lock:
                del self.pending[key]


class RateLimiter:
    """Sliding window with idle-IP eviction, using the last accepted hit for ordering."""

    def __init__(self, limit=60, window=60):
        self.limit = limit
        self.window = window
        self.lock = Lock()
        self.hits = OrderedDict()

    def retry_after(self, ip, cost=1):
        with self.lock:
            now = monotonic()
            cutoff = now - self.window
            while self.hits and next(iter(self.hits.values()))[-1] <= cutoff:
                self.hits.popitem(last=False)
            if cost > self.limit:
                return self.window
            times = self.hits.setdefault(ip, deque())
            while times and times[0] <= cutoff:
                times.popleft()
            excess = len(times) + cost - self.limit
            if excess > 0:
                return max(1, ceil(times[excess - 1] - cutoff))
            times.extend([now] * cost)
            self.hits.move_to_end(ip)
            if len(self.hits) > 10_000:
                self.hits.popitem(last=False)
            return 0


class MCPServer(ThreadingHTTPServer):
    daemon_threads = False  # Let bounded in-flight requests finish at shutdown.

    def __init__(self, address):
        self.cache = InfoCache()
        self.limiter = RateLimiter()
        super().__init__(address, MCPHandler)


class MCPHandler(BaseHTTPRequestHandler):
    timeout = 12
    server_version = "hypertape-mcp/" + mcp.SERVER_VERSION
    sys_version = ""

    def reply(self, status, data=None, headers=None):
        body = b"" if data is None else json.dumps(data, allow_nan=False).encode()
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version")
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, Retry-After")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def error(self, status, message, code=-32600, headers=None):
        self.reply(status, mcp.rpc_error(None, code, message), headers)

    def client_ip(self):
        # The reverse proxy must overwrite client-supplied forwarding headers.
        for name in ("CF-Connecting-IP", "X-Forwarded-For"):
            if name in self.headers:
                try:
                    return str(ip_address(self.headers[name].split(",")[0].strip()))
                except ValueError:
                    pass
        return self.client_address[0]

    def allowed(self, cost=1):
        retry = self.server.limiter.retry_after(self.client_ip(), cost)
        if retry:
            self.error(429, "Too many requests", -32000, {"Retry-After": str(retry)})
            return False
        return True

    def route(self):
        path = self.path.partition("?")[0]
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or not ORIGIN.fullmatch(origins[0])):
            return self.error(403, "Invalid origin")
        reading = self.command in ("GET", "HEAD")  # reply leaves out the body of a HEAD response
        if path == "/healthz" and reading:
            return self.reply(200, {
                "status": "ok", "server": mcp.SERVER_INFO["name"],
                "version": mcp.SERVER_VERSION, "tools": len(mcp.TOOLS),
            })
        if path in MANIFEST_PATHS and reading:
            return self.reply(200, mcp.manifest())
        if path not in MCP_PATHS:
            return self.error(404, "Not found")
        if self.command == "OPTIONS":
            return self.reply(204)
        if self.command != "POST":
            return self.error(405, "Use POST for MCP requests", headers={"Allow": "POST, OPTIONS"})
        if not self.allowed():
            return
        version = self.headers.get("MCP-Protocol-Version", "2025-03-26")
        if version not in mcp.PROTOCOLS:
            return self.error(400, "Unsupported MCP protocol version")
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or not lengths:
            return self.error(411, "Content-Length required")
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            return self.error(400, "Invalid Content-Length")
        if len(lengths[0]) > 10 or int(lengths[0]) > BODY_LIMIT:
            return self.error(413, "Request exceeds 64 KiB")
        if self.headers.get_content_type() != "application/json":
            return self.error(415, "Expected application/json")
        length = int(lengths[0])
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                return self.error(400, "Incomplete body")
            message = json.loads(body.decode("utf-8"), parse_constant=mcp.reject_constant)
        except TimeoutError:
            return self.error(408, "Request timed out")
        except (ValueError, RecursionError):
            return self.error(400, "Parse error", -32700)

        batch = isinstance(message, list)
        if batch and (not message or version != "2025-03-26"):
            return self.error(400, "Invalid batch")
        messages = message if batch else [message]
        extra = sum(map(mcp.call_cost, messages)) - 1  # the first unit was charged above
        if extra and not self.allowed(extra):
            return
        token = mcp.INFO_CACHE.set(self.server.cache)
        try:
            responses = [self.dispatch(item) for item in messages]
        finally:
            mcp.INFO_CACHE.reset(token)
        responses = [item for item in responses if item is not None]
        if not responses:
            return self.reply(202)
        headers = {}
        if not batch and "result" in responses[0] and message["method"] == "initialize":
            headers["Mcp-Session-Id"] = secrets.token_urlsafe(24)
        self.reply(200, responses if batch else responses[0], headers)

    @staticmethod
    def dispatch(item):
        # This server never sends requests, so there is no response state to update.
        if (isinstance(item, dict) and item.get("jsonrpc") == "2.0" and "method" not in item
                and "id" in item and ("result" in item) != ("error" in item)):
            return None
        return mcp.dispatch(item, default_protocol="2025-03-26")

    do_GET = do_HEAD = do_POST = do_OPTIONS = do_DELETE = route


def serve(host: str, port: int):
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    with MCPServer((host, port)) as server:
        server.timeout = 0.25
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        print(f"HyperTape listening on http://{host}:{server.server_port}/mcp", file=sys.stderr)
        while not stopping:
            server.handle_request()
