from pathlib import Path

from runtime.overview import build_overview


def test_stalled_panel_uses_overview_fields_and_empty_state():
    assets = Path(__file__).resolve().parents[1] / "runtime/tower_assets"
    html = (assets / "index.html").read_text(encoding="utf-8")
    js = (assets / "tower.js").read_text(encoding="utf-8")
    assert '<h2 id="stalled-title">Stalled tasks</h2>' in html
    assert 'id="stalled-tasks"' in html
    overview = build_overview({"projects": [], "workers": []})
    assert overview["stalled"] == []
    assert 'fetch("/api/overview"' in js
    assert 'renderStalled((await response.json()).stalled)' in js
    assert 'byId("stalled-tasks").replaceChildren(...rows)' in js
    assert 'message = "No stalled tasks observed"' in js
    assert 'text(task.agent, "unknown")' in js
    assert 'localTime(task.last_heartbeat_at)' in js
