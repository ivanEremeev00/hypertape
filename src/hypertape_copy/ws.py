"""WebSocket trigger. A message only wakes the engine, which then reads positions over REST."""

import json
import logging
import random
import threading
import time
from collections.abc import Callable

log = logging.getLogger("hypertape_copy")
PING_S = 50
MAX_BACKOFF_S = 60


class LeaderStream(threading.Thread):
    def __init__(
        self, url: str, leaders: tuple[str, ...], wake: Callable[[], None], connected: Callable[[], None], connect=None
    ):
        super().__init__(name="leader-stream", daemon=True)
        self.url = url
        self.leaders = leaders
        self.wake = wake
        self.connected = connected
        self._connect = connect
        self._stopped = threading.Event()

    def stop(self) -> None:
        self._stopped.set()

    def run(self) -> None:
        import websocket

        backoff = 1.0
        while not self._stopped.is_set():
            started = time.monotonic()
            try:
                self._session()
            except (websocket.WebSocketException, OSError) as error:  # REST polling continues meanwhile
                log.debug("Leader stream dropped: %s", type(error).__name__)
            if time.monotonic() - started > 60:
                backoff = 1.0
            self._stopped.wait(backoff * random.uniform(0.8, 1.2))
            backoff = min(backoff * 2, MAX_BACKOFF_S)

    def _session(self) -> None:
        import websocket

        connect = self._connect or websocket.create_connection
        socket = connect(self.url, timeout=10)
        try:
            for leader in self.leaders:
                subscription = {"type": "userFills", "user": leader}
                socket.send(json.dumps({"method": "subscribe", "subscription": subscription}))
            self.connected()  # Fills and open orders may have changed while disconnected.
            self.wake()
            last_ping = last_seen = time.monotonic()
            while not self._stopped.is_set():
                now = time.monotonic()
                if now - last_ping > PING_S:
                    socket.send('{"method":"ping"}')
                    last_ping = now
                if now - last_seen > 2 * PING_S + 10:
                    raise TimeoutError("no traffic")
                try:
                    raw = socket.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not raw:
                    raise ConnectionError("closed")
                last_seen = time.monotonic()
                if self.is_fill(raw):
                    self.wake()
        finally:
            socket.close()

    @staticmethod
    def is_fill(raw: str | bytes) -> bool:
        try:
            message = json.loads(raw)
            return message["channel"] == "userFills" and not message["data"].get("isSnapshot")
        except (ValueError, KeyError, TypeError, AttributeError):
            return False
