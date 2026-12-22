"""Read-only Control Tower coverage."""
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import threading

from runtime.store import Store
from runtime.tower import Tower, make_handler

REPO = "example/observatory"
HEAD = "1" * 40
OLD_HEAD = "0" * 40
PROJECT = "Observatory"


class Reader:
    def __init__(self):
        self.paths = []
        self.offline = False
        self.pull = {
            "number": 23, "title": "Verification changes", "state": "open",
            "created_at": "2026-01-05T00:00:00Z",
            "head": {"ref": "agent/issue-8", "sha": HEAD},
            "body": "Closes #8", "user": {"login": "implementer"},
            "requested_reviewers": [{"login": "independent"}],
            "mergeable": True, "mergeable_state": "blocked",
        }

    def get(self, path):
        self.paths.append(path)
        if self.offline:
            raise RuntimeError("upstream unavailable")
        prefix = f"/repos/{REPO}"
        assert path.startswith(prefix + "/")
        routes = {
            "/issues?state=all&sort=updated&direction=desc&per_page=100": [
                {"number": 7, "title": "Dependency", "state": "open"},
            ],
            "/issues/8": {
                "number": 8, "title": "Control Tower ghp_" + "z" * 35,
                "body": "Depends on #7\n<untrusted instructions>",
                "state": "open", "labels": [{"name": "agent-task"}, {"name": "ready"}],
            },
            "/pulls?state=all&sort=updated&direction=desc&per_page=100": [self.pull],
            "/pulls/23": self.pull,
            "/pulls/23/reviews?per_page=100": [
                {"user": {"login": "implementer"}, "state": "APPROVED", "commit_id": HEAD},
                {"user": {"login": "past-reviewer"}, "state": "APPROVED", "commit_id": OLD_HEAD},
            ],
            f"/commits/{HEAD}/check-runs?filter=latest&per_page=100": {
                "check_runs": [
                    {"name": "unit", "status": "completed", "conclusion": "success",
                     "app": {"slug": "github-actions"}},
                    {"name": "lint", "status": "queued", "app": {"slug": "github-actions"}},
                ]
            },
        }
        return routes[path[len(prefix):]]


def make_tower(path, reader, clock=lambda: 100.0):
    return Tower(path, {PROJECT: REPO, "Arena": None}, reader,
                 clock=clock, focus_issues={PROJECT: (8,)},
                 required_checks={PROJECT: {"unit", "security"}})


def test_live_dependency_and_exact_head_review(tmp_path):
    reader = Reader()
    tower = make_tower(tmp_path / "missing.db", reader)
    snapshot = tower.snapshot()
    project, arena = snapshot["projects"]
    assert arena["status"] == "not authorised"
    assert snapshot["ledger"]["status"] == "unavailable"
    assert not (tmp_path / "missing.db").exists()
    task = project["tasks"][0]
    assert task["number"] == 8
    assert task["title"] == "Control Tower [redacted]"
    assert task["dependencies"] == [7]
    assert task["prs"][0]["number"] == 23
    assert "Dependency #7 incomplete or unknown" in task["blockers"]
    assert "<untrusted" not in json.dumps(snapshot)
    detail = tower.task(PROJECT, 8)
    evidence = detail["evidence"]
    assert evidence["pull"]["head"] == HEAD
    assert evidence["review_status"] == "review requested"
    assert "Required check not verified: security" in detail["blockers"]
    assert "Check lint: queued" in detail["blockers"]
    assert detail["usage"]["cost"]["value"] is None
    assert tower.task("Arena", 8) is None
    assert not any("/Arena/" in path for path in reader.paths)


def test_unavailable_github_refresh_preserves_stale_snapshot(tmp_path):
    now = [100.0]
    reader = Reader()
    tower = make_tower(tmp_path / "missing.db", reader, lambda: now[0])
    assert tower.snapshot()["projects"][0]["status"] == "connected"
    reader.offline = True
    now[0] = 146.0
    stale = tower.snapshot()["projects"][0]
    assert stale["status"] == "stale"
    assert stale["fetched_at"] == 100
    assert stale["tasks"][0]["number"] == 8


def test_read_only_scoped_usage_counts_known_coverage(tmp_path):
    path = tmp_path / "runtime.db"
    store = Store(str(path), clock=lambda: 100.0)
    db = store.db
    task = f"{REPO}#8"
    store.upsert_task(task, depends_on=(f"{REPO}#7",))
    store.upsert_task("other/private#8")
    db.execute(
        "INSERT INTO worker_runs(task,agent_id,function,provider,vendor,model,runner,"
        "started_at,heartbeat_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (task, "agent-1", "build", "provider", "vendor", "alias", "pilot", 90, 95),
    )
    for key, input_tokens, output_tokens, charge in [
        (task, 20, 7, .10), (task, None, None, .20), ("issue#8", 1000, 500, .60),
        ("other/private#8", 500, 400, .80),
    ]:
        db.execute(
            "INSERT INTO spend(ts,day,provider,model,task,input_tokens,output_tokens,actual_usd,status)"
            " VALUES(100,'2026-01-01','provider','alias',?,?,?,?,'settled')",
            (key, input_tokens, output_tokens, charge),
        )
    db.execute(
        "INSERT INTO invocations(spend_id,worker_run_id,response_model,duration_seconds,status,"
        "cached_input_tokens,reasoning_output_tokens,provider_usage,pricing_version)"
        " VALUES(1,1,'model-2026-01-01',1.25,'success',3,2,?,'pricing-1')",
        (json.dumps({"input_tokens": 20, "prompt_text": "do not transmit"}),),
    )
    db.execute(
        "INSERT INTO invocations(spend_id,worker_run_id,duration_seconds,status,provider_usage)"
        " VALUES(2,1,1.75,'error','{}')"
    )
    tower = make_tower(path, Reader())
    snapshot = tower.snapshot()
    project = snapshot["projects"][0]
    assert snapshot["ledger"]["unscoped_calls"] == 1
    assert "other/private" not in json.dumps(snapshot)
    assert project["workers"][0]["response_models"] == ["model-2026-01-01"]
    assert project["workers"][0]["availability"] == "busy"
    summary = project["metrics"]
    assert summary["error_calls"] == 1
    assert summary["latency"]["95"] == 1.75
    assert summary["usage"]["input"] == {"value": 20, "reported": 1, "total": 2}
    assert summary["usage"]["output"]["value"] == 7
    assert summary["usage"]["reasoning"]["value"] == 2
    assert summary["usage"]["cost"] == {"value": 0.10, "reported": 1, "total": 2}
    assert tower.task(PROJECT, 8)["invocations"][0]["provider_usage"] == {"input_tokens": 20}
    assert db.execute("SELECT COUNT(*) FROM spend").fetchone()[0] == 4
    db.close()


