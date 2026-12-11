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


def test_multi_tenant_server_routes_installations_and_isolates_events(tmp_path):
    import pytest
    from runtime.tenancy import TenantRegistry, TenantStores
    reg, stores = TenantRegistry(), TenantStores(str(tmp_path))
    with pytest.raises(ValueError):
        WebhookServer(Store(), Dispatcher(Store(), team(1)), SECRET, port=0, tenants=reg,
                      store_for=stores.get)
    server = WebhookServer(Store(), None, SECRET, port=0, tenants=reg, store_for=stores.get)
    server.start()
    try:
        port = server.port
        assert post(port, "i1", "installation", {
            "action": "created", "repositories": [{"full_name": "home-org/app"}],
            "installation": {"id": 7, "account": {"login": "home-org",
                                                  "type": "Organization"}}}) == 202
        assert reg.tenant(7).repositories == ("home-org/app",)
        issue = {"number": 3, "labels": [{"name": "ready"}], "body": ""}
        assert post(port, "e1", "issues", {"action": "opened", "installation": {"id": 8},
                                           "repository": {"full_name": "home-org/app"},
                                           "issue": issue}) == 200
        assert post(port, "e2", "issues", {"action": "opened", "installation": {"id": 7},
                                           "repository": {"full_name": "home-org/app"},
                                           "issue": issue}) == 202
        assert stores.get(7, "home-org/app").task("issue#3").stage == "ready"
        assert server.store.tasks() == []
    finally:
        server.httpd.shutdown()
        server.httpd.server_close()
