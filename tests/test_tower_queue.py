"""Synthetic overview cases and queue display wiring checks."""
from pathlib import Path

import pytest

from runtime.overview import build_overview


@pytest.mark.parametrize(
    "tasks, workers, expected",
    [
        ([], [], (0, 0, 0, True, None)),
        ([{"state": "open", "number": 1, "labels": ["agent-task", "hold"]}],
         [], (0, 0, 1, True, None)),
        ([{"status": "queued"}, {"status": "running"}],
         [{"heartbeat_at": 0}, {"finished_at": 42}], (1, 1, 0, False, 42)),
    ],
    ids=["zero", "held", "active"],
)
def test_queue_overview_inputs(tasks, workers, expected):
    overview = build_overview({"projects": [{"name": "synthetic", "tasks": tasks, "workers": workers}]})
    queue = overview["queue"]
    assert (queue["queued"], queue["in_progress"], overview["tasks"]["blocked"],
            queue["idle"], queue["last_agent_activity_at"]) == expected


def test_queue_display_and_refresh_wiring():
    assets = Path(__file__).resolve().parents[1] / "runtime/tower_assets"
    js = (assets / "tower.js").read_text(encoding="utf-8")
    html = (assets / "index.html").read_text(encoding="utf-8")
    assert 'id="stat-tasks-note"' in html.split('class="overview"', 1)[1].split('</section>', 1)[0]
    assert 'byId("stat-tasks-note").parentElement.append(queueSummary)' in js
    renderer = js.split('function renderQueue(overview) {', 1)[1].split('\n}', 1)[0]
    assert 'overview?.queue ?? {}' in renderer
    assert 'overview?.tasks?.blocked' in renderer
    assert 'hasWork(blocked) ? "Blocked"' in renderer
    assert 'queued === 0 && inProgress === 0 && blocked === 0 ? "Idle" : "Unknown"' in renderer
    assert 'integer(isCount(value) ? value : null)' in renderer
    assert 'localTime(Number.isFinite(activity) ? activity : null)' in renderer
    assert 'last_agent_activity_at: activity' in renderer
    assert 'queueSummary.textContent' in renderer
    refresh = js.split('async function refreshCohorts() {', 1)[1].split('\n}', 1)[0]
    success, failure = refresh.split('} catch {', 1)
    assert 'renderQueue(overview)' in success
    assert 'renderQueue()' in failure
    assert js.count('fetch("/api/overview"') == 2
    assert 'byId("refresh").addEventListener("click", () => refresh(true));' in js
