"""The Time Machine in a real browser (QA on #240, fourth review).

Some faults only show when the page is rendered: the page scales itself to fit
a smaller window (fitZoom), and a width measured in script then disagrees with
the style sheet's media query. This drives the real page in headless Chrome
against a local dashboard on synthetic events, with the replay answer
intercepted. It needs Playwright and Chrome and is skipped where either is
absent (CI installs neither), so it is a check for reviewers, not a CI gate.
Nothing is sent anywhere: the server is local and the events are made up.
"""
import hashlib
import json
import shutil
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from runtime.control import LocalControlStore
from runtime.control_centre import AdminAuth, ControlCentre
from runtime.hosting import SessionAuth
from runtime.jarvis_voice import Voice
from runtime.store import Store
from runtime.tower import make_handler
from tests.test_jarvis import HOST, PASSWORD, PROJECT, Writer, make_jarvis

playwright = pytest.importorskip("playwright.sync_api")
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")

MEASURE = """() => {
  const map = document.getElementById('map').getBoundingClientRect();
  const bodies = [...document.querySelectorAll('#map .node.task circle.body')].map((e) => e.getBoundingClientRect());
  const xs = bodies.map((r) => r.x + r.width / 2);
  const numbers = [...document.querySelectorAll('#map .node.task text.name')].map((e) => e.getBoundingClientRect().height);
  return {tasks: bodies.length, span: (Math.max(...xs) - Math.min(...xs)) / map.width, left: (Math.min(...xs) - map.x) / map.width,
          outside: bodies.filter((r) => r.left < map.left - 1 || r.right > map.right + 1 || r.top < map.top - 1 || r.bottom > map.bottom + 1).length,
          number_px: Math.min(...numbers), zoom: parseFloat(document.documentElement.style.zoom) || 1,
          panels: getComputedStyle(document.querySelector('.replay-side')).display !== 'none'};
}"""


@pytest.fixture
def dashboard(tmp_path):
    state = str(tmp_path / "dash.db")
    Store(state).db.close()
    centre = ControlCentre(LocalControlStore(str(tmp_path / "control.db")), state,
                           AdminAuth(hashlib.sha256(PASSWORD.encode()).hexdigest()), {})
    session = SessionAuth()
    hosting = {"session": session, "auth": centre.auth, "secure": False, "importer": None, "ingest_secret": b""}
    j, _ = make_jarvis(tmp_path, writer=Writer(), centre=centre)
    j.poll()
    handler = make_handler(j.tower, {"127.0.0.1", HOST}, centre, hosting, j, Voice(lambda *a: (500, b""), env={}))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", session.issue()
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.skipif(not CHROME, reason="Chrome is not installed; the rendered page is checked where it is")
def test_hidden_agent_panels_take_no_room_from_the_map_at_any_width(dashboard):
    base, cookie = dashboard
    now = time.time()
    events = [{"seq": t, "id": f"r{t}", "ts": now - 3000 + t, "kind": "stage.started", "project": PROJECT, "task": 100 + t,
               "agent": f"agent:peer-{t % 8}", "function": "build"} for t in range(60)]
    answer = json.dumps({"truncated": False, "events": events})
    seen = {}
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox"])
        context = browser.new_context(viewport={"width": 1440, "height": 950})
        context.add_cookies([{"name": "ll_session", "value": cookie, "domain": "127.0.0.1", "path": "/"}])
        context.add_init_script("try { localStorage.setItem('jarvis.tour.done', '1'); } catch (e) {}")   # no welcome tour over the page
        page = context.new_page()
        commands = []
        page.on("request", lambda r: commands.append(r.url) if "/api/jarvis/command" in r.url else None)
        page.route("**/api/jarvis/replay*", lambda r: r.fulfill(status=200, content_type="application/json", body=answer))
        page.goto(base + "/#/replay")
        page.wait_for_selector(".replay-log li")
        page.evaluate("document.getElementById('map-shell').classList.add('fullscreen')")
        page.eval_on_selector(".replay-scrub", "el => { el.value = 1000; el.dispatchEvent(new Event('input')); }")
        # Paused throughout: only the window changes size.
        for width in (1440, 1024, 830, 825, 390):
            page.set_viewport_size({"width": width, "height": 950})
            page.wait_for_timeout(2500)
            page.evaluate("document.getElementById('fit').click()")   # Fit (the page header overlaps it in the class fallback for full screen)
            page.wait_for_timeout(700)
            seen[width] = page.evaluate(MEASURE)
        browser.close()
    assert commands == []                                   # looking at a recording sends no command
    for width, m in seen.items():
        assert m["tasks"] == 60 and m["outside"] == 0, (width, m)
    assert seen[1440]["panels"] is True and seen[1440]["left"] > .12      # room is kept beside the panels that are shown
    assert seen[1024]["zoom"] < 1                                         # the page is scaled to fit here: the case that failed
    for width in (1024, 830, 825, 390):
        m = seen[width]
        assert m["panels"] is False, (width, m)
        assert m["span"] > .55, (width, m)                                # the rings use the map, not a strip between absent panels
    assert abs(seen[830]["span"] - seen[825]["span"]) < .08                 # no jump across the width where it used to change
