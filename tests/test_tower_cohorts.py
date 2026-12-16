import re
from pathlib import Path

from runtime.overview import build_overview


ASSETS = Path(__file__).resolve().parents[1] / "runtime" / "tower_assets"


def test_classic_tower_cohort_columns_match_overview_payload():
    html = (ASSETS / "index.html").read_text(encoding="utf-8")
    script = (ASSETS / "tower.js").read_text(encoding="utf-8")
    table = html.split('id="cohorts"', 1)[1].split("</table>", 1)[0]
    assert 'id="cohort-rows"' in table
    assert re.findall(r'<th scope="col">([^<]+)</th>', table) == [
        "Agent", "Model", "Function", "Runs (completed/total)", "Active time",
        "Input tokens", "Output tokens", "Estimated cost (USD)", "Usage sample size",
    ]

    cohort, = build_overview({"projects": [{"tasks": [], "workers": [
        {"agent_id": "a", "model": "m", "function": "build", "task": "o/r#1"},
    ]}]})["cohorts"]
    renderer = script.split("function renderCohorts(cohorts)", 1)[1].split(
        "async function refreshCohorts()", 1
    )[0]
    fields = re.findall(r"format\(cohort\.(\w+)", renderer)
    assert fields == [
        "agent", "model", "function", "completed_runs", "runs", "active_seconds",
        "input_tokens", "output_tokens", "cost_usd", "usage_reported_runs",
    ]
    assert set(fields) == cohort.keys()
    assert 'value == null ? "unknown"' in renderer
    assert 'cohortNotice("No cohorts observed.")' in renderer
    assert 'fetch("/api/overview"' in script
    assert "renderCohorts(overview.cohorts)" in script
