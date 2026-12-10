import asyncio
import json
import time
import urllib.error
import urllib.request

from runtime.dispatcher import Dispatcher
from runtime.server import WebhookServer
from runtime.sim import sign, team
from runtime.store import AWAITING_CI, Store

SECRET = b"server-test-secret"


def post(port, delivery, event, payload, secret=SECRET):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/webhook", data=body, method="POST",
        headers={"X-GitHub-Delivery": delivery, "X-GitHub-Event": event,
                 "X-Hub-Signature-256": sign(secret, body),
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
        return json.loads(r.read())


def test_webhook_to_dispatch_over_http():
    async def scenario():
        store = Store()
        server = WebhookServer(store, Dispatcher(store, team(5)), SECRET, port=0)
        runner = asyncio.create_task(server.run())
        await asyncio.sleep(0.05)
        port = server.port
        payload = {"action": "labeled", "issue": {"number": 1, "labels": [{"name": "ready"}],
                                                  "body": ""}}
        t0 = time.monotonic()
        codes = await asyncio.to_thread(lambda: [
            post(port, "d1", "issues", payload),
            post(port, "d1", "issues", payload),        # duplicate delivery
            post(port, "d2", "issues", payload, b"x"),  # forged signature
        ])
        while store.task("issue#1") is None or store.task("issue#1").stage != AWAITING_CI:
            await asyncio.sleep(0.005)
            assert time.monotonic() - t0 < 5
        health = await asyncio.to_thread(get, port, "/healthz")
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
        return codes, health, time.monotonic() - t0
    codes, health, elapsed = asyncio.run(scenario())
    assert codes == [202, 200, 401]
    assert health["stages"] == {AWAITING_CI: 1} and health["stopped"] is False
    assert elapsed < 5  # event to three dispatched stages, measured end to end


def test_malformed_and_unknown_requests():
    store = Store()
    server = WebhookServer(store, None, SECRET, port=0)
    server.start()
    try:
        assert post(server.port, "d", "issues", {"action": "labeled"}) == 400
        assert get(server.port, "/healthz")["ok"] is True
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{server.port}/other", timeout=5)
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        server.stop()
