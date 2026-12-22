import json
import shutil
import subprocess
from pathlib import Path

import pytest

SOURCE = (Path(__file__).resolve().parents[1] / "runtime" / "tower_assets" / "tower.js").read_text(encoding="utf-8")
START = SOURCE.index("function stageHistory(runs)")
FUNC = SOURCE[START:SOURCE.index("function renderDetail(task)", START)]

HARNESS = """
const text = (v, f = "Unknown") => v == null || v === "" ? f : String(v);
const localTime = v => v == null ? "Unknown" : "T" + v;
const seconds = v => v == null ? "Unknown" : v + " s";
function elem(tag, label, cls) {
  return {tag, text: label, cls, children: [], attrs: {},
    append(...a) { this.children.push(...a); }, setAttribute(k, v) { this.attrs[k] = v; }};
}
%s
const runs = JSON.parse(process.argv[1]);
const out = stageHistory(runs);
console.log(JSON.stringify({tag: out.tag, text: out.text, label: out.attrs["aria-label"],
  items: out.children.map(li => li.children.join(""))}));
"""


def _run(runs):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    done = subprocess.run([node, "-e", HARNESS % FUNC, json.dumps(runs)],
                          capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


def _stage(i, **kw):
    row = {"function": f"role{i}", "agent_id": f"agent{i}", "vendor": f"vendor{i}", "model": f"cfg{i}",
           "response_models": [f"resp{i}"], "outcome": "success", "started_at": i, "active_seconds": i}
    row.update(kw)
    return row


def test_source_has_no_truncation_or_html_injection():
    assert "runs.slice(0, 5)" not in SOURCE
    assert "stageHistory(runs)" in SOURCE
    assert "innerHTML" not in FUNC
    assert "fetch(" not in FUNC


def test_seven_stages_all_shown_with_separate_models():
    out = _run([_stage(i) for i in range(1, 8)])
    assert len(out["items"]) == 7
    assert "7 observed" in out["label"]
    assert "response models resp3" in out["items"][2]
    assert "configured model cfg3" in out["items"][2]
    assert "vendor vendor3" in out["items"][2]
    assert "outcome success" in out["items"][2]


def test_missing_telemetry_stays_unknown():
    out = _run([{"function": "build", "started_at": None}])
    item = out["items"][0]
    assert "agent Unknown" in item and "vendor Unknown" in item
    assert "Exact response model unknown" in item
    assert "configured model Unknown" in item and "outcome Unknown" in item
    assert "started Unknown" in item


def test_empty_history_message():
    assert "No runtime stages" in _run([])["text"]


def test_retry_and_same_vendor_workers_distinguished():
    out = _run([_stage(1, function="build", vendor="v"), _stage(2, function="build", vendor="v")])
    assert "retry" not in out["items"][0]
    assert "retry: attempt 2" in out["items"][1]
    assert "same-vendor workers: 2" in out["items"][0]


def test_hostile_strings_are_plain_text():
    evil = "<img src=x onerror=alert(1)>"
    out = _run([_stage(1, agent_id=evil, response_models=[evil])])
    assert evil in out["items"][0]


def test_switch_task_ignores_late_response_from_previous_project():
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    select = SOURCE[SOURCE.index("async function selectTask("):SOURCE.index("function renderStalled(")]
    script = HARNESS.split("const runs =")[0] % FUNC + select + """
const assert = require("node:assert/strict");
let detailRequest = 0, selected, rendered = [];
const data = {projects: []}, waiting = [];
const byId = () => ({replaceChildren() { rendered = []; }});
const renderTasks = () => {};
const renderDetail = task => { rendered = stageHistory(task.runs).children; };
const fetch = () => new Promise(resolve => waiting.push(resolve));
const reply = agent_id => ({ok:true, json:async () => ({runs:[{agent_id}]})});
(async () => {
  const first = selectTask("alpha", 7);
  const second = selectTask("beta", 7);
  waiting[1](reply("beta-worker"));
  await second;
  waiting[0](reply("alpha-worker"));
  await first;
  assert.match(JSON.stringify(rendered), /beta-worker/);
  assert.doesNotMatch(JSON.stringify(rendered), /alpha-worker/);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run([node, "-e", script], check=True, timeout=10)


def test_unknown_vendors_and_roles_are_never_grouped_or_counted():
    """QA on #209: "Unknown" is a display fallback, not a grouping key. Two runs
    with unknown vendors are not "same-vendor workers", and two runs with
    unknown roles are not retries of one role."""
    out = _run([_stage(1, function=None, vendor=None, agent_id="a"),
                _stage(2, function=None, vendor=None, agent_id="b")])
    joined = "".join(out["items"])
    assert "same-vendor workers" not in joined
    assert "retry: attempt" not in joined
    assert "vendor Unknown" in out["items"][0]
    # Observed duplicates are still grouped and counted.
    out = _run([_stage(1, function="review", vendor="openai", agent_id="a"),
                _stage(2, function="review", vendor="openai", agent_id="b")])
    joined = "".join(out["items"])
    assert "same-vendor workers: 2 agents from openai" in joined
    assert "retry: attempt 2 of this role" in joined


def test_missing_identities_do_not_create_groups_or_retries():
    rows = _run([{"agent_id": "a"}, {"agent_id": "b"},
                 {"agent_id": "c", "vendor": "Unknown", "function": " "},
                 {"agent_id": "d", "vendor": "Unknown", "function": " "},
                 {"vendor": "v"}, {"vendor": "v", "agent_id": "a"}])["items"]
    assert len(rows) == 6
    assert "vendor Unknown" in rows[0]
    assert all("same-vendor workers" not in row and "retry:" not in row for row in rows)
