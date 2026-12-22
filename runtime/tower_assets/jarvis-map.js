"use strict";
// Quadrahelm live intelligence map: a small graph in SVG with zoom, pan,
// draggable nodes, collapsible project groups and event-driven animations.
// It draws only what it is given; it never invents activity.
//
// Two layouts share one renderer:
//   "force"  the live map: a force-directed graph (agents, projects, tasks, pull requests);
//   "orbit"  the Time Machine: agents on an inner ring round the core, the
//            tasks they touched on an outer ring, labels pointing outwards.
// The camera frames the graph by itself and follows it as it grows or the
// panel changes size, until the person pans or zooms; "Fit" hands it back.
(() => {
  const NS = "http://www.w3.org/2000/svg";
  const TAU = Math.PI * 2;
  const reduced = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  function svg(tag, attrs, parent) {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
    if (parent) parent.append(el);
    return el;
  }
  const RADIUS = {project: 26, agent: 20, task: 13, pr: 8};
  const ORBIT = {agent: 56, task: 10, inner: 152, outer: 300};
  const GAP = 5;      // clear space kept between two labels
  const DENSE = 24;   // above this the live map thins labels by zoom instead of spacing them
  // What a node looks like. While this is unchanged its element is kept, so
  // redrawing the same graph costs nothing and restarts no animation.
  const SHAPE = ["kind", "label", "sub", "check", "logo", "initial", "title", "aria", "colour"];
  const OPTIONAL = ["sub", "check", "logo", "initial", "title", "aria", "colour", "classes", "hidden", "project", "depth"];

  class JarvisMap {
    constructor(container, {onSelect, onDropTask} = {}) {
      this.container = container;
      this.onSelect = onSelect || (() => {});
      this.onDropTask = onDropTask || (() => {});
      this.nodes = new Map();
      this.edges = [];
      this.view = "execution";
      this.layout = "force";
      this.collapsed = new Set();
      this.dimmed = null;
      this.selected = null;
      this.transform = {x: 0, y: 0, k: 1};
      this.alpha = 1;
      this.follow = true;       // the camera frames the graph until the person moves it
      this.framed = false;      // false until the first frame, which snaps instead of gliding
      this.insets = {top: 0, right: 0, bottom: 0, left: 0};
      this.labelScale = 1;
      this.orbit = null;
      this._edgeSig = "";
      this._settle = 0;
      this.root = svg("svg", {role: "img", "aria-label": "Workforce graph"}, container);
      const defs = svg("defs", {}, this.root);
      const grad = (id, a, b) => {
        const g = svg("linearGradient", {id, x1: 0, y1: 0, x2: 1, y2: 1}, defs);
        svg("stop", {offset: 0, "stop-color": a}, g); svg("stop", {offset: 1, "stop-color": b}, g);
      };
      grad("agentGrad", "#3b6cf6", "#5572f7");
      grad("projGrad", "#5b71d6", "#5c78f6");
      const glass = svg("radialGradient", {id: "orbGlass", cx: .34, cy: .28, r: .8}, defs);   // the light on an orb
      svg("stop", {offset: 0, "stop-color": "#fff", "stop-opacity": .34}, glass); svg("stop", {offset: .45, "stop-color": "#fff", "stop-opacity": .05}, glass); svg("stop", {offset: 1, "stop-color": "#000", "stop-opacity": .28}, glass);
      const marker = svg("marker", {id: "arrow", viewBox: "0 0 10 10", refX: 22, refY: 5, markerWidth: 6, markerHeight: 6, orient: "auto-start-reverse"}, defs);
      svg("path", {d: "M0,0 L10,5 L0,10 z", fill: "rgba(213,138,18,.7)"}, marker);
      this.viewport = svg("g", {}, this.root);
      this.coreLayer = svg("g", {class: "orbit-core", "aria-hidden": "true"}, this.viewport);
      this.groupLayer = svg("g", {}, this.viewport);
      this.edgeLayer = svg("g", {}, this.viewport);
      this.nodeLayer = svg("g", {}, this.viewport);
      this.fxLayer = svg("g", {}, this.viewport);
      this._bind();
      this._loop = this._loop.bind(this);
      requestAnimationFrame(this._loop);
      // The panel changes size (window, full screen and back): frame the graph again.
      if (window.ResizeObserver) {
        let last = "";
        new ResizeObserver(() => {
          const {w, h} = this.size(), now = w + "x" + h;
          if (now === last) return;
          const first = !last; last = now;
          if (first) return;
          this.follow = true; this._dirty = true; this._settle = 0; this.reheat(.4);
        }).observe(container);
      }
      if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { for (const n of this.nodes.values()) if (n.el) this._placeLabel(n); this._dirty = true; this.reheat(.1); });
    }

    size() { return {w: this.container.clientWidth || 800, h: this.container.clientHeight || 500}; }

    // ---- data ------------------------------------------------------------
    setData(nodes, edges) {
      const seen = new Set();
      const {w, h} = this.size();
      let structural = false, changed = false;
      for (const n of nodes) {
        seen.add(n.id);
        let cur = this.nodes.get(n.id);
        if (!cur) {
          const anchor = edges.map((e) => e.source === n.id ? e.target : e.target === n.id ? e.source : null)
            .map((id) => this.nodes.get(id)).find(Boolean);
          const orbit = this.layout === "orbit";   // a newcomer to the orbit is born at the core
          cur = {x: orbit ? (Math.random() - .5) * 8 : anchor ? anchor.x + (Math.random() - .5) * 60 : w / 2 + (Math.random() - .5) * w * .5,
                 y: orbit ? (Math.random() - .5) * 8 : anchor ? anchor.y + (Math.random() - .5) * 60 : h / 2 + (Math.random() - .5) * h * .5,
                 vx: 0, vy: 0, fixed: false, entering: this.nodes.size > 0};
          this.nodes.set(n.id, cur);
          structural = true;
        }
        for (const k of OPTIONAL) if (!(k in n) && k in cur) { delete cur[k]; changed = true; }
        for (const k of Object.keys(n)) if (cur[k] !== n[k]) { cur[k] = n[k]; changed = true; }
      }
      for (const id of [...this.nodes.keys()]) if (!seen.has(id)) { const n = this.nodes.get(id); n.el && n.el.remove(); this.nodes.delete(id); structural = true; }
      const next = edges.filter((e) => this.nodes.has(e.source) && this.nodes.has(e.target));
      const sig = (list) => list.map((e) => `${e.source}>${e.target}:${e.kind}`).join("|");
      const state = (list) => list.map((e) => e.active ? 1 : 0).join("");
      if (sig(next) !== sig(this.edges)) structural = true;
      else if (state(next) !== state(this.edges)) changed = true;
      // The same graph again (the replay asks every frame; the live map every
      // refresh): nothing to redraw, and the layout is left to settle. The
      // edges already drawn are kept, so they go on following their nodes.
      if (!structural && !changed) return;
      this.edges = next;
      this._render();
      if (structural) { this._dirty = true; this._settle = 0; this.reheat(.6); }
      else this.reheat(.05);
    }

    setView(view) { this.view = view; this._render(true); this.reheat(1); }
    setLayout(layout) {
      if (layout === this.layout) return;
      this.layout = layout;
      this.container.classList.toggle("orbit", layout === "orbit");
      this.orbit = null; this.arc = null; this.coreLayer.replaceChildren();
      this.scale = 1;
      if (layout !== "orbit" && this.compact) { this.compact = false; this.container.classList.remove("compact"); }
      this.follow = true; this.framed = false; this._dirty = true;
      this._render(true); this.reheat(1);
    }
    // Room kept clear at the edges of the map for what is drawn over it (a clock, a legend).
    setInsets(insets) { Object.assign(this.insets, {top: 0, right: 0, bottom: 0, left: 0}, insets || {}); this.follow = true; }
    reheat(a) { this.alpha = Math.max(this.alpha, a); }

    visible(n) {
      if (n.hidden) return false;
      if (n.project && this.collapsed.has("project:" + n.project) && n.kind !== "project" && n.kind !== "agent") return false;
      return true;
    }

    // In the orbit the agents are the centrepiece: their orbs are sized with the rings.
    _radius(n) { return (this.layout === "orbit" && ORBIT[n.kind] && Math.round(ORBIT[n.kind] * (n.kind === "agent" ? (this.scale || 1) : 1))) || RADIUS[n.kind] || 10; }
    _classes(n) { return `node ${n.kind} ${n.classes || ""}${n.id === this.selected ? " selected" : ""}`; }

    _render(force) {
      this._edgeSig = "";
      this.edgeLayer.replaceChildren();
      for (const e of this.edges) {
        const a = this.nodes.get(e.source), b = this.nodes.get(e.target);
        if (!this.visible(a) || !this.visible(b)) { e.el = null; continue; }
        e.el = svg("path", {class: `edge ${e.kind}${e.active ? " active" : ""}`}, this.edgeLayer);
        if (e.kind === "depends") e.el.setAttribute("marker-end", "url(#arrow)");
        if (e.colour) e.el.style.setProperty("--vc", e.colour);   // a thread takes its agent's colour
      }
      for (const n of this.nodes.values()) {
        if (!this.visible(n)) { if (n.el) n.el.remove(); n.el = null; n.shape = null; continue; }
        const shape = this.layout + "\u0001" + this._radius(n) + "\u0001" + SHAPE.map((k) => n[k] == null ? "" : n[k]).join("\u0001");
        if (n.el && !force && n.shape === shape) {
          // Same node, new state: only its classes change, so its motion carries on.
          const keep = ["entering", "highlight", "dim"].filter((c) => n.el.classList.contains(c));
          n.el.setAttribute("class", this._classes(n) + (keep.length ? " " + keep.join(" ") : ""));
          continue;
        }
        if (n.el) n.el.remove();
        n.shape = shape;
        this._build(n);
      }
      this._applyDim();
      this._paint();
    }

    _build(n) {
      const g = svg("g", {class: this._classes(n) + (n.entering && !reduced() ? " entering" : ""),
                          tabindex: 0, role: "button", "aria-label": n.aria || n.label}, this.nodeLayer);
      n.entering = false;
      if (n.colour) g.style.setProperty("--vc", n.colour);
      const r = this._radius(n);
      if (n.kind === "agent") {
        const orbit = this.layout === "orbit";
        if (orbit) svg("circle", {class: "aura", r: r + 16}, g);
        svg("circle", {class: "halo", r: r + 6}, g);
        // Thin hoops round and through the orb, like a gyroscope: slow when the agent rests, fast while it works.
        const wires = svg("g", {class: "wires"}, g), reach = r + (orbit ? 8 : 5);
        for (const turn of [0, 60, 120]) svg("ellipse", {class: "wire", rx: reach, ry: reach * .36, transform: `rotate(${turn})`}, wires);
        svg("circle", {class: "body", r}, g);
        if (orbit) {
          const inner = svg("g", {class: "wires inner"}, g);
          for (const turn of [30, 90, 150]) svg("ellipse", {class: "wire", rx: r * .86, ry: r * .32, transform: `rotate(${turn})`}, inner);
          svg("circle", {class: "glass", r}, g);
        }
        const disc = orbit ? r * .46 : r - 2, mark = orbit ? r * .56 : r * 1.2;
        if (n.logo) {   // the company's own logo on a white disc
          svg("circle", {class: "logo-disc", r: disc, fill: "#FFFFFF"}, g);
          svg("image", {href: n.logo, x: -mark / 2, y: -mark / 2, width: mark, height: mark}, g);
        } else {
          const t = svg("text", {class: "initial", "text-anchor": "middle", dy: 4}, g); t.textContent = n.initial || "A";
        }
      } else if (n.kind === "pr") {
        svg("rect", {x: -r, y: -r, width: 2 * r, height: 2 * r, rx: 3}, g);
      } else {
        if (n.kind === "task") svg("circle", {class: "ring", r: r + 2}, g);
        svg("circle", {class: "body", r}, g);
        if (n.check) { const c = svg("text", {class: "check", "text-anchor": "middle", dy: 4}, g); c.textContent = "✓"; }
      }
      // The label is one group, so it can sit below, above or beside the node
      // and be kept clear of its neighbours as a single box.
      const lab = svg("g", {class: "lab"}, g);
      const chip = n.kind === "task" ? svg("rect", {class: "chip", rx: 2}, lab) : null;
      const name = svg("text", {class: "name"}, lab); name.textContent = n.label;
      let sub = null;
      if (n.sub) { sub = svg("text", {class: "sub"}, lab); sub.textContent = n.sub; }
      const title = svg("title", {}, g); title.textContent = n.title || n.label;
      g.addEventListener("click", (ev) => { ev.stopPropagation(); this.select(n.id); this.onSelect(n); });
      g.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); this.select(n.id); this.onSelect(n); } });
      g.addEventListener("dblclick", (ev) => {
        ev.stopPropagation();
        if (n.kind === "project") { this.collapsed.has(n.id) ? this.collapsed.delete(n.id) : this.collapsed.add(n.id); this._render(true); this._dirty = true; this.reheat(.8); }
        else { n.fixed = false; this.reheat(.3); }
      });
      g.addEventListener("pointerdown", (ev) => this._dragStart(ev, n));
      n.el = g; n.parts = {lab, chip, name, sub};
      if (this.layout !== "orbit") n.place = "below";
      this._placeLabel(n);
    }

    // Where a node's label sits (below by default; the orbit turns it outwards),
    // and the box the node and its label take up, used to keep neighbours apart.
    _placeLabel(n) {
      if (!n.el || !n.parts) return;
      const {lab, chip, name} = n.parts, r = this._radius(n), place = n.place || "below", s = this.labelScale;
      const sub = this.compact && n.kind === "task" ? null : n.parts.sub;   // a small panel shows task numbers only
      const width = (el, px) => {
        let wpx = 0;
        try { wpx = el.getComputedTextLength ? el.getComputedTextLength() : 0; } catch (_) { wpx = 0; }
        return wpx || (el.textContent || "").length * px * .6;
      };
      const pad = chip ? 6 : 0;
      const wide = Math.max(width(name, 11), sub ? width(sub, 9) : 0), tall = sub ? 24 : 12;
      const gap = (chip ? 9 : 3) / s;   // from the node's edge to the label, in the label's own scale
      let anchor = "middle", x = 0, top = r / s + gap;
      if (place === "right") { anchor = "start"; x = r / s + gap + pad; top = -tall / 2; }
      else if (place === "left") { anchor = "end"; x = -(r / s + gap + pad); top = -tall / 2; }
      else if (place === "above") top = -(r / s + gap) - tall - (chip ? 2 : 0);
      name.setAttribute("text-anchor", anchor); name.setAttribute("x", x); name.setAttribute("y", top + 10);
      if (sub) { sub.setAttribute("text-anchor", anchor); sub.setAttribute("x", x); sub.setAttribute("y", top + 21); }
      const x0 = anchor === "start" ? x : anchor === "end" ? x - wide : -wide / 2;
      if (chip) { chip.setAttribute("x", x0 - pad); chip.setAttribute("y", top - 2); chip.setAttribute("width", wide + 2 * pad); chip.setAttribute("height", tall + 5); }
      lab.setAttribute("transform", s === 1 ? "" : `scale(${s})`);
      const body = r + (n.kind === "agent" && this.layout === "orbit" ? 12 : 4);
      n.box = {x0: Math.min(-body, (x0 - pad) * s), x1: Math.max(body, (x0 + wide + pad) * s),
               y0: Math.min(-body, (top - 2) * s), y1: Math.max(body, (top + tall + 3) * s)};
      n.bare = {x0: -body, x1: body, y0: -body, y1: body};
    }

    select(id) {
      this.selected = id;
      for (const n of this.nodes.values()) if (n.el) n.el.classList.toggle("selected", n.id === id);
    }

    highlight(id, {centre = true} = {}) {
      const n = this.nodes.get(id);
      if (!n || !n.el) return;
      n.el.classList.add("highlight");
      setTimeout(() => n.el && n.el.classList.remove("highlight"), 2400);
      if (centre) this.centreOn(n);
    }

    centreOn(n) {
      const {w, h} = this.size();
      this.follow = false;
      this.transform.x = w / 2 - n.x * this.transform.k;
      this.transform.y = h / 2 - n.y * this.transform.k;
      this._applyTransform();
    }

    dim(predicate) { this.dimmed = predicate; this._applyDim(); }
    _applyDim() {
      const p = this.dimmed;
      for (const n of this.nodes.values()) if (n.el) n.el.classList.toggle("dim", !!p && !p(n));
      for (const e of this.edges) if (e.el) {
        const a = this.nodes.get(e.source), b = this.nodes.get(e.target);
        e.el.classList.toggle("dim", !!p && !(p(a) && p(b)));
      }
    }

    // ---- camera -------------------------------------------------------------
    // The frame that shows the whole graph, labels included, inside the insets.
    _frame() {
      const vis = [...this.nodes.values()].filter((n) => n.el);
      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
      for (const n of vis) {
        const b = this._box(n);
        minX = Math.min(minX, n.x + b.x0); maxX = Math.max(maxX, n.x + b.x1);
        minY = Math.min(minY, n.y + b.y0); maxY = Math.max(maxY, n.y + b.y1);
      }
      if (this.layout === "orbit" && this.orbit) {   // the rings are always in the frame, so it holds still as work arrives
        const {rx, ry} = this.orbit, side = (this.compact ? 34 : 70) * this.labelScale;
        minX = Math.min(minX, -rx - side); maxX = Math.max(maxX, rx + side);
        minY = Math.min(minY, -ry - 44); maxY = Math.max(maxY, ry + 44);
      } else if (!vis.length) return null;
      const m = this.layout === "orbit" ? 14 : 30;
      minX -= m; maxX += m; minY -= m; maxY += m;
      const {w, h} = this.size(), i = this.insets;
      const iw = Math.max(60, w - i.left - i.right), ih = Math.max(60, h - i.top - i.bottom);
      const k = clamp(Math.min(iw / (maxX - minX), ih / (maxY - minY)), .25, this.layout === "orbit" ? 1.7 : 1.35);
      return {k, x: i.left + (iw - (minX + maxX) * k) / 2, y: i.top + (ih - (minY + maxY) * k) / 2};
    }

    // Frame the graph now, and keep it framed from here on.
    fit() {
      this.follow = true;
      const f = this._frame();
      if (!f) return;
      this.transform = f; this.framed = true;
      this._applyTransform();
    }

    _camera() {
      if (!this.follow) return;
      const f = this._frame();
      if (!f) return;
      const t = this.transform;
      if (!this.framed || reduced()) { this.transform = f; this.framed = true; this._applyTransform(); return; }
      const dx = f.x - t.x, dy = f.y - t.y, dk = f.k - t.k;
      if (Math.abs(dx) < .3 && Math.abs(dy) < .3 && Math.abs(dk) < .0015) return;
      t.x += dx * .16; t.y += dy * .16; t.k += dk * .16;
      this._applyTransform();
    }

    // ---- layout: the live map ------------------------------------------------
    _targetX(n) {
      const {w} = this.size();
      if (this.view === "dependencies") {
        if (n.kind === "task") return 120 + (n.depth || 0) * 190;
        return null;
      }
      if (this.view === "collaboration") {
        if (n.kind === "agent") return w / 2;
        return null;
      }
      if (n.kind === "agent") return w * .18;
      if (n.kind === "project") return w * .5;
      if (n.kind === "pr") return w * .82;
      return null;
    }

    _box(n) {
      const hidden = n.kind !== "agent" && n.kind !== "project" && this.container.classList.contains("far");
      return (hidden ? n.bare : n.box) || {x0: -16, x1: 16, y0: -16, y1: 16};
    }

    // Push apart any two nodes whose boxes (node plus label) come within the
    // clear space of each other, along the shorter way out. Returns true
    // while two boxes still overlap.
    _separate(nodes, strength) {
      let any = false;
      for (let i = 0; i < nodes.length; i++) {
        const p = nodes[i], a = this._box(p);
        for (let j = i + 1; j < nodes.length; j++) {
          const q = nodes[j], b = this._box(q);
          const ox = Math.min(p.x + a.x1, q.x + b.x1) - Math.max(p.x + a.x0, q.x + b.x0) + GAP;
          if (ox <= 0) continue;
          const oy = Math.min(p.y + a.y1, q.y + b.y1) - Math.max(p.y + a.y0, q.y + b.y0) + GAP;
          if (oy <= 0) continue;
          if (Math.min(ox, oy) > GAP) any = true;   // really touching, not just inside the clear space
          const pf = p.fixed || p.dragging, qf = q.fixed || q.dragging;
          if (pf && qf) continue;
          const share = pf || qf ? 1 : .5;
          if (ox < oy) {
            const dir = (p.x + (a.x0 + a.x1) / 2) <= (q.x + (b.x0 + b.x1) / 2) ? -1 : 1, d = (ox + 1) * strength;
            if (!pf) p.x += dir * d * share; if (!qf) q.x -= dir * d * share;
          } else {
            const dir = (p.y + (a.y0 + a.y1) / 2) <= (q.y + (b.y0 + b.y1) / 2) ? -1 : 1, d = (oy + 1) * strength;
            if (!pf) p.y += dir * d * share; if (!qf) q.y -= dir * d * share;
          }
        }
      }
      return any;
    }

    _stepForce(nodes) {
      const {w, h} = this.size();
      const a = this.alpha;
      for (let i = 0; i < nodes.length; i++) {
        const p = nodes[i];
        for (let j = i + 1; j < nodes.length; j++) {
          const q = nodes[j];
          let dx = q.x - p.x, dy = q.y - p.y; let d2 = dx * dx + dy * dy;
          if (d2 < 1) { dx = Math.random() - .5; dy = Math.random() - .5; d2 = 1; }
          if (d2 > 160000) continue;
          const both = p.kind === "agent" && q.kind === "agent";
          const force = (this.view === "collaboration" ? 2200 : 1700) * (both ? 4 : 1) * a / d2;
          const d = Math.sqrt(d2);
          const fx = dx / d * force, fy = dy / d * force;
          p.vx -= fx; p.vy -= fy; q.vx += fx; q.vy += fy;
        }
      }
      for (const e of this.edges) {
        if (!e.el) continue;
        const s = this.nodes.get(e.source), t = this.nodes.get(e.target);
        const rest = {contains: 150, depends: 140, delivers: 60, works: 130, handoff: 170}[e.kind] || 100;
        const strength = {contains: .02, depends: .05, delivers: .08, works: .03, handoff: .02}[e.kind] || .03;
        const dx = t.x - s.x, dy = t.y - s.y; const d = Math.sqrt(dx * dx + dy * dy) || 1;
        const f = (d - rest) * strength * a;
        s.vx += dx / d * f; s.vy += dy / d * f; t.vx -= dx / d * f; t.vy -= dy / d * f;
      }
      const agents = nodes.filter((n) => n.kind === "agent");
      agents.forEach((n, i) => { if (this.view !== "collaboration") n.vy += ((h * (i + 1)) / (agents.length + 1) - n.y) * .05 * a; });
      for (const n of nodes) {
        const tx = this._targetX(n);
        if (tx !== null) n.vx += (tx - n.x) * .02 * a;
        n.vx += (w / 2 - n.x) * .0015 * a; n.vy += (h / 2 - n.y) * .003 * a;
        if (n.fixed || n.dragging) { n.vx = n.vy = 0; continue; }
        n.vx *= .6; n.vy *= .6;
        n.x += n.vx; n.y += n.vy;
      }
      // On a map small enough to show every label, labels never sit on top of
      // each other. (A dense map thins its labels by zoom instead.)
      if (nodes.length <= DENSE && this._settle < 900) {
        this._settle++;
        // Applied in full after the pulls and pushes above, so a strongly linked
        // graph cannot draw two labels back over each other.
        this._separate(nodes, 1);
        if (this._separate(nodes, 1)) this.alpha = Math.max(this.alpha, .03);
      }
    }

    // ---- layout: the orbit ------------------------------------------------------
    // Agents take even places on the inner ring. Each task sits on the outer
    // ring on the side of the agents that worked on it, then tasks are eased
    // round the ring until no two labels touch. The ring grows if it is full.
    _layoutOrbit(nodes) {
      const {w, h} = this.size(), s = this.labelScale, i = this.insets;
      const iw = Math.max(60, w - i.left - i.right), ih = Math.max(60, h - i.top - i.bottom);
      const stretch = clamp((iw / ih) * .82, 1, 1.55);
      // The rings are sized to the panel, so a small panel gets a small orbit
      // at full size (numbers only) instead of a large one zoomed out.
      const g = Math.round(clamp(Math.min(iw / 1150, ih / 760), .4, 1) * 20) / 20, compact = g < .62;
      if (compact !== !!this.compact || g !== this.scale) {
        this.compact = compact; this.scale = g; this.container.classList.toggle("compact", compact);
        this._render(true);
        nodes = [...this.nodes.values()].filter((n) => n.el);
      }
      const inner = ORBIT.inner * g, outer = ORBIT.outer * g;
      const agents = nodes.filter((n) => n.kind === "agent"), rest = nodes.filter((n) => n.kind !== "agent");
      const angle = new Map();
      agents.forEach((a, i) => {
        const th = -Math.PI / 2 + i * TAU / Math.max(1, agents.length);
        angle.set(a.id, th);
        if (a.place !== "below") { a.place = "below"; this._placeLabel(a); }
      });
      const hash = (id) => { let x = 0; for (const c of String(id)) x = (x * 31 + c.charCodeAt(0)) % 3600; return x / 3600 * TAU; };
      const want = rest.map((n) => {
        let vx = 0, vy = 0, lead = null, first = null;
        for (const e of this.edges) {
          const other = e.target === n.id ? e.source : e.source === n.id ? e.target : null;
          if (other === null || !angle.has(other)) continue;
          const th = angle.get(other), wgt = e.active ? 2 : 1;
          vx += Math.cos(th) * wgt; vy += Math.sin(th) * wgt;
          if (first === null) first = th;
          if (e.active) lead = th;
        }
        // Pulled evenly from every side (or by no one): stand with the agent on it now, else its first.
        const th = Math.hypot(vx, vy) > .3 ? Math.atan2(vy, vx) : lead !== null ? lead : first !== null ? first : hash(n.id);
        return {n, th: (th + TAU) % TAU};
      }).sort((p, q) => p.th - q.th || (String(p.n.id) < String(q.n.id) ? -1 : 1));
      // The room a label needs along the ring: stacked labels at the sides, side by side at top and bottom.
      const wideOf = (n) => (n.box ? n.box.x1 - n.box.x0 : 120) + 14, tallOf = (n) => (n.box ? n.box.y1 - n.box.y0 : 30) + 8;
      const home = want.map((p) => p.th);
      let rx = 0, ry = 0, extra = 1;
      // Lay the ring out, then check every pair where it will come to rest; if
      // two boxes would still touch (a label that changed side, an agent's
      // name under its orb), widen both rings a little and lay them out again.
      for (let attempt = 0; attempt < 12; attempt++) {
        want.forEach((p, k) => { p.th = home[k]; });
        for (const a of agents) { const th = angle.get(a.id); a.tx = inner * extra * stretch * Math.cos(th); a.ty = inner * extra * Math.sin(th); }
        let grow = extra, need = () => 0;
        for (let pass = 0; pass < 3; pass++) {
          const x = outer * stretch * grow, y = outer * grow;
          const tight = (p) => Math.min(1.5, tallOf(p.n) / Math.max(1, y * Math.abs(Math.cos(p.th))), wideOf(p.n) / Math.max(1, x * Math.abs(Math.sin(p.th))));
          const total = want.reduce((sum, p) => sum + tight(p), 0);
          const air = clamp(TAU * .7 / Math.max(.01, total), 1, 1.6);   // with room to spare, labels get more air
          need = (p) => tight(p) * air;
          if (total <= TAU * .92) break;
          grow *= total / (TAU * .92);
        }
        rx = outer * stretch * grow; ry = outer * grow;
        if (want.length > 1) {
          for (let it = 0; it < 60; it++) {
            let moved = false;
            for (let k = 0; k < want.length; k++) {
              const p = want[k], q = want[(k + 1) % want.length];
              const gap = (q.th - p.th + (k + 1 === want.length ? TAU : 0)), room = (need(p) + need(q)) / 2;
              if (gap < room) { const d = (room - gap) / 2; p.th -= d; q.th += d; moved = true; }
            }
            if (!moved) break;
          }
        }
        for (const {n, th} of want) {
          const c = Math.cos(th), sn = Math.sin(th);
          n.tx = rx * c; n.ty = ry * sn;
          const place = c > .34 ? "right" : c < -.34 ? "left" : sn < 0 ? "above" : "below";
          if (n.place !== place) { n.place = place; this._placeLabel(n); }
        }
        let clash = false;
        for (let a = 0; a < nodes.length && !clash; a++) for (let b = a + 1; b < nodes.length; b++) {
          const p = nodes[a], q = nodes[b];
          if (p.tx == null || q.tx == null || !p.box || !q.box) continue;
          if (Math.min(p.tx + p.box.x1, q.tx + q.box.x1) - Math.max(p.tx + p.box.x0, q.tx + q.box.x0) > -2 &&
              Math.min(p.ty + p.box.y1, q.ty + q.box.y1) - Math.max(p.ty + p.box.y0, q.ty + q.box.y0) > -2) { clash = true; break; }
        }
        if (!clash) break;
        extra *= 1.07;
      }
      const o = {rx, ry, irx: inner * extra * stretch, iry: inner * extra, s};
      if (!this.orbit || ["rx", "ry", "irx", "iry"].some((k) => Math.abs(this.orbit[k] - o[k]) > .5)) { this.orbit = o; this._drawCore(); }
    }

    // The core the workforce turns round: Quadrahelm's square core in two turning frames, two rings,
    // rings of light going out from the core, and an arc for how far the replay has run.
    _drawCore() {
      const o = this.orbit;
      this.coreLayer.replaceChildren();
      if (this.layout !== "orbit" || !o) return;
      svg("ellipse", {class: "ring outer", rx: o.rx, ry: o.ry}, this.coreLayer);
      // How far the replay has run, as an arc from the top of the outer ring.
      this.arc = svg("ellipse", {class: "ring progress", rx: o.rx + 13, ry: o.ry + 13, pathLength: 1000, transform: "rotate(-90)"}, this.coreLayer);
      this.arc.setAttribute("rx", o.ry + 13); this.arc.setAttribute("ry", o.rx + 13);   // turned a quarter, so its axes swap
      this._drawProgress();
      svg("ellipse", {class: "ring inner", rx: o.irx, ry: o.iry}, this.coreLayer);
      for (const delay of ["a", "b"]) svg("ellipse", {class: "ping " + delay, rx: o.irx, ry: o.iry}, this.coreLayer);
      svg("rect", {class: "core-frame a", x: -17, y: -17, width: 34, height: 34}, this.coreLayer);
      svg("rect", {class: "core-frame b", x: -25, y: -25, width: 50, height: 50}, this.coreLayer);
      svg("rect", {class: "core-glow", x: -9, y: -9, width: 18, height: 18}, this.coreLayer);
      svg("rect", {class: "core", x: -7, y: -7, width: 14, height: 14}, this.coreLayer);
    }

    // The share of the replay that has played (0 to 1), or null for none: drawn as the arc on the outer ring.
    setProgress(share) {
      const next = share == null ? null : Math.round(clamp(share, 0, 1) * 1000);
      if (next === this.progress) return;
      this.progress = next; this._drawProgress();
    }
    _drawProgress() {
      if (!this.arc) return;
      this.arc.setAttribute("stroke-dasharray", `${this.progress || 0} 1000`);
      this.arc.setAttribute("visibility", this.progress == null ? "hidden" : "visible");
    }

    _stepOrbit(nodes) {
      if (this._dirty || !this.orbit) { this._dirty = false; this._layoutOrbit(nodes); }
      const ease = reduced() ? 1 : .13;
      for (const n of nodes) {
        if (n.fixed || n.dragging || n.tx == null) continue;
        n.x += (n.tx - n.x) * ease; n.y += (n.ty - n.y) * ease;
      }
    }

    _step() {
      const nodes = [...this.nodes.values()].filter((n) => n.el);
      if (this.layout === "orbit") this._stepOrbit(nodes); else this._stepForce(nodes);
      this.alpha *= .985;
    }

    // The line between two nodes: straight on the live map; in the orbit it
    // bends towards the core, like a thread drawn through the middle.
    _bend(a, b, kind) {
      const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
      if (this.layout !== "orbit") return {x: mx, y: my};
      const pull = kind === "handoff" ? .35 : .72;
      return {x: mx * pull, y: my * pull};
    }

    _paint() {
      for (const e of this.edges) {
        if (!e.el) continue;
        const s = this.nodes.get(e.source), t = this.nodes.get(e.target), c = this._bend(s, t, e.kind);
        e.el.setAttribute("d", this.layout === "orbit"
          ? `M${s.x.toFixed(1)},${s.y.toFixed(1)} Q${c.x.toFixed(1)},${c.y.toFixed(1)} ${t.x.toFixed(1)},${t.y.toFixed(1)}`
          : `M${s.x.toFixed(1)},${s.y.toFixed(1)} L${t.x.toFixed(1)},${t.y.toFixed(1)}`);
      }
      for (const n of this.nodes.values()) if (n.el) n.el.setAttribute("transform", `translate(${n.x.toFixed(1)},${n.y.toFixed(1)})`);
    }

    _loop() {
      if (this.alpha > .01) { this._step(); this._paint(); }
      this._camera();
      requestAnimationFrame(this._loop);
    }

    // ---- interaction ---------------------------------------------------------
    _applyTransform() {
      const {x, y, k} = this.transform;
      this.viewport.setAttribute("transform", `translate(${x},${y}) scale(${k})`);
      // Labels thin out as the map zooms out, so they never pile on top of
      // each other; hovering or selecting a node always shows its label.
      const dense = this.nodes.size > DENSE;
      this.container.classList.toggle("far", dense && k < .8);
      this.container.classList.toggle("mid", dense && k < 1.15);
      // On a map shown small, labels are drawn larger so they stay readable.
      // The scale moves in steps, and only on a clear change, so it cannot flutter.
      const want = dense ? 1 : clamp(1 / k, 1, 1.7);
      if (Math.abs(want - this.labelScale) >= .12 || (want === 1 && this.labelScale !== 1)) {
        this.labelScale = Math.round(want * 10) / 10;
        for (const n of this.nodes.values()) if (n.el) this._placeLabel(n);
        this._dirty = true; this._settle = 0; this.reheat(.15);   // the labels changed size: space them again
      }
    }

    _toGraph(ev) {
      const r = this.root.getBoundingClientRect();
      const z = parseFloat(document.documentElement.style.zoom) || 1;   // page scaled to fit (fitZoom)
      return {x: ((ev.clientX - r.left) / z - this.transform.x) / this.transform.k, y: ((ev.clientY - r.top) / z - this.transform.y) / this.transform.k};
    }

    _dragStart(ev, n) {
      ev.stopPropagation();
      const el = n.el;
      el.setPointerCapture && el.setPointerCapture(ev.pointerId);
      n.dragging = true;
      let moved = false;
      const move = (e) => {
        const p = this._toGraph(e); n.x = p.x; n.y = p.y; moved = true; this.reheat(.25); this._paint();
        if (n.kind === "task") this._dropTarget = [...this.nodes.values()].find((m) => m.kind === "agent" && m.el && Math.hypot(m.x - p.x, m.y - p.y) < 28);
      };
      const up = () => {
        n.dragging = false; if (moved) n.fixed = true;
        el.removeEventListener("pointermove", move); el.removeEventListener("pointerup", up);
        if (moved && n.kind === "task" && this._dropTarget) this.onDropTask(n, this._dropTarget);
        this._dropTarget = null;
      };
      el.addEventListener("pointermove", move); el.addEventListener("pointerup", up);
    }

    _bind() {
      let pan = null;
      this.root.addEventListener("pointerdown", (ev) => {
        pan = {x: ev.clientX, y: ev.clientY, ox: this.transform.x, oy: this.transform.y};
        this.root.setPointerCapture(ev.pointerId);
      });
      this.root.addEventListener("pointermove", (ev) => {
        if (!pan) return;
        if (Math.abs(ev.clientX - pan.x) + Math.abs(ev.clientY - pan.y) > 2) this.follow = false;   // the person has taken the camera
        const z = parseFloat(document.documentElement.style.zoom) || 1; this.transform.x = pan.ox + (ev.clientX - pan.x) / z; this.transform.y = pan.oy + (ev.clientY - pan.y) / z; this._applyTransform();
      });
      this.root.addEventListener("pointerup", () => { pan = null; });
      this.root.addEventListener("wheel", (ev) => {
        ev.preventDefault();
        this.follow = false;
        const r = this.root.getBoundingClientRect();
        const z = parseFloat(document.documentElement.style.zoom) || 1, mx = (ev.clientX - r.left) / z, my = (ev.clientY - r.top) / z;
        const k = Math.max(.2, Math.min(3, this.transform.k * Math.exp(-ev.deltaY * .0015)));
        this.transform.x = mx - (mx - this.transform.x) * k / this.transform.k;
        this.transform.y = my - (my - this.transform.y) * k / this.transform.k;
        this.transform.k = k; this._applyTransform();
      }, {passive: false});
      this.container.addEventListener("keydown", (ev) => {
        const step = 40;
        if (ev.key === "+" || ev.key === "=") this.transform.k = Math.min(3, this.transform.k * 1.15);
        else if (ev.key === "-") this.transform.k = Math.max(.2, this.transform.k / 1.15);
        else if (ev.key === "ArrowLeft") this.transform.x += step;
        else if (ev.key === "ArrowRight") this.transform.x -= step;
        else if (ev.key === "ArrowUp") this.transform.y += step;
        else if (ev.key === "ArrowDown") this.transform.y -= step;
        else return;
        this.follow = false;
        this._applyTransform();
      });
    }

    // ---- event animations ------------------------------------------------------
    flow(fromId, toId, kind = "flow") {
      const a = this.nodes.get(fromId), b = this.nodes.get(toId);
      if (!a || !b || !a.el || !b.el) return;
      if (reduced()) { this.highlight(toId, {centre: false}); return; }
      for (let i = 0; i < 3; i++) {
        const dot = svg("circle", {class: `particle ${kind}`, r: 4}, this.fxLayer);
        const start = performance.now() + i * 160, dur = 1100;
        const tick = (now) => {
          const t = Math.min(1, Math.max(0, (now - start) / dur));
          const e = t < .5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
          // Along the same line the edge is drawn on, bend included.
          const c = this._bend(a, b, "works"), u = 1 - e;
          dot.setAttribute("cx", u * u * a.x + 2 * u * e * c.x + e * e * b.x); dot.setAttribute("cy", u * u * a.y + 2 * u * e * c.y + e * e * b.y);
          if (t < 1) requestAnimationFrame(tick); else dot.remove();
        };
        requestAnimationFrame(tick);
      }
    }

    shock(id, kind = "") {
      const n = this.nodes.get(id);
      if (!n || !n.el || reduced()) { if (n) this.highlight(id, {centre: false}); return; }
      const ring = svg("circle", {class: `shock ${kind}`, cx: n.x, cy: n.y, r: 14}, this.fxLayer);
      const start = performance.now();
      const tick = (now) => {
        const t = Math.min(1, (now - start) / 900);
        ring.setAttribute("r", 14 + t * 34); ring.setAttribute("opacity", 1 - t);
        if (t < 1) requestAnimationFrame(tick); else ring.remove();
      };
      requestAnimationFrame(tick);
    }
  }
  window.JarvisMap = JarvisMap;
})();