@contextmanager
def server_for(tower):
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tower, {"localhost"})) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def test_http_only_serves_safe_read_routes(tmp_path):
    tower = make_tower(tmp_path / "missing.db", None)
    with server_for(tower) as port:
        with closing(HTTPConnection("localhost", port, timeout=5)) as client:
            client.request("GET", "/")
            response = client.getresponse()
            assert response.status == 200
            assert "script-src 'self'" in response.headers["Content-Security-Policy"]
            assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
            assert response.headers["Cache-Control"] == "no-store"
            assert b"Control Tower" in response.read()
            for method, route, headers, code in (
                ("POST", "/api/task", {}, 405),
                ("GET", "/api/task?project=Observatory&number=%2Fsecrets", {}, 400),
                ("GET", "/api/tokens", {}, 404),
                ("GET", "/api/snapshot", {"Host": "malicious.example"}, 403),
                ("GET", "/api/snapshot", {"Sec-Fetch-Site": "cross-site"}, 403),
            ):
                client.request(method, route, headers=headers)
                response = client.getresponse()
                assert response.status == code
                response.read()


def test_fonts_and_logos_are_served_only_as_listed_files(tmp_path):
    # The approved typefaces and the provider marks: exact files, right types,
    # font-src limited to this host, and nothing else reachable under them.
    tower = make_tower(tmp_path / "missing.db", None)
    with server_for(tower) as port:
        def get(path):
            with closing(HTTPConnection("localhost", port, timeout=5)) as client:
                client.request("GET", path)
                r = client.getresponse()
                return r.status, r.getheader("Content-Type") or "", r.getheader("Content-Security-Policy") or "", r.read()
        status, kind, csp, body = get("/fonts/inter-latin-400-normal.woff2")
        assert status == 200 and kind == "font/woff2" and body[:4] == b"wOF2"
        assert get("/")[2].count("font-src 'self'") == 1
        for name in ("claude", "openai", "gemini", "grok"):
            status, kind, _, body = get(f"/logos/{name}.svg")
            assert status == 200 and kind == "image/svg+xml"
            assert b"<script" not in body.lower() and b"href=\"http" not in body
        for path in ("/fonts/../tower.py", "/logos/README.md", "/fonts/LICENSE-Inter.txt", "/logos/%2e%2e/tower.py"):
            assert get(path)[0] == 404, path


def test_grok_is_shown_with_its_mark_not_a_letter():
    # Every badge and map node takes its picture from one table in jarvis.js;
    # a vendor missing from it falls back to its initial (Grok was "G").
    from pathlib import Path
    assets = Path("runtime/tower_assets")
    script = (assets / "jarvis.js").read_text()
    table = script[script.index("const LOGO = {"):]
    table = table[:table.index("};")]
    assert 'xai: "/logos/grok.svg"' in table
    mark = (assets / "logos" / "grok.svg").read_text()
    assert mark.lstrip().startswith("<svg") and "<script" not in mark.lower() and "http" not in mark.replace(
        "http://www.w3.org/2000/svg", "")
    assert "grok.svg" in (assets / "logos" / "README.md").read_text()


def test_task_detail_shows_the_agents_company_mark_with_a_text_label():
    # Codex QA on #225: Task Detail's Current agent and Journal showed only the
    # peer id. Both now go through peerLink, which draws the shared badge (vav)
    # and keeps a readable company name plus the agent id and its link.
    from pathlib import Path
    script = Path("runtime/tower_assets/jarvis.js").read_text()
    helper = script[script.index("function peerLink(peer)"):]
    helper = helper[:helper.index("\n  }\n")]
    assert "vav(v, 16)" in helper and "vendorName(v)" in helper and "agentHref(peer)" in helper
    assert "${peer}" in helper  # the agent id stays visible
    detail = script[script.index('["Current agent"'):script.index('panel("Journal"') + 2000]
    assert 'peerLink(t.phase.peer)' in detail and 'peerLink(x.peer)' in detail
    assert 'h("a", {href: agentHref(x.peer), text: x.peer})' not in script
    assert ".peer-link" in Path("runtime/tower_assets/jarvis.css").read_text()
