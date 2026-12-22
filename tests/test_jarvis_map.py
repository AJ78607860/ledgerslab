"""Quadrahelm's map (runtime/tower_assets/jarvis-map.js): the glitches seen in the
Time Machine recording of 21 December 2026 stay fixed.

The map is run in Node against a minimal stand-in for the browser's SVG DOM
(no browser needed): the same graph twice redraws nothing, lines stay joined
to their nodes, labels never overlap, and the camera keeps the whole graph in
the panel when the panel changes size (leaving full screen). Synthetic data only.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[1] / "runtime" / "tower_assets"

# A stand-in for the browser: just enough SVG DOM for the map to build, lay out and paint.
DOM = r"""
const frames = []; let clock = 0; const observers = [];
class El {
  constructor(tag) { this.tag = tag; this.attrs = {}; this.children = []; this.parent = null; this.listeners = {}; this.textContent = "";
    const set = new Set(); const self = this;
    this.classList = { add: (c) => { set.add(c); sync(); }, remove: (c) => { self.attrs.class = cls().filter((x) => x !== c).join(" "); }, contains: (c) => cls().includes(c),
      toggle: (c, on) => { const has = cls().includes(c); const want = on === undefined ? !has : !!on; const list = cls().filter((x) => x !== c); if (want) list.push(c); self.attrs.class = list.join(" "); return want; } };
    const cls = () => (self.attrs.class || "").split(/\s+/).filter(Boolean);
    const sync = () => { const list = cls().filter((x) => !set.has(x)); self.attrs.class = [...list, ...set].join(" "); set.clear(); };
    this.style = { setProperty: (k, v) => { self.attrs["style:" + k] = v; }, zoom: "" };
    this.clientWidth = 0; this.clientHeight = 0; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  append(...kids) { for (const k of kids) { k.parent = this; this.children.push(k); } }
  remove() { if (this.parent) { this.parent.children = this.parent.children.filter((c) => c !== this); this.parent = null; } }
  replaceChildren(...kids) { for (const c of this.children) c.parent = null; this.children = []; this.append(...kids); }
  addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
  removeEventListener() {}
  fire(t, ev) { for (const f of this.listeners[t] || []) f(ev); }
  setPointerCapture() {}
  getBoundingClientRect() { return {left: 0, top: 0, width: this.clientWidth, height: this.clientHeight}; }
  all(pred, out = []) { for (const c of this.children) { if (pred(c)) out.push(c); c.all(pred, out); } return out; }
}
global.window = global;
global.document = { createElementNS: (ns, tag) => new El(tag), documentElement: new El("html"), fonts: null };
global.matchMedia = () => ({matches: false});
global.requestAnimationFrame = (f) => { frames.push(f); };
global.performance = { now: () => clock };
global.ResizeObserver = class { constructor(f) { this.f = f; observers.push(this); } observe() {} };
const run = (n) => { for (let i = 0; i < n; i++) { clock += 16; const batch = frames.splice(0); for (const f of batch) f(clock); } };
const resize = (el, w, h) => { el.clientWidth = w; el.clientHeight = h; for (const o of observers) o.f(); };
"""

CHECK = r"""
require(process.argv[2]);
const out = {};
const boxesOf = (m) => [...m.nodes.values()].filter((n) => n.el).map((n) => ({id: n.id, x0: n.x + n.box.x0, x1: n.x + n.box.x1, y0: n.y + n.box.y0, y1: n.y + n.box.y1}));
const overlapping = (m) => { const b = boxesOf(m); let n = 0; for (let i = 0; i < b.length; i++) for (let j = i + 1; j < b.length; j++)
  if (Math.min(b[i].x1, b[j].x1) - Math.max(b[i].x0, b[j].x0) > .5 && Math.min(b[i].y1, b[j].y1) - Math.max(b[i].y0, b[j].y0) > .5) n++; return n; };
const outside = (m, el) => { const {x, y, k} = m.transform; return boxesOf(m).filter((b) => b.x0 * k + x < -1 || b.x1 * k + x > el.clientWidth + 1 || b.y0 * k + y < -1 || b.y1 * k + y > el.clientHeight + 1).length; };
const loose = (m) => m.edges.filter((e) => { const d = (e.el.getAttribute("d") || "").match(/-?[\d.]+/g).map(Number), s = m.nodes.get(e.source), t = m.nodes.get(e.target);
  return Math.hypot(d[0] - s.x, d[1] - s.y) > .2 || Math.hypot(d[d.length - 2] - t.x, d[d.length - 1] - t.y) > .2; }).length;
const graph = (tasks, agents) => { const nodes = [], edges = [];
  for (let a = 0; a < agents; a++) nodes.push({id: "agent:peer-" + a, kind: "agent", label: "peer-" + a, initial: "A", classes: "idle"});
  for (let t = 0; t < tasks; t++) { const id = "task:Lab#" + (100 + t);
    nodes.push({id, kind: "task", project: "Lab", label: "#" + (100 + t), sub: "A title of about this length…", classes: ""});
    for (let a = 0; a <= t % agents; a++) edges.push({source: "agent:peer-" + ((t + a) % agents), target: id, kind: "works", active: false}); }
  return {nodes, edges}; };
const copy = (g) => ({nodes: g.nodes.map((n) => ({...n})), edges: g.edges.map((e) => ({...e}))});

// 1. The Time Machine's orbit, in a small panel and in full screen.
{ const el = new El("div"); resize(el, 420, 330);
  const m = new JarvisMap(el, {}); m.setLayout("orbit"); m.setInsets({top: 34, bottom: 26});
  const g = graph(12, 4); m.setData(g.nodes, g.edges); run(500);
  out.orbit_small = {overlaps: overlapping(m), outside: outside(m, el), loose: loose(m), compact: !!m.compact};
  const firstEl = m.nodes.get("task:Lab#100").el, firstEdge = m.edges[0].el;
  // The replay hands the map the same graph on every frame: nothing is rebuilt.
  for (let i = 0; i < 30; i++) { const c = copy(g); m.setData(c.nodes, c.edges); run(1); }
  out.same_graph = {node_kept: m.nodes.get("task:Lab#100").el === firstEl, edge_kept: m.edges[0].el === firstEdge, alpha_settling: m.alpha < .2};
  // A state change (an agent starts work) keeps every element and only changes classes.
  const c = copy(g); c.nodes[0].classes = "working"; c.edges[0].active = true; m.setData(c.nodes, c.edges);
  out.state_change = {node_kept: m.nodes.get("task:Lab#100").el === firstEl, classes: m.nodes.get("agent:peer-0").el.getAttribute("class")};
  // Into full screen, then back out: the graph is framed again each time.
  resize(el, 1440, 860); m.setInsets({top: 96, bottom: 150, left: 250, right: 250}); run(500);
  out.orbit_full = {overlaps: overlapping(m), outside: outside(m, el), loose: loose(m), compact: !!m.compact};
  resize(el, 420, 330); m.setInsets({top: 34, bottom: 26}); run(500);
  out.after_full_screen = {overlaps: overlapping(m), outside: outside(m, el), loose: loose(m)};
  // A new agent and task arriving mid-replay still leaves nothing overlapping.
  const g2 = graph(13, 5); m.setData(g2.nodes, g2.edges); run(500);
  out.grown = {overlaps: overlapping(m), outside: outside(m, el), loose: loose(m)};
  // The person takes the camera: it is left where they put it, until Fit.
  const before = {...m.transform};
  m.root.fire("wheel", {preventDefault() {}, clientX: 100, clientY: 100, deltaY: -400}); const zoomed = {...m.transform}; run(120);
  out.manual = {moved: zoomed.k !== before.k, left_alone: m.transform.k === zoomed.k && m.transform.x === zoomed.x};
  m.fit(); run(5); out.manual.fit_again = outside(m, el) === 0;
}
// 2. The live map (force layout): labels on a small graph never overlap, and it comes to rest.
{ const el = new El("div"); resize(el, 900, 520);
  const m = new JarvisMap(el, {});
  const g = graph(8, 4); g.nodes.push({id: "project:Lab", kind: "project", label: "Lab", sub: "active"});
  for (const n of g.nodes) if (n.kind === "task") g.edges.push({source: "project:Lab", target: n.id, kind: "contains"});
  m.setData(g.nodes, g.edges); run(1200);
  const at = [...m.nodes.values()].map((n) => [n.x, n.y]); run(120);
  const drift = Math.max(...[...m.nodes.values()].map((n, i) => Math.hypot(n.x - at[i][0], n.y - at[i][1])));
  out.live = {overlaps: overlapping(m), outside: outside(m, el), loose: loose(m), at_rest: drift < .01, straight: /^M[-\d.,]+ L[-\d.,]+$/.test(m.edges[0].el.getAttribute("d"))};
}
// 3. The Time Machine is read-only: a recorded task dropped on an agent reports nothing.
{ const el = new El("div"); resize(el, 900, 600);
  const drops = [];
  const m = new JarvisMap(el, {onDropTask: (task, agent) => drops.push(task.id + ">" + agent.id)});
  const g = graph(2, 1); m.setData(g.nodes, g.edges); run(300);
  const drag = () => { const task = m.nodes.get("task:Lab#100"), agent = m.nodes.get("agent:peer-0");
    const at = {clientX: agent.x * m.transform.k + m.transform.x, clientY: agent.y * m.transform.k + m.transform.y};
    task.el.fire("pointerdown", {stopPropagation() {}, pointerId: 1}); task.el.fire("pointermove", at); task.el.fire("pointerup", at); };
  drag(); const live = drops.length;
  m.setReadOnly(true); m.setLayout("orbit"); run(300); drag();
  out.read_only = {live_drop_reported: live === 1, replay_drops: drops.length - live};
  m.setReadOnly(false); out.read_only.off_again = m.readOnly === false;
}
// 4. The camera the person moved stays put when the panel changes size, and Fit hands it back.
{ const el = new El("div"); resize(el, 1440, 860);
  const m = new JarvisMap(el, {}); m.setLayout("orbit");
  const g = graph(6, 3); m.setData(g.nodes, g.edges); run(300);
  el.fire("keydown", {key: "+"}); el.fire("keydown", {key: "ArrowLeft"}); const mine = {...m.transform};
  resize(el, 1380, 860); m.setInsets({top: 34, bottom: 26}); run(300);
  out.camera = {kept: m.transform.k === mine.k && m.transform.x === mine.x && m.transform.y === mine.y};
  m.fit(); run(5); out.camera.fit_frames = outside(m, el) === 0 && m.transform.k !== mine.k;
}
// 5. A project collapsed on the live map hides nothing in the replay.
{ const el = new El("div"); resize(el, 900, 600);
  const m = new JarvisMap(el, {});
  const g = graph(3, 2); g.nodes.push({id: "project:Lab", kind: "project", label: "Lab"});
  m.setData(g.nodes, g.edges); run(50);
  m.nodes.get("project:Lab").el.fire("dblclick", {stopPropagation() {}});
  const hidden = !m.nodes.get("task:Lab#100").el;
  m.setLayout("orbit"); const r = graph(3, 2); m.setData(r.nodes, r.edges); run(50);
  out.collapsed = {hidden_live: hidden, shown_in_replay: [...m.nodes.values()].filter((n) => n.kind === "task" && n.el).length};
}
// 6. A change of colour alone redraws the line in the new colour.
{ const el = new El("div"); resize(el, 900, 600);
  const m = new JarvisMap(el, {}); const g = graph(1, 1);
  g.edges[0].colour = "red"; m.setData(g.nodes, g.edges); run(5);
  const c = copy(g); c.edges[0].colour = "blue"; m.setData(c.nodes, c.edges);
  out.colour = m.edges[0].el.attrs["style:--vc"];
}
// 7. More tasks than one ring holds: numbers on several rings, none touching, all in the panel.
for (const [name, tasks, agents, w, h, insets] of [["crowd_one_agent", 30, 1, 1440, 950, {top: 96, bottom: 150, left: 286, right: 286}],
    ["crowd_eight_agents", 60, 8, 1440, 950, {top: 96, bottom: 150, left: 286, right: 286}], ["crowd_small_panel", 30, 2, 420, 330, {top: 34, bottom: 26}]]) {
  const el = new El("div"); resize(el, w, h);
  const m = new JarvisMap(el, {}); m.setLayout("orbit"); m.setInsets(insets);
  const g = graph(tasks, agents); m.setData(g.nodes, g.edges); run(700);
  const circles = [...m.nodes.values()].filter((n) => n.kind === "task"); let touching = 0;
  for (let i = 0; i < circles.length; i++) for (let j = i + 1; j < circles.length; j++) if (Math.hypot(circles[i].x - circles[j].x, circles[i].y - circles[j].y) < 2 * m._radius(circles[i])) touching++;
  out[name] = {overlaps: overlapping(m), outside: outside(m, el), loose: loose(m), circles_touching: touching, crowded: m.crowded};
}
// 8. The live map with many tasks on one agent: every label clear of the others.
{ const el = new El("div"); resize(el, 1200, 700);
  const m = new JarvisMap(el, {}); const nodes = [{id: "agent:peer-0", kind: "agent", label: "peer-0", initial: "A"}], edges = [];
  for (let t = 0; t < 33; t++) { const id = "task:Lab#" + (200 + t); nodes.push({id, kind: "task", project: "Lab", label: "#" + (200 + t), sub: "A title of about this length…"}); edges.push({source: "agent:peer-0", target: id, kind: "works"}); }
  m.setData(nodes, edges); run(1500);
  out.live_dense = {overlaps: overlapping(m), loose: loose(m), nodes: m.nodes.size};
}
// 9. What the record shows at a moment (the Time Machine's counts, panels and lines).
{ const ev = (ts, kind, agent, task, fn = "build") => ({ts, kind: "stage." + kind, agent: "agent:" + agent, task, project: "Lab", function: fn});
  // One peer starts two tasks and finishes only the first: it is still working.
  const two = JarvisMap.replayState([ev(10, "started", "a", 1), ev(20, "started", "a", 2), ev(30, "passed", "a", 1)], 30, {from: 0, to: 100});
  const a = two.agents[0];
  out.two_tasks = {working: a.working, open: a.open.map((o) => o.task), unconfirmed: a.unconfirmed, stats: two.stats,
    active: two.edges.filter((e) => e.kind === "works" && e.active).map((e) => e.target), at: two.at,
    states: Object.fromEntries(two.tasks.map((x) => [x.number, x.state]))};
  // A to B on one task and B to A on another: one line for the pair.
  const both = JarvisMap.replayState([ev(1, "passed", "a", 1), ev(2, "started", "b", 1, "review"), ev(3, "passed", "b", 2), ev(4, "started", "a", 2, "review")], 9, {from: 0, to: 10});
  // A, then B, then A again, then C: the lines are A-B and A-C, never B-C.
  const back = JarvisMap.replayState([ev(1, "passed", "a", 7), ev(2, "rejected", "b", 7, "review"), ev(3, "passed", "a", 7), ev(4, "started", "c", 7, "review")], 9, {from: 0, to: 10});
  const pairs = (r) => r.edges.filter((e) => e.kind === "handoff").map((e) => [e.source, e.target].sort().join("+")).sort();
  out.handoffs = {both_ways: pairs(both), return_visit: pairs(back)};
  // Before the first event nothing is known; a verified task says so; totals count events up to the moment only.
  const run3 = [ev(5, "started", "a", 3), ev(6, "passed", "a", 3), ev(7, "started", "b", 3, "verify"), ev(8, "passed", "b", 3, "verify"), ev(9, "failed", "a", 4)];
  const early = JarvisMap.replayState(run3, 1, {from: 0, to: 10}), mid = JarvisMap.replayState(run3, 7, {from: 0, to: 10}), end = JarvisMap.replayState(run3, 10, {from: 0, to: 10});
  out.timeline = {early: [early.at, early.agents.length, early.tasks.length, early.stats.passed], mid: mid.stats, end: end.stats,
    verified: end.tasks.find((x) => x.number === 3).state, failed: end.tasks.find((x) => x.number === 4).state,
    busy_total: end.agents.reduce((n, x) => n + x.busy.reduce((p, q) => p + q, 0), 0)};
  // A starts a build with no recorded outcome, then B verifies the same task: the start stays on
  // record as open, but it is unconfirmed, and nothing is shown as work going on.
  const lost = JarvisMap.replayState([ev(1, "started", "a", 34), ev(2, "passed", "b", 34, "verify")], 9, {from: 0, to: 10});
  const la = lost.agents.find((x) => x.id === "agent:a");
  out.unconfirmed = {open: la.open.length, working: la.working, unconfirmed: la.unconfirmed, stats: lost.stats,
    active_edges: lost.edges.filter((e) => e.active).length, task_state: lost.tasks[0].state, task_open: lost.tasks[0].open};
  // What one answer from the history endpoint lets the page show.
  const rows = (n, project) => Array.from({length: n}, (_, i) => ({ts: 100 + i, kind: "stage.started", project, task: i, agent: "agent:a"}));
  const win = (data, project) => { const w = JarvisMap.replayWindow(data, {project, since: 50, now: 900, limit: 4}); return w.ok ? [w.events.length, w.cut, w.empty, w.to, w.from] : "failed"; };
  out.window = {other_project_cut: win({events: rows(4, "Other"), truncated: true}, "Lab"), none: win({events: [], truncated: false}, "Lab"),
    whole: win({events: rows(3, "Lab"), truncated: false}, "Lab"), cut: win({events: rows(4, "Lab"), truncated: true}, "Lab"),
    old_server: win({events: rows(4, "Lab")}, "Lab"), failed: [win(null, "Lab"), win({}, "Lab")],
    // An operator's audit entry carries no project: it is shown, but it is no sign of Lab's own history.
    audit_then_other_cut: win({events: [{ts: 100, kind: "runtime.audit", project: null, actor: "operator", action: "run"}, ...rows(3, "Other")], truncated: true}, "Lab"),
    audit_only_whole: win({events: [{ts: 100, kind: "runtime.audit", project: null}], truncated: false}, "Lab"),
    all_projects_cut: win({events: rows(4, "Other"), truncated: true}, "")};
  out.insets = [JarvisMap.replayInsets({full: false, panels: false}), JarvisMap.replayInsets({full: true, panels: true}), JarvisMap.replayInsets({full: true, panels: false}), JarvisMap.replayInsets({full: false, panels: true})];
}
// 10. Leaving a crowded replay for the live map: titles are back, and the orbit never thins its own labels.
{ const el = new El("div"); resize(el, 1440, 950);
  const m = new JarvisMap(el, {}); m.setLayout("orbit"); m.setInsets({top: 96, bottom: 150, left: 286, right: 286});
  const g = graph(60, 8); m.setData(g.nodes, g.edges); run(700);
  const cls = () => (el.attrs.class || "").split(/\s+/);
  out.crowded_view = {crowded: m.crowded, thinned: cls().includes("far") || cls().includes("mid")};
  // A phone held upright, full screen: every ring still inside the map.
  resize(el, 390, 844); m.setInsets({top: 96, bottom: 150}); run(900); m.fit(); run(60);
  out.crowded_phone = {overlaps: overlapping(m), outside: outside(m, el)};
  // Far more tasks than any ring holds, in a very small panel: still whole, below the live map's quarter-size floor.
  { const el2 = new El("div"); resize(el2, 300, 420); const m2 = new JarvisMap(el2, {}); m2.setLayout("orbit"); m2.setInsets({top: 34, bottom: 26});
    const big = graph(160, 8); m2.setData(big.nodes, big.edges); run(900); m2.fit(); run(60);
    out.crowded_tiny = {overlaps: overlapping(m2), outside: outside(m2, el2), scale_below_quarter: m2.transform.k < .25};
    // Zooming out from there never zooms in (the keys and the wheel used to jump to a fifth and clip the rings).
    const at = m2.transform.k; el2.fire("keydown", {key: "-"}); const key = m2.transform.k;
    m2.fit(); run(5); m2.root.fire("wheel", {preventDefault() {}, clientX: 150, clientY: 210, deltaY: 400}); const wheel = m2.transform.k;
    m2.fit(); run(5); el2.fire("keydown", {key: "+"}); const closer = m2.transform.k;
    out.zoom_out = {fit_scale_small: at < .2, minus_no_larger: key <= at, wheel_no_larger: wheel <= at, plus_larger: closer > at}; }
  // The live map keeps its own floor: Fit stops at a quarter, and zooming out stops at a fifth.
  { const el3 = new El("div"); resize(el3, 900, 600); const m3 = new JarvisMap(el3, {}); const g3 = graph(4, 2); m3.setData(g3.nodes, g3.edges); run(200);
    for (let i = 0; i < 40; i++) el3.fire("keydown", {key: "-"}); const low = m3.transform.k;
    for (let i = 0; i < 60; i++) el3.fire("keydown", {key: "+"});
    out.live_zoom = {floor: Math.round(low * 100) / 100, ceiling: Math.round(m3.transform.k * 100) / 100}; }
  m.setLayout("force"); const two = graph(2, 1); m.setData(two.nodes, two.edges); run(200);
  const t = m.nodes.get("task:Lab#100");
  out.after_crowded = {crowded: m.crowded, compact: !!m.compact, class_left: cls().includes("crowded") || cls().includes("compact"), title_has_room: t.box.x1 - t.box.x0 > 100};
}
// 11. A fit asked for a moment later (after full screen, after a change of view) yields to the person.
{ const el = new El("div"); resize(el, 1440, 860);
  const m = new JarvisMap(el, {}); const g = graph(6, 3); m.setData(g.nodes, g.edges); run(300);
  m.fitSoon(300); run(5); el.fire("keydown", {key: "+"}); el.fire("keydown", {key: "ArrowRight"}); const mine = {...m.transform};
  run(60);   // well past the 300 ms
  const kept = m.transform.k === mine.k && m.transform.x === mine.x;
  m.fitSoon(300); run(30); out.fit_soon = {input_wins: kept, fits_when_left_alone: m.follow === true && outside(m, el) === 0};
}
// 12. Titles are cut at a word and marked; a late answer is dropped.
{ out.brief = [JarvisMap.brief("Fix notification configuration settings", 28), JarvisMap.brief("Control Tower: show the queue, blockers and last observed action", 28),
               JarvisMap.brief("Supercalifragilisticexpialidocious-and-more", 20), JarvisMap.brief("Short title", 28),
               JarvisMap.brief("Fix supercalifragilisticexpialidocious settings", 28)];
  const requests = JarvisMap.latest(); const first = requests.begin(), second = requests.begin();
  const then = [first(), second()]; requests.cancel();
  out.latest = {first_dropped: then[0] === false, second_current: then[1] === true, none_after_leaving: second() === false};
}
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is not installed; the map's behaviour is checked where it is")
    script = tmp_path_factory.mktemp("map") / "check.js"
    script.write_text(DOM + CHECK, encoding="utf-8")
    done = subprocess.run([node, str(script), str(ASSETS / "jarvis-map.js")],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("case", ["orbit_small", "orbit_full", "after_full_screen", "grown", "live"])
def test_labels_never_overlap_and_the_whole_graph_stays_in_the_panel(result, case):
    assert result[case]["overlaps"] == 0
    assert result[case]["outside"] == 0   # nothing clipped, including after leaving full screen
    assert result[case]["loose"] == 0     # every line starts and ends on its nodes


def test_the_same_graph_again_rebuilds_nothing(result):
    assert result["same_graph"] == {"node_kept": True, "edge_kept": True, "alpha_settling": True}


def test_a_change_of_state_keeps_the_elements_and_updates_their_classes(result):
    assert result["state_change"]["node_kept"] is True
    assert "working" in result["state_change"]["classes"]


def test_a_small_panel_shows_task_numbers_only_and_full_screen_the_titles(result):
    assert result["orbit_small"]["compact"] is True
    assert result["orbit_full"]["compact"] is False


def test_the_camera_is_left_alone_once_the_person_moves_it_until_fit(result):
    assert result["manual"] == {"moved": True, "left_alone": True, "fit_again": True}


def test_the_live_map_comes_to_rest_and_keeps_straight_lines(result):
    assert result["live"]["at_rest"] is True
    assert result["live"]["straight"] is True


def test_a_recorded_task_dropped_on_an_agent_reports_nothing(result):
    """QA on #240 (blocker): the replay could reach the live command service."""
    assert result["read_only"] == {"live_drop_reported": True, "replay_drops": 0, "off_again": True}
    script = (ASSETS / "jarvis.js").read_text(encoding="utf-8")
    drop = script[script.index("onDropTask: (task, agent) => {"):]
    assert drop.index("if (replay || replayMode) return;") < drop.index("ask(`send ")   # refused before any command
    assert "map.setReadOnly(true);" in script and "map.setReadOnly(false)" in script


def test_the_camera_the_person_moved_survives_a_change_of_panel_size(result):
    assert result["camera"] == {"kept": True, "fit_frames": True}


def test_a_project_collapsed_on_the_live_map_hides_nothing_in_the_replay(result):
    assert result["collapsed"] == {"hidden_live": True, "shown_in_replay": 3}


def test_a_line_takes_a_new_colour_when_only_its_colour_changes(result):
    assert result["colour"] == "blue"


@pytest.mark.parametrize("case", ["crowd_one_agent", "crowd_eight_agents", "crowd_small_panel"])
def test_a_ring_too_full_for_its_labels_goes_to_numbers_on_more_rings(result, case):
    # A small panel already shows numbers only, so one ring may still do there.
    assert result[case]["crowded"] is (case != "crowd_small_panel")
    assert result[case]["overlaps"] == 0 and result[case]["circles_touching"] == 0
    assert result[case]["outside"] == 0 and result[case]["loose"] == 0


def test_many_tasks_on_one_agent_keep_their_labels_apart_on_the_live_map(result):
    assert result["live_dense"] == {"overlaps": 0, "loose": 0, "nodes": 34}


def test_an_agent_with_a_stage_still_open_is_working(result):
    two = result["two_tasks"]
    assert two["working"] is True and two["open"] == [2] and two["unconfirmed"] == 0 and two["at"] == 2
    assert two["active"] == ["task:Lab#2"] and two["states"] == {"1": "passed", "2": "working"}
    assert two["stats"] == {"open_agents": 1, "open_tasks": 1, "unconfirmed": 0, "seen": 2, "passed": 1, "rejected": 0, "failed": 0}


def test_a_start_the_record_has_moved_past_stays_open_but_is_not_shown_as_work(result):
    """QA on #240 (re-review): an unmatched start proves a start, not work still going on."""
    lost = result["unconfirmed"]
    assert lost["open"] == 1 and lost["task_open"] == ["agent:a"]      # never closed by guesswork
    assert lost["working"] is False and lost["unconfirmed"] == 1 and lost["active_edges"] == 0
    assert lost["task_state"] == "verified"
    assert lost["stats"]["open_agents"] == 1 and lost["stats"]["open_tasks"] == 1 and lost["stats"]["unconfirmed"] == 1
    script = (ASSETS / "jarvis.js").read_text(encoding="utf-8")
    assert 'stat("agents with a stage open")' in script and 'stat("tasks with a stage open")' in script
    assert "working now" not in script and "in progress now" not in script
    assert '"no outcome recorded: "' in script


def test_a_cut_window_with_nothing_for_the_project_is_unknown_not_empty(result):
    w = result["window"]
    assert w["other_project_cut"] == [0, True, "unknown", 103, 50]     # may hold later events: not "none"
    assert w["none"] == [0, False, "none", 900, 50]
    assert w["whole"] == [3, False, None, 900, 70]
    assert w["cut"] == [4, True, None, 103, 70] and w["old_server"] == [4, True, None, 103, 70]
    assert w["failed"] == ["failed", "failed"]
    # QA on #240 (third review): a projectless audit entry made a cut window look like Lab's own, complete history.
    assert w["audit_then_other_cut"][1:3] == [True, "unknown"]
    assert w["audit_only_whole"] == [1, False, None, 900, 70]             # a whole window with only an audit entry is known
    assert w["all_projects_cut"] == [4, True, None, 103, 70]               # no project chosen: every returned event counts
    script = (ASSETS / "jarvis.js").read_text(encoding="utf-8")
    load = script[script.index('if (win.empty === "unknown") {'):script.index("replay = {events: evs, from: win.from")]
    assert "blank(" in load and "cutNote()" in load and "return;" in load      # dashes and the notice, never four zeroes


def test_leaving_a_crowded_replay_gives_the_live_map_its_titles_back(result):
    assert result["crowded_view"] == {"crowded": True, "thinned": False}      # the orbit never hides its own numbers by zoom
    assert result["after_crowded"] == {"crowded": False, "compact": False, "class_left": False, "title_has_room": True}


def test_a_crowded_orbit_fits_a_phone_held_upright(result):
    assert result["crowded_phone"] == {"overlaps": 0, "outside": 0}
    # The old floor of a quarter size left rings outside a small panel.
    assert result["crowded_tiny"] == {"overlaps": 0, "outside": 0, "scale_below_quarter": True}


def test_zooming_out_never_zooms_in(result):
    """QA on #240 (third review): below a fifth, minus and the wheel jumped up to a fifth and clipped the rings."""
    assert result["zoom_out"] == {"fit_scale_small": True, "minus_no_larger": True, "wheel_no_larger": True,
                                  "plus_larger": True}
    assert result["live_zoom"] == {"floor": 0.2, "ceiling": 3}             # the live map's own limits are unchanged


def test_the_room_round_the_replay_follows_the_panel_also_while_paused(result):
    small, shown, hidden, small_again = result["insets"]
    assert small == small_again == {"top": 34, "bottom": 26, "left": 0, "right": 0}
    assert shown == {"top": 96, "bottom": 150, "left": 286, "right": 286}
    assert hidden == {"top": 96, "bottom": 150, "left": 0, "right": 0}           # no room kept for panels that are not shown
    script = (ASSETS / "jarvis.js").read_text(encoding="utf-8")
    page = script[script.index("PAGES.replay = {"):script.index("PAGES.performance = {")]
    # Decided from the panels themselves: a measured width disagrees with the
    # style sheet when the page is scaled to fit (QA on #240, fourth review).
    assert 'panels: getComputedStyle(sides[0]).display !== "none"' in page and "shell.clientWidth" not in page
    assert 'window.addEventListener("resize", makeRoom);' in page                # not only when the replay redraws
    assert 'window.removeEventListener("resize", makeRoom);' in page
    assert "const onFull = () => { makeRoom();" in page
    styles = (ASSETS / "jarvis.css").read_text(encoding="utf-8")
    assert "@media (min-width: 1100px) {\n  .map-shell:fullscreen .replay-side" in styles   # the same width as the style sheet


def test_a_fit_waiting_to_happen_yields_to_the_person(result):
    assert result["fit_soon"] == {"input_wins": True, "fits_when_left_alone": True}
    script = (ASSETS / "jarvis.js").read_text(encoding="utf-8")
    assert "setTimeout(() => map.fit()" not in script and script.count("map.fitSoon(") == 2


def test_hand_offs_follow_each_tasks_own_order_one_line_a_pair(result):
    assert result["handoffs"]["both_ways"] == ["agent:a+agent:b"]
    assert result["handoffs"]["return_visit"] == ["agent:a+agent:b", "agent:a+agent:c"]


def test_counts_cover_the_events_up_to_the_replay_position_only(result):
    t = result["timeline"]
    assert t["early"] == [-1, 0, 0, 0]
    assert t["mid"] == {"open_agents": 1, "open_tasks": 1, "unconfirmed": 0, "seen": 1, "passed": 1, "rejected": 0, "failed": 0}
    assert t["end"] == {"open_agents": 0, "open_tasks": 0, "unconfirmed": 0, "seen": 2, "passed": 2, "rejected": 0, "failed": 1}
    assert t["verified"] == "verified" and t["failed"] == "failed" and t["busy_total"] == 5


def test_titles_are_cut_at_a_word_and_a_late_answer_is_dropped(result):
    assert result["brief"] == ["Fix notification…", "Control Tower: show the…", "Supercalifragilisti…", "Short title", "Fix…"]
    assert result["latest"] == {"first_dropped": True, "second_current": True, "none_after_leaving": True}


def test_the_replay_page_shows_unknown_not_zero_and_stays_marked_historical():
    script = (ASSETS / "jarvis.js").read_text(encoding="utf-8")
    page = script[script.index("PAGES.replay = {"):script.index("PAGES.performance = {")]
    assert 'h("b", {text: "0"})' not in page and 'const UNKNOWN = "–";' in page       # counts start unknown
    mount = page[:page.index("async function load()")]
    assert '$("replay-banner").hidden = false;' in mount                              # before any history has loaded
    load = page[page.index("async function load()"):page.index("function follow(t)")]
    assert load.index("requests.begin()") < load.index("await api(") < load.index("if (!current()) return;")
    assert load.count("blank(") == 3 and "JarvisMap.replayWindow(" in load            # loading, failure and an unknown window all clear the map
    leave = page[page.index("return {leave() {"):]
    assert "requests.cancel();" in leave and "replayMode = false" in leave and "LIVE_MAP_LABEL" in leave
    assert "if (replay || replayMode || !state || !map) return;" in script            # the live graph is never drawn into the replay
    assert "Historical replay of recorded events, not live." in page


def test_the_replay_page_follows_the_timeline_and_marks_cut_titles():
    script = (ASSETS / "jarvis.js").read_text(encoding="utf-8")
    styles = (ASSETS / "jarvis.css").read_text(encoding="utf-8")
    page = (ASSETS / "jarvis.html").read_text(encoding="utf-8")
    assert "title.slice(0, 26)" not in script          # titles were cut mid-word with no mark
    assert 'brief(t.title, 28)' in script and '"…"' in (ASSETS / "jarvis-map.js").read_text(encoding="utf-8")
    assert 'li.classList.toggle("now", i === at)' in script and "log.scrollTo" in script
    assert 'map.setLayout("orbit")' in script and 'map.setLayout("force")' in script
    assert ".replay-log li.now" in styles and "prefers-reduced-motion: reduce) { .node.agent.working .wires" in styles
    assert 'id="replay-time"' in page and 'id="replay-clock"' in page
