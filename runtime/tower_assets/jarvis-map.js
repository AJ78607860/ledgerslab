"use strict";
// Quadrahelm live intelligence map: a small force-directed graph in SVG with
// zoom, pan, draggable nodes, collapsible project groups and event-driven
// animations. It draws only what it is given; it never invents activity.
(() => {
  const NS = "http://www.w3.org/2000/svg";
  const reduced = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  function svg(tag, attrs, parent) {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
    if (parent) parent.append(el);
    return el;
  }
  const RADIUS = {project: 26, agent: 20, task: 13, pr: 8};

  class JarvisMap {
    constructor(container, {onSelect, onDropTask} = {}) {
      this.container = container;
      this.onSelect = onSelect || (() => {});
      this.onDropTask = onDropTask || (() => {});
      this.nodes = new Map();
      this.edges = [];
      this.view = "execution";
      this.collapsed = new Set();
      this.dimmed = null;
      this.selected = null;
      this.transform = {x: 0, y: 0, k: 1};
      this.alpha = 1;
      this.root = svg("svg", {role: "img", "aria-label": "Workforce graph"}, container);
      const defs = svg("defs", {}, this.root);
      const grad = (id, a, b) => {
        const g = svg("linearGradient", {id, x1: 0, y1: 0, x2: 1, y2: 1}, defs);
        svg("stop", {offset: 0, "stop-color": a}, g); svg("stop", {offset: 1, "stop-color": b}, g);
      };
      grad("agentGrad", "#3b6cf6", "#5572f7");
      grad("projGrad", "#5b71d6", "#5c78f6");
      const marker = svg("marker", {id: "arrow", viewBox: "0 0 10 10", refX: 22, refY: 5, markerWidth: 6, markerHeight: 6, orient: "auto-start-reverse"}, defs);
      svg("path", {d: "M0,0 L10,5 L0,10 z", fill: "rgba(213,138,18,.7)"}, marker);
      this.viewport = svg("g", {}, this.root);
      this.groupLayer = svg("g", {}, this.viewport);
      this.edgeLayer = svg("g", {}, this.viewport);
      this.nodeLayer = svg("g", {}, this.viewport);
      this.fxLayer = svg("g", {}, this.viewport);
      this._bind();
      this._loop = this._loop.bind(this);
      requestAnimationFrame(this._loop);
    }

    size() { return {w: this.container.clientWidth || 800, h: this.container.clientHeight || 500}; }

    // ---- data ------------------------------------------------------------
    setData(nodes, edges) {
      const seen = new Set();
      const {w, h} = this.size();
      for (const n of nodes) {
        seen.add(n.id);
        let cur = this.nodes.get(n.id);
        if (!cur) {
          const anchor = edges.map((e) => e.source === n.id ? e.target : e.target === n.id ? e.source : null)
            .map((id) => this.nodes.get(id)).find(Boolean);
          cur = {x: anchor ? anchor.x + (Math.random() - .5) * 60 : w / 2 + (Math.random() - .5) * w * .5,
                 y: anchor ? anchor.y + (Math.random() - .5) * 60 : h / 2 + (Math.random() - .5) * h * .5,
                 vx: 0, vy: 0, fixed: false, entering: this.nodes.size > 0};
          this.nodes.set(n.id, cur);
        }
        Object.assign(cur, n, {x: cur.x, y: cur.y, vx: cur.vx, vy: cur.vy, fixed: cur.fixed});
      }
      for (const id of [...this.nodes.keys()]) if (!seen.has(id)) { const n = this.nodes.get(id); n.el && n.el.remove(); this.nodes.delete(id); }
      this.edges = edges.filter((e) => this.nodes.has(e.source) && this.nodes.has(e.target));
      this._render();
      this.reheat(.6);
    }

    setView(view) { this.view = view; this._render(); this.reheat(1); }
    reheat(a) { this.alpha = Math.max(this.alpha, a); }

    visible(n) {
      if (n.hidden) return false;
      if (n.project && this.collapsed.has("project:" + n.project) && n.kind !== "project" && n.kind !== "agent") return false;
      return true;
    }

    _render() {
      this.nodeLayer.replaceChildren();
      this.edgeLayer.replaceChildren();
      for (const e of this.edges) {
        const a = this.nodes.get(e.source), b = this.nodes.get(e.target);
        if (!this.visible(a) || !this.visible(b)) { e.el = null; continue; }
        e.el = svg("line", {class: `edge ${e.kind}${e.active ? " active" : ""}`}, this.edgeLayer);
        if (e.kind === "depends") e.el.setAttribute("marker-end", "url(#arrow)");
      }
      for (const n of this.nodes.values()) {
        if (!this.visible(n)) { n.el = null; continue; }
        const g = svg("g", {class: `node ${n.kind} ${n.classes || ""}${n.id === this.selected ? " selected" : ""}${n.entering && !reduced() ? " entering" : ""}`,
                            tabindex: 0, role: "button", "aria-label": n.aria || n.label}, this.nodeLayer);
        n.entering = false;
        const r = RADIUS[n.kind] || 10;
        if (n.kind === "agent") {
          svg("circle", {class: "halo", r: r + 6}, g);
          svg("circle", {class: "body", r}, g);
          if (n.logo) {   // the company's own logo on a white disc
            svg("circle", {class: "logo-disc", r: r - 2, fill: "#FFFFFF"}, g);
            svg("image", {href: n.logo, x: -(r * .6), y: -(r * .6), width: r * 1.2, height: r * 1.2}, g);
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
        const label = svg("text", {"text-anchor": "middle", dy: r + 13}, g);
        label.textContent = n.label;
        if (n.sub) { const s = svg("text", {class: "sub", "text-anchor": "middle", dy: r + 24}, g); s.textContent = n.sub; }
        const title = svg("title", {}, g); title.textContent = n.title || n.label;
        g.addEventListener("click", (ev) => { ev.stopPropagation(); this.select(n.id); this.onSelect(n); });
        g.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); this.select(n.id); this.onSelect(n); } });
        g.addEventListener("dblclick", (ev) => {
          ev.stopPropagation();
          if (n.kind === "project") { this.collapsed.has(n.id) ? this.collapsed.delete(n.id) : this.collapsed.add(n.id); this._render(); this.reheat(.8); }
          else { n.fixed = false; this.reheat(.3); }
        });
        g.addEventListener("pointerdown", (ev) => this._dragStart(ev, n));
        n.el = g;
      }
      this._applyDim();
      this._paint();
    }

    select(id) {
      this.selected = id;
      for (const n of this.nodes.values()) if (n.el) n.el.classList.toggle("selected", n.id === id);
    }

    highlight(id) {
      const n = this.nodes.get(id);
      if (!n || !n.el) return;
      n.el.classList.add("highlight");
      setTimeout(() => n.el && n.el.classList.remove("highlight"), 2400);
      this.centreOn(n);
    }

    centreOn(n) {
      const {w, h} = this.size();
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

    fit() {
      const vis = [...this.nodes.values()].filter((n) => n.el);
      if (!vis.length) return;
      const {w, h} = this.size();
      const xs = vis.map((n) => n.x), ys = vis.map((n) => n.y);
      const minX = Math.min(...xs) - 60, maxX = Math.max(...xs) + 60, minY = Math.min(...ys) - 60, maxY = Math.max(...ys) + 70;
      const k = Math.max(.25, Math.min(1.35, Math.min(w / (maxX - minX), h / (maxY - minY))));
      this.transform = {k, x: (w - (minX + maxX) * k) / 2, y: (h - (minY + maxY) * k) / 2};
      this._applyTransform();
    }

    // ---- physics -----------------------------------------------------------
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

    _step() {
      const nodes = [...this.nodes.values()].filter((n) => n.el);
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
      this.alpha *= .985;
    }

    _paint() {
      for (const e of this.edges) {
        if (!e.el) continue;
        const s = this.nodes.get(e.source), t = this.nodes.get(e.target);
        e.el.setAttribute("x1", s.x.toFixed(1)); e.el.setAttribute("y1", s.y.toFixed(1));
        e.el.setAttribute("x2", t.x.toFixed(1)); e.el.setAttribute("y2", t.y.toFixed(1));
      }
      for (const n of this.nodes.values()) if (n.el) n.el.setAttribute("transform", `translate(${n.x.toFixed(1)},${n.y.toFixed(1)})`);
    }

    _loop() {
      if (this.alpha > .01) {
        this._step(); this._paint();
        // Resizing changes the force targets. Follow the settling layout until
        // it cools, unless the viewer has taken control of the camera.
        if (this.followFit) {
          this.fit();
          if (this.alpha <= .01) this.followFit = false;
        }
      }
      requestAnimationFrame(this._loop);
    }

    // ---- interaction ---------------------------------------------------------
    _applyTransform() {
      const {x, y, k} = this.transform;
      this.viewport.setAttribute("transform", `translate(${x},${y}) scale(${k})`);
      // Labels thin out as the map zooms out, so they never pile on top of
      // each other; hovering or selecting a node always shows its label.
      const dense = this.nodes.size > 24;
      this.container.classList.toggle("far", dense && k < .8);
      this.container.classList.toggle("mid", dense && k < 1.15);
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
        const z = parseFloat(document.documentElement.style.zoom) || 1; this.transform.x = pan.ox + (ev.clientX - pan.x) / z; this.transform.y = pan.oy + (ev.clientY - pan.y) / z; this._applyTransform();
      });
      this.root.addEventListener("pointerup", () => { pan = null; });
      this.root.addEventListener("wheel", (ev) => {
        ev.preventDefault();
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
        this._applyTransform();
      });
    }

    // ---- event animations ------------------------------------------------------
    flow(fromId, toId, kind = "flow") {
      const a = this.nodes.get(fromId), b = this.nodes.get(toId);
      if (!a || !b || !a.el || !b.el) return;
      if (reduced()) { this.highlight(toId); return; }
      for (let i = 0; i < 3; i++) {
        const dot = svg("circle", {class: `particle ${kind}`, r: 4}, this.fxLayer);
        const start = performance.now() + i * 160, dur = 1100;
        const tick = (now) => {
          const t = Math.min(1, Math.max(0, (now - start) / dur));
          const e = t < .5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
          dot.setAttribute("cx", a.x + (b.x - a.x) * e); dot.setAttribute("cy", a.y + (b.y - a.y) * e);
          if (t < 1) requestAnimationFrame(tick); else dot.remove();
        };
        requestAnimationFrame(tick);
      }
    }

    shock(id, kind = "") {
      const n = this.nodes.get(id);
      if (!n || !n.el || reduced()) { if (n) this.highlight(id); return; }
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
