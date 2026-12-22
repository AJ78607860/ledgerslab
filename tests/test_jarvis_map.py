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
    this.classList = { add: (c) => { set.add(c); sync(); }, remove: (c) => { set.delete(c); sync(); }, contains: (c) => cls().includes(c),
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


def test_the_replay_page_follows_the_timeline_and_marks_cut_titles():
    script = (ASSETS / "jarvis.js").read_text(encoding="utf-8")
    styles = (ASSETS / "jarvis.css").read_text(encoding="utf-8")
    page = (ASSETS / "jarvis.html").read_text(encoding="utf-8")
    assert "title.slice(0, 26)" not in script          # titles were cut mid-word with no mark
    assert 'brief(t.title, 28)' in script and '"…"' in script
    assert 'li.classList.toggle("now", i === at)' in script and "log.scrollTo" in script
    assert 'map.setLayout("orbit")' in script and 'map.setLayout("force")' in script
    assert ".replay-log li.now" in styles and "prefers-reduced-motion: reduce) { .node.agent.working .wires" in styles
    assert 'id="replay-time"' in page and 'id="replay-clock"' in page
