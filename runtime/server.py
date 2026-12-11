"""Webhook endpoint that feeds GitHub events to the dispatcher.

POST /webhook  GitHub deliveries (HMAC-verified, deduplicated)
GET  /healthz  task counts by stage and stop status (no identifiers)

The HTTP server runs in a background thread; the dispatcher runs on the
asyncio loop and is woken thread-safely after each accepted delivery.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .dispatcher import Dispatcher
from .events import MAX_BODY, EventReceiver
from .store import Store


def make_handler(receiver: EventReceiver, store: Store):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ledgerslab"

        def log_message(self, fmt, *args):  # no request logging of payloads
            return

        def _reply(self, code: int, data: dict):
            body = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/healthz":
                return self._reply(404, {"error": "not found"})
            stages: dict[str, int] = {}
            for t in store.tasks():
                stages[t.stage] = stages.get(t.stage, 0) + 1
            self._reply(200, {"ok": True, "stopped": store.stopped(), "stages": stages})

        def do_POST(self):
            if self.path != "/webhook":
                return self._reply(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._reply(400, {"error": "bad length"})
            if length <= 0 or length > MAX_BODY:
                return self._reply(413, {"error": "payload size"})
            body = self.rfile.read(length)
            try:
                accepted = receiver.receive(self.headers.get("X-GitHub-Delivery", ""),
                                            self.headers.get("X-GitHub-Event", ""), body,
                                            self.headers.get("X-Hub-Signature-256"))
            except PermissionError:
                return self._reply(401, {"error": "signature"})
            except (ValueError, KeyError, TypeError):
                return self._reply(400, {"error": "malformed event"})
            self._reply(202 if accepted else 200, {"accepted": accepted})
    return Handler


class WebhookServer:
    def __init__(self, store: Store, dispatcher: Dispatcher | None, secret: bytes,
                 host: str = "127.0.0.1", port: int = 8080, tenants=None, store_for=None):
        """With ``tenants`` (a ``TenantRegistry``) the server is multi-tenant:
        installation webhooks connect, change and revoke customers, and each
        repository event goes only to that tenant's own store via
        ``store_for``. ``store`` then only deduplicates deliveries."""
        if tenants is not None and dispatcher is not None:
            raise ValueError("multi-tenant mode queues events only; run no shared dispatcher")
        self.store, self.dispatcher = store, dispatcher
        self.loop: asyncio.AbstractEventLoop | None = None

        def wake():
            if self.dispatcher is not None and self.loop is not None:
                self.loop.call_soon_threadsafe(self.dispatcher.wake)
        self.receiver = EventReceiver(store, secret, wake=wake, tenants=tenants,
                                      store_for=store_for)
        self.httpd = ThreadingHTTPServer((host, port), make_handler(self.receiver, store))
        self.thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def start(self) -> None:
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    async def run(self) -> None:
        """Serve until cancelled, dispatching work as events arrive."""
        self.loop = asyncio.get_running_loop()
        self.start()
        try:
            if self.dispatcher is not None:
                self.dispatcher.idle_exit = False
                await self.dispatcher.run()
            else:
                await asyncio.Event().wait()
        finally:
            self.stop()

    def stop(self) -> None:
        if self.dispatcher is not None:
            self.dispatcher.close()
        self.httpd.shutdown()
        self.httpd.server_close()
