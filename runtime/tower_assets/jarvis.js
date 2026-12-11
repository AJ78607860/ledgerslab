"use strict";
// JARVIS command centre. Everything shown comes from /api/jarvis/*; every
// animation is triggered by a recorded runtime event; every action goes
// through the server, which asks for confirmation and verifies the result.
(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, text, cls) => { const e = document.createElement(tag); if (text != null) e.textContent = text; if (cls) e.className = cls; return e; };
  const reduced = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const FN = {build: "Building", challenge: "Challenging", verify: "Verifying"};
  const SECTION_TITLES = {command: "Command Centre", map: "Live Intelligence Map", workforce: "Workforce", tasks: "Tasks and workflows",
                          replay: "Time Machine", missions: "Missions", performance: "Performance", roadmap: "Coming next"};
  let state = null, map = null, selected = null, lastSubject = null, section = "command";
  let project = sessionStorage.getItem("jarvis.project") || "";
  let agentFilter = null, showDone = false, replay = null, lastSeq = 0, pending = null;

  function ago(ts) {
    if (!ts) return "unknown";
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 60) return "just now"; if (s < 3600) return Math.floor(s / 60) + " min ago";
    if (s < 86400) return Math.floor(s / 3600) + " h ago"; return Math.floor(s / 86400) + " d ago";
  }
  const clock = (ts) => ts ? new Date(ts * 1000).toLocaleTimeString("en-GB", {hour: "2-digit", minute: "2-digit"}) : "—";
  const stamp = (ts) => ts ? new Date(ts * 1000).toLocaleString("en-GB", {day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit"}) : "—";

  async function api(path, body, extra = {}) {
    const opts = {cache: "no-store", credentials: "same-origin", headers: {}};
    if (body !== undefined) {
      opts.method = "POST";
      opts.headers["X-Requested-With"] = "ledgerslab-admin";
      if (body instanceof Blob) { opts.headers["Content-Type"] = body.type || "audio/webm"; opts.body = body; }
      else { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    }
    Object.assign(opts, extra);
    const r = await fetch(path, opts);
    if (r.status === 401 && body === undefined && !extra.soft) { window.location.assign("/login"); throw new Error("sign in"); }
    if (extra.raw) { if (!r.ok) throw Object.assign(new Error((await r.json().catch(() => ({}))).error || "HTTP " + r.status), {status: r.status}); return r; }
    const data = await r.json().catch(() => ({error: "unreadable response"}));
    if (!r.ok) throw Object.assign(new Error(data.error || "HTTP " + r.status), {status: r.status, data});
    return data;
  }

  // ---------------------------------------------------------------- state
  async function refresh() {
    try {
      state = await api("/api/jarvis/state");
      render();
    } catch (err) {
      $("freshness").textContent = "Connection lost: retrying";
      $("freshness").classList.add("stale");
    }
  }

  function inProject(x) { return !project || x.project === project || (x.projects || []).includes(project); }

  function render() {
    if (!state) return;
    renderTop(); renderStrip(); renderSide(); renderMap();
    if (section === "workforce") renderWorkforce();
    if (section === "tasks") renderTasks();
    if (section === "performance") renderPerformance();
    if (section === "roadmap") renderRoadmap();
    if (section === "missions" && !renderMissions.loaded) loadMissions();
    if (selected) openInspector(selected, false);
    $("voice-status").textContent = "Voice: " + (state.voice.provider === "elevenlabs" ? "ElevenLabs (British voice)" : "browser speech (ElevenLabs key not set)") +
      (state.operator ? "" : " · read-only: sign in as administrator to act");
  }

  function renderTop() {
    const sel = $("project");
    if (sel.options.length === 1) {
      for (const p of state.projects) {
        const o = el("option", p.name + (p.status === "not authorised" ? " (not authorised)" : ""));
        o.value = p.name; o.disabled = p.status === "not authorised"; sel.append(o);
      }
      sel.value = project;
    }
    const s = state.sources, box = $("sources");
    box.replaceChildren();
    const pill = (label, level, title) => { const p = el("span", label, "src " + level); p.title = title; box.append(p); };
    for (const g of s.github) if (g.status !== "not authorised")
      pill(g.project, g.status === "connected" ? "ok" : g.status === "stale" ? "warn" : "bad", `GitHub ${g.status} via ${s.github_access}`);
    pill("Journal", s.journal.startsWith("signature") ? "ok" : "warn", "Runtime journal: " + s.journal);
    const actions = Object.values(s.actions);
    pill("Runs", actions.length && actions.every((v) => v === "connected") ? "ok" : "warn", "GitHub Actions jobs: " + JSON.stringify(s.actions));
    pill("Ledger", s.ledger === "connected" ? "ok" : "warn", "Runtime ledger (spend, models): " + s.ledger);
    pill("Controls", s.controls === "confirmed" ? "ok" : "warn", "Control publication to hosted runners: " + s.controls);
    pill("Writes", s.writes === "enabled" ? "ok" : "warn", "GitHub task writes: " + s.writes);
    const f = $("freshness");
    f.textContent = state.stale ? `STALE · last refresh ${ago(state.observed_at)}` : `Live · ${ago(state.observed_at)}`;
    f.classList.toggle("stale", !!state.stale);
  }

  function renderStrip() {
    const s = state.summary, strip = $("pulse-strip");
    strip.replaceChildren();
    const chip = (n, label, cls) => { const c = el("div", null, "chip " + (cls || "")); c.append(el("b", n == null ? "—" : String(n)), el("span", label)); strip.append(c); };
    chip(s.agents_working, `of ${s.agents_known} agents working`, s.agents_working ? "live" : "");
    chip(s.tasks_in_flight, "stages in flight", s.tasks_in_flight ? "live" : "");
    chip(s.tasks_open, "open tasks");
    chip(s.needs_you, "need you", s.needs_you ? "alert" : "");
    chip(s.blocked, "blocked", s.blocked ? "alert" : "");
    chip(s.verified_24h, "verified · 24 h");
    chip(s.merged_24h, "merged · 24 h");
    chip(s.rejections_24h, "rejections · 24 h", s.rejections_24h ? "alert" : "");
  }

  function renderSide() {
    const att = $("attention"); att.replaceChildren();
    const items = state.attention.filter(inProject);
    if (!items.length) att.append(el("li", "Nothing needs you.", "empty"));
    for (const t of items.slice(0, 8)) {
      const li = el("li", null, "lvl-" + t.attention.level);
      li.append(el("b", `#${t.number} ${t.title}`), el("small", t.attention.reason));
      li.addEventListener("click", () => focusNode(t.id)); att.append(li);
    }
    const sig = $("signals"); sig.replaceChildren();
    const signals = (state.signals || []).filter((x) => !project || !x.project || x.project === project);
    if (!signals.length) sig.append(el("li", "No stalls, failed runs, bottlenecks or repeated rejections.", "empty"));
    for (const x of signals.slice(0, 6)) {
      const li = el("li", null, "lvl-" + x.level);
      li.append(el("b", x.text));
      if (x.evidence && x.evidence.length) li.append(el("small", "Evidence: " + x.evidence.slice(0, 3).join(" · ")));
      if (x.task) li.addEventListener("click", () => focusNode(x.task));
      sig.append(li);
    }
    const live = $("live"); live.replaceChildren();
    const busy = state.agents.filter((a) => a.availability === "working" && inProject(a));
    if (!busy.length) live.append(el("li", "No agent is mid-stage right now.", "empty"));
    for (const a of busy) {
      const li = el("li");
      li.append(el("b", `${a.name}`), el("small", `${FN[a.current.function] || a.current.function} #${a.current.number} · since ${ago(a.current.since)}${a.current.job ? " · run active" : ""}`));
      li.addEventListener("click", () => focusNode(a.id)); live.append(li);
    }
  }

  // ---------------------------------------------------------------- map
  function graphModel(snapshot) {
    const nodes = [], edges = [];
    const view = map.view;
    const depth = {};
    const tasks = snapshot.tasks.filter((t) => inProject(t) && (showDone || !["merged", "closed"].includes(t.status) || t.phase.state === "working"));
    const ids = new Set(tasks.map((t) => t.id));
    const byNumber = Object.fromEntries(tasks.map((t) => [t.project + "#" + t.number, t]));
    const d = (t, seen = new Set()) => {
      if (depth[t.id] != null) return depth[t.id];
      if (seen.has(t.id)) return 0; seen.add(t.id);
      const deps = t.dependencies.map((n) => byNumber[t.project + "#" + n]).filter(Boolean);
      return (depth[t.id] = deps.length ? 1 + Math.max(...deps.map((x) => d(x, seen))) : 0);
    };
    tasks.forEach((t) => d(t));
    const activeAgents = new Set();
    for (const t of tasks) {
      const working = t.phase.state === "working";
      const blocked = t.status === "blocked" || ["rejected", "stalled"].includes(t.phase.state);
      nodes.push({id: t.id, kind: "task", project: t.project, label: "#" + t.number, sub: t.title.slice(0, 26),
                  title: `#${t.number} ${t.title}\n${t.status}${t.phase.function ? " · " + t.phase.function + " " + t.phase.state : ""}`,
                  aria: `Task ${t.number}, ${t.title}, ${t.status}`, depth: depth[t.id],
                  check: ["merged", "closed"].includes(t.status),
                  classes: [`status-${t.status.replace(/\s+/g, "-")}`, working ? "working" : "", blocked ? "blocked" : "", t.attention && t.attention.level === "critical" ? "attention" : ""].join(" ")});
      if (working && t.phase.peer) activeAgents.add("agent:" + t.phase.peer);
    }
    if (view !== "dependencies") {
      for (const a of snapshot.agents.filter(inProject)) {
        nodes.push({id: a.id, kind: "agent", label: a.name, sub: a.current ? (FN[a.current.function] || "") + " #" + a.current.number : a.availability,
                    initial: (a.vendor || a.peer || "A").replace("peer-", "")[0].toUpperCase(),
                    title: `${a.name}\n${a.models.join(", ") || a.configured_model || "model not reported"}`,
                    classes: a.availability, aria: `Agent ${a.name}, ${a.availability}`});
      }
    }
    if (view === "execution") {
      for (const p of snapshot.projects.filter((p) => p.status !== "not authorised" && (!project || p.name === project)))
        nodes.push({id: p.id, kind: "project", label: p.name, sub: p.status, title: `${p.name}: ${p.status}. Double-click to collapse.`});
      for (const pr of snapshot.prs.filter((pr) => inProject(pr)))
        if (snapshot.edges.some((e) => e.kind === "delivers" && e.target === pr.id && ids.has(e.source)))
          nodes.push({id: pr.id, kind: "pr", project: pr.project, label: "PR " + pr.number, title: `PR #${pr.number} ${pr.title} (${pr.state})`, classes: "state-" + pr.state});
    }
    const present = new Set(nodes.map((n) => n.id));
    for (const e of snapshot.edges) {
      if (!present.has(e.source) || !present.has(e.target)) continue;
      if (view === "dependencies" && e.kind !== "depends") continue;
      if (view === "collaboration" && !["works", "handoff"].includes(e.kind)) continue;
      if (view === "execution" && e.kind === "handoff") continue;
      edges.push(e);
    }
    if (view === "collaboration") {
      // keep only tasks that agents touched
      const touched = new Set(edges.filter((e) => e.kind === "works").map((e) => e.target));
      return {nodes: nodes.filter((n) => n.kind !== "task" || touched.has(n.id)), edges};
    }
    return {nodes, edges};
  }

  function renderMap() {
    if (replay) return;
    const {nodes, edges} = graphModel(state);
    map.setData(nodes, edges);
    if (!renderMap.fitted && nodes.length) { renderMap.fitted = true; setTimeout(() => map.fit(), 900); }
    renderAgentFilter();
    map.dim(agentFilter ? (n) => n.id === agentFilter || n.kind === "project" ||
      state.edges.some((e) => e.source === agentFilter && e.target === n.id) : null);
  }

  function renderAgentFilter() {
    const box = $("agent-filter"); box.replaceChildren();
    for (const a of state.agents) {
      const b = el("button", a.name.replace(" peer", ""), agentFilter === a.id ? "on" : "");
      b.type = "button"; b.title = "Show only work involving " + a.name;
      b.addEventListener("click", () => { agentFilter = agentFilter === a.id ? null : a.id; renderMap(); });
      box.append(b);
    }
  }

  function focusNode(id) {
    if (section !== "command" && section !== "map") show("command");
    selected = id; lastSubject = id;
    map.select(id); map.highlight(id);
    openInspector(id, true);
  }

  // ---------------------------------------------------------------- inspector
  function dl(rows) {
    const d = el("dl");
    for (const [k, v] of rows) { d.append(el("dt", k)); const dd = el("dd"); if (v instanceof Node) dd.append(v); else dd.textContent = v == null || v === "" ? "unknown" : String(v); d.append(dd); }
    return d;
  }
  function link(text, href) { const a = el("a", text); a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer"; return a; }
  function badge(text, cls) { return el("span", text, "badge " + (cls || "")); }
  function actionButtons(list) {
    const box = el("div", null, "actions");
    for (const [label, command] of list) {
      const b = el("button", label); b.type = "button";
      b.addEventListener("click", () => typeof command === "function" ? command() : ask(command));
      box.append(b);
    }
    return box;
  }

  function openInspector(id, scroll) {
    const body = $("ins-body");
    const task = state.tasks.find((t) => t.id === id);
    const agent = state.agents.find((a) => a.id === id);
    const proj = state.projects.find((p) => p.id === id);
    const pr = state.prs.find((p) => p.id === id);
    if (!task && !agent && !proj && !pr) { closeInspector(); return; }
    body.replaceChildren();
    if (task) {
      body.append(el("div", `Task · ${task.project}`, "kicker"), el("h3", `#${task.number} ${task.title}`));
      const st = badge(task.status, ["merged", "closed"].includes(task.status) ? "good" : task.status === "blocked" ? "bad" : "live");
      const ph = badge(task.phase.function ? `${task.phase.function}: ${task.phase.state}` : task.phase.state,
                       task.phase.state === "rejected" || task.phase.state === "stalled" ? "bad" : task.phase.state === "working" ? "live" : "");
      const row = el("div"); row.append(st, " ", ph); body.append(row);
      body.append(dl([["Issue", link("#" + task.number + " on GitHub", task.url)],
        ["Current agent", task.phase.state === "working" ? task.phase.peer : "none"],
        ["Since", task.phase.since ? stamp(task.phase.since) : "—"],
        ["Correction rounds", task.phase.rounds], ["Depends on", task.dependencies.map((d) => "#" + d).join(", ") || "none"],
        ["Labels", task.labels.join(", ") || "none"],
        ["Run", task.job ? link(task.job.name, task.job.url) : "no active run observed"]]));
      if (task.blockers.length) { const s = el("section"); s.append(el("h4", "Blockers")); const ul = el("ul"); task.blockers.forEach((b) => ul.append(el("li", b))); s.append(ul); body.append(s); }
      if (task.prs.length) { const s = el("section"); s.append(el("h4", "Pull requests")); const ul = el("ul");
        task.prs.forEach((p) => { const li = el("li"); li.append(link(`#${p.number} ${p.title}`, p.url), " ", badge(p.state + (p.draft ? " draft" : ""))); ul.append(li); }); s.append(ul); body.append(s); }
      const s = el("section"); s.append(el("h4", "Journal (signed runtime records)"));
      const ul = el("ul");
      if (!task.journal.length) ul.append(el("li", "No runtime records yet."));
      for (const r of task.journal.slice().reverse().slice(0, 14)) {
        const li = el("li", `${clock(r.ts)} · ${r.peer} ${r.action} ${r.function}${r.tests_passed === true ? " · tests passed" : r.tests_passed === false ? " · tests failed" : ""}${r.verified ? " · signature verified" : ""}`);
        if (r.action === "rejected") li.className = "k-stage-rejected";
        if (r.findings) li.append(el("div", "Findings: " + r.findings, "muted"));
        ul.append(li);
      }
      s.append(ul); body.append(s);
      const acts = [["Explain", `why is #${task.number} ${task.status}?`]];
      if (state.operator && task.project === "Ledger’s Lab" && !["merged", "closed"].includes(task.status)) {
        acts.push(task.labels.includes("hold") ? ["Resume", `resume #${task.number}`] : ["Pause", `pause #${task.number}`]);
        acts.push(task.labels.includes("priority") ? ["Lower priority", `lower priority of #${task.number}`] : ["Prioritise", `prioritise #${task.number}`]);
        acts.push(["Investigate", `investigate the problem in #${task.number}`]);
      }
      if (task.prs.length) acts.push(["Open PR", () => window.open(task.prs[0].url, "_blank", "noopener")]);
      body.append(actionButtons(acts));
    } else if (agent) {
      body.append(el("div", "Agent", "kicker"), el("h3", agent.name));
      const row = el("div"); row.append(badge(agent.availability, agent.availability === "working" ? "live" : ""), " ",
        badge(agent.function ? "function: " + agent.function : "no function right now")); body.append(row);
      body.append(dl([["Identity", agent.peer], ["Vendor", agent.vendor],
        ["Model", agent.models.length ? agent.models.join(", ") : agent.configured_model ? agent.configured_model + " (configured, not yet reported)" : "not reported"],
        ["Projects", agent.projects.join(", ")],
        ["Current work", agent.current ? `${FN[agent.current.function]} #${agent.current.number} ${agent.current.title}` : "none"],
        ["Last active", agent.last_active ? stamp(agent.last_active) + " (" + ago(agent.last_active) + ")" : "unknown"],
        ["Outcomes", `${agent.completed} passed · ${agent.rejected} rejected`]]));
      const s = el("section"); s.append(el("h4", "By function"));
      const ul = el("ul");
      for (const [fn, c] of Object.entries(agent.stats)) ul.append(el("li", `${fn}: ${c.passed || 0} passed, ${c.rejected || 0} rejected`));
      if (!ul.children.length) ul.append(el("li", "No outcomes observed yet."));
      s.append(ul); body.append(s);
      const h = el("section"); h.append(el("h4", "Recent activity (evidence: signed journal)")); const hl = el("ul");
      for (const r of agent.history.slice().reverse().slice(0, 15)) hl.append(el("li", `${stamp(r.ts)} · ${r.action} ${r.function} on #${r.task}`));
      h.append(hl); body.append(h);
      const l = el("section"); l.append(el("h4", "Learning history"), el("p", "No validated lessons are recorded yet. Collective memory is Phase 3.", "muted")); body.append(l);
      body.append(actionButtons([["Progress report", `progress report from ${agent.peer}`],
        ["Show its work", () => { agentFilter = agent.id; renderMap(); }]]));
    } else if (proj) {
      body.append(el("div", "Project", "kicker"), el("h3", proj.name));
      body.append(dl([["Repository", proj.repository], ["GitHub", proj.status], ["Runs", proj.actions], ["Refreshed", stamp(proj.fetched_at)],
        ["Tasks", Object.entries(proj.counts).map(([k, v]) => `${v} ${k}`).join(", ")]]));
      body.append(actionButtons([["What’s happening?", `what's happening with ${proj.name}?`],
        ["Filter to project", () => { project = proj.name; $("project").value = project; sessionStorage.setItem("jarvis.project", project); render(); }]]));
    } else if (pr) {
      body.append(el("div", "Pull request", "kicker"), el("h3", `#${pr.number} ${pr.title}`));
      body.append(dl([["State", pr.state + (pr.draft ? " (draft)" : "")], ["Branch", pr.branch], ["Link", link("Open on GitHub", pr.url)]]));
    }
    $("inspector").hidden = false;
    if (scroll) $("inspector").scrollTop = 0;
  }
  function closeInspector() { $("inspector").hidden = true; selected = null; map && map.select(null); }
  $("ins-close").addEventListener("click", closeInspector);

  // ---------------------------------------------------------------- sections
  function show(name) {
    section = name;
    document.querySelectorAll(".rail button[data-section]").forEach((b) => b.classList.toggle("active", b.dataset.section === name));
    const target = name === "map" || name === "replay" ? "command" : name;
    document.querySelectorAll(".live-card").forEach((c) => { c.hidden = name === "replay"; });
    $("replay-side").hidden = name !== "replay";
    if (name !== "replay" && replay) { replay = null; $("replay-banner").hidden = true; map.setData([], []); renderMap.fitted = false; }
    document.querySelectorAll(".section").forEach((s) => s.classList.toggle("active", s.id === "sec-" + target));
    $("section-title").textContent = SECTION_TITLES[name];
    if (name === "map") enterFullscreen();
    render();
    if (name === "replay") loadReplay();
  }
  document.querySelectorAll(".rail button[data-section]").forEach((b) => b.addEventListener("click", () => show(b.dataset.section)));

  function renderWorkforce() {
    const box = $("agents"); box.replaceChildren();
    const agents = state.agents.filter(inProject);
    if (!agents.length) box.append(el("p", "No agents observed yet. Agents appear when the runtime journals their first stage.", "muted"));
    for (const a of agents) {
      const card = el("article", null, "glass agent-card " + a.availability);
      const head = el("header"); head.append(el("div", (a.vendor || "A")[0].toUpperCase(), "avatar"));
      const t = el("div"); t.append(el("h3", a.name), badge(a.availability, a.availability === "working" ? "live" : "")); head.append(t);
      card.append(head);
      card.append(el("p", a.current ? `${FN[a.current.function]} #${a.current.number} · ${a.current.title}` : `Last active ${ago(a.last_active)}`));
      card.append(el("p", `Model: ${a.models.join(", ") || (a.configured_model ? a.configured_model + " (configured)" : "not reported")}`));
      const bars = el("div", null, "bars");
      a.history.filter((r) => r.action !== "start").slice(-24).forEach((r) => { const i = el("i", null, r.action === "rejected" ? "rej" : ""); i.style.height = r.action === "rejected" ? "100%" : "70%"; i.title = `${r.action} ${r.function} #${r.task}`; bars.append(i); });
      card.append(bars, el("p", `${a.completed} passed · ${a.rejected} rejected`));
      card.addEventListener("click", () => focusNode(a.id));
      box.append(card);
    }
  }

  function renderTasks() {
    const q = $("task-search").value.toLowerCase();
    const rows = $("task-rows"); rows.replaceChildren();
    const list = state.tasks.filter(inProject).filter((t) => !q || (`#${t.number} ${t.title} ${t.status}`).toLowerCase().includes(q));
    $("task-total").textContent = `${list.length} tasks`;
    for (const t of list) {
      const tr = el("tr");
      const c1 = el("td"); c1.append(el("b", `#${t.number} `), t.title, el("div", t.project, "muted"));
      const c2 = el("td"); c2.append(badge(t.status, ["merged", "closed"].includes(t.status) ? "good" : t.status === "blocked" ? "bad" : ""));
      const c3 = el("td", t.phase.function ? `${t.phase.function} · ${t.phase.state}` : t.phase.state);
      const c4 = el("td", t.phase.state === "working" ? t.phase.peer : "—");
      const c5 = el("td"); if (t.prs[0]) c5.append(link("#" + t.prs[0].number, t.prs[0].url), " ", badge(t.prs[0].state)); else c5.textContent = "—";
      const c6 = el("td", t.updated_at ? new Date(t.updated_at).toLocaleString("en-GB") : "—");
      tr.append(c1, c2, c3, c4, c5, c6);
      tr.addEventListener("click", () => focusNode(t.id));
      rows.append(tr);
    }
  }
  $("task-search").addEventListener("input", renderTasks);

  function renderPerformance() {
    const box = $("perf"); box.replaceChildren();
    const s = state.summary;
    const card = (title, big, note, ratio) => {
      const c = el("article", null, "glass perf-card"); c.append(el("h3", title), el("div", big == null ? "unknown" : String(big), "big"));
      if (ratio != null) { const m = el("div", null, "meter"); const i = el("i"); i.style.width = Math.round(ratio * 100) + "%"; m.append(i); c.append(m); }
      c.append(el("small", note)); box.append(c);
    };
    const totals = state.performance.agents.reduce((acc, a) => { acc.p += a.passed; acc.r += a.rejected; return acc; }, {p: 0, r: 0});
    const decided = totals.p + totals.r;
    card("Stage acceptance", decided ? Math.round(100 * totals.p / decided) + "%" : null, `${totals.p} passed of ${decided} decided stages observed (journal).`, decided ? totals.p / decided : null);
    card("Verified in 24 h", s.verified_24h, "Tasks that passed independent verification.");
    card("Merged in 24 h", s.merged_24h, "Pull requests merged (GitHub).");
    card("Rejections in 24 h", s.rejections_24h, "Independent reviewers rejecting submitted work.");
    for (const a of state.performance.agents) {
      card(a.name, a.build_pass_rate == null ? `${a.passed} passed` : Math.round(a.build_pass_rate * 100) + "% build first-pass",
        `${a.starts} stage starts · ${a.passed} passed · ${a.rejected} rejected` + (a.samples ? ` · ${a.samples} build samples` : ""), a.build_pass_rate);
    }
    const led = state.ledger || {};
    card("Token usage and cost", led.status === "connected" ? "see Tables" : null,
      led.status === "connected" ? "From the runtime ledger." : "Unknown: the runtime ledger has not been received by this host (telemetry ingest not configured).");
    box.append(el("p", state.performance.note + " Single-agent baselines are not yet measured, so no comparison is claimed.", "muted"));
  }

  // ---------------------------------------------------------------- missions
  let missions = null;
  async function loadMissions() {
    renderMissions.loaded = true;
    try { missions = await api("/api/jarvis/missions", undefined, {soft: true}); }
    catch (err) { missions = {error: err.status === 401 ? "Sign in as the administrator to see missions." : err.message}; }
    renderMissions();
  }
  function renderMissions() {
    const m = missions || {};
    $("ms-app").textContent = m.error ? m.error :
      m.app === "configured" ? "The Ledger’s Lab GitHub App is configured on this host." :
      "The Ledger’s Lab GitHub App is not configured on this host, so no repository can be connected or read yet.";
    const install = $("ms-install");
    install.hidden = !(m.install_url && m.app === "configured"); if (m.install_url) install.href = m.install_url;
    $("ms-sync").hidden = m.app !== "configured";
    if (m.execution) $("ms-note").textContent = "Connect a repository, pick it, and describe the outcome. JARVIS reads the repository and plans bounded tasks. " + m.execution;
    const tl = $("ms-tenants"); tl.replaceChildren();
    const tenants = m.tenants || [];
    if (!tenants.length) tl.append(el("li", m.error ? "Unavailable." : "No connected accounts recorded on this host.", "empty"));
    const repoSel = $("ms-repo"); const keep = repoSel.value; repoSel.replaceChildren();
    tenants.forEach((t) => {
      const li = el("li"); li.append(el("b", t.account + " "), el("span", t.status + (t.revoked_by === "human" ? " (disconnected by a person)" : ""), "muted"));
      li.append(el("small", t.repositories.length + " repositor" + (t.repositories.length === 1 ? "y" : "ies") + " authorised"));
      tl.append(li);
      if (t.status === "active") t.repositories.forEach((r) => { const o = el("option", r); o.value = t.installation + "|" + r; repoSel.append(o); });
    });
    if (!repoSel.options.length) { const o = el("option", "No connected repository"); o.value = ""; repoSel.append(o); }
    if ([...repoSel.options].some((o) => o.value === keep)) repoSel.value = keep;
    $("ms-plan").disabled = m.app !== "configured" || !repoSel.value;
    const ml = $("ms-list"); ml.replaceChildren();
    const rows = m.missions || [];
    if (!rows.length) ml.append(el("li", m.error ? "Unavailable." : "No missions yet.", "empty"));
    rows.forEach((x) => {
      const li = el("li"); li.append(el("b", x.repository + " "), el("span", x.state, "muted"), el("small", "Planned " + stamp(x.created) + " · updated " + ago(x.updated)));
      li.tabIndex = 0; li.addEventListener("click", () => openMission(x.installation, x.id));
      li.addEventListener("keydown", (e) => { if (e.key === "Enter") openMission(x.installation, x.id); });
      ml.append(li);
    });
  }
  async function openMission(installation, id) {
    try { showPlan(await api("/api/jarvis/mission?installation=" + encodeURIComponent(installation) + "&id=" + encodeURIComponent(id))); }
    catch (err) { $("ms-status").textContent = err.message; }
  }
  function showPlan(d) {
    const plan = d.plan || {}, box = $("ms-detail"); box.replaceChildren(); box.hidden = false;
    box.append(el("h2", "Plan · " + (plan.repository || d.repository || "")));
    if (d.text) box.append(el("p", "“" + d.text + "”", "muted"));
    const facts = el("p");
    facts.textContent = "State: " + (d.state || "unknown") + ". Development branch: " + (plan.development_branch || "unknown") +
      ". Writes allowed by the repository: " + (plan.writes_allowed ? "yes" : "no") + ". Merge policy: " + (plan.merge_policy || "unknown") + ".";
    box.append(facts);
    if ((plan.clarifications || []).length) { box.append(el("h4", "Needs your answer first")); const ul = el("ul"); plan.clarifications.forEach((c) => ul.append(el("li", c))); box.append(ul); }
    const tasks = plan.tasks || [];
    box.append(el("h4", tasks.length ? tasks.length + " task" + (tasks.length === 1 ? "" : "s") + (plan.truncated ? " (capped at " + plan.max_tasks + ")" : "") : "No eligible work found"));
    if (tasks.length) {
      const ol = el("ol", null, "ms-tasks");
      tasks.forEach((t) => {
        const li = el("li"); li.append(el("b", t.kind.replace(/_/g, " ") + (t.ref ? " #" + t.ref : "") + " "), el("span", t.phase.replace(/_/g, " "), "muted"));
        li.append(el("small", t.reason + (t.depends_on.length ? " · after " + t.depends_on.join(", ") : "")));
        ol.append(li);
      });
      box.append(ol);
    }
    if ((plan.governance_gaps || []).length) box.append(el("p", "Governance gaps: " + plan.governance_gaps.join("; "), "muted"));
    box.append(el("p", d.execution || (missions && missions.execution) || "", "muted"));
  }
  $("ms-repo").addEventListener("change", () => { $("ms-plan").disabled = !(missions && missions.app === "configured" && $("ms-repo").value); });
  $("ms-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const [installation, repository] = ($("ms-repo").value || "|").split("|");
    const text = $("ms-text").value.trim();
    if (!repository || !text) return;
    $("ms-plan").disabled = true; $("ms-status").textContent = "Reading " + repository + " and planning…";
    try {
      const d = await api("/api/jarvis/missions/plan", {installation: Number(installation), repository, text});
      $("ms-status").textContent = "Planned."; $("ms-text").value = "";
      showPlan(Object.assign({text}, d)); await loadMissions();
    } catch (err) { $("ms-status").textContent = "Not planned: " + err.message; }
    finally { $("ms-plan").disabled = false; }
  });
  $("ms-sync").addEventListener("click", async () => {
    $("ms-status").textContent = "Reading installations from GitHub…";
    try { const c = await api("/api/jarvis/missions/sync", {}); $("ms-status").textContent = c.installations + " installation(s), " + c.repositories + " repositories."; await loadMissions(); }
    catch (err) { $("ms-status").textContent = "Refresh failed: " + err.message; }
  });

  function renderRoadmap() {
    const items = [
      ["PHASE 2", "Mission Control", "Planning works now under Missions: pick a connected repository, describe the outcome, and JARVIS reads it and plans bounded, dependent tasks. Not yet delivered: running those plans on connected repositories, which stays switched off until the reviewed execution path is built."],
      ["PHASE 2", "Proactive intelligence and recovery", "Stalled stages, rejections and blockers are already detected and shown under Needs you. Automatic recovery after rejection arrives with the runtime’s self-correction change."],
      ["PHASE 2", "Scheduled briefings", "On-demand briefings work now (“Jarvis, brief me”). Scheduled delivery is not yet built."],
      ["PHASE 3", "Intelligence Memory", "Validated lessons with provenance, evidence and version history. Not yet built: nothing here is presented as learned."],
      ["PHASE 3", "Simulation Lab", "Compare orchestration strategies against recorded history before committing resources. Not yet built."],
      ["PHASE 3", "Research and Discovery", "Investigation tasks can be created now; competing-hypothesis research missions are not yet built."],
    ];
    const box = $("roadmap"); box.replaceChildren();
    for (const [phase, title, text] of items) { const c = el("article", null, "glass road-card"); c.append(el("div", phase, "phase"), el("h3", title), el("p", text)); box.append(c); }
  }

  // ---------------------------------------------------------------- events
  function describeEvent(e) {
    const who = e.agent ? e.agent.replace("agent:", "") : "";
    const t = e.task ? ` #${e.task}` : "";
    switch (e.kind) {
      case "stage.started": return `${who} started ${e.function}${t}`;
      case "stage.passed": return `${who} passed ${e.function}${t}${e.tests_passed ? " · tests green" : ""}`;
      case "stage.rejected": return `${who} rejected${t} at ${e.function}`;
      case "stage.released": return `${who} released${t} (control)`;
      case "job.started": return `Run started: ${e.name}`;
      case "job.completed": return `Run ${e.conclusion || "finished"}: ${e.name}`;
      case "pr.merged": return `PR #${e.pr} merged${t}`;
      case "task.status": return `${t.trim()} ${e.from} → ${e.to}`;
      case "signal.raised": return `Noticed: ${e.text}`;
      case "runtime.audit": return `${e.actor}: ${e.action}${t}`;
      case "missions.planned": return `Mission planned: ${e.tasks} task${e.tasks === 1 ? "" : "s"}`;
      case "missions.stopped": return `${e.missions} mission${e.missions === 1 ? "" : "s"} stopped`;
      case "missions.connections_synced": return `Connections refreshed: ${e.installations} installation${e.installations === 1 ? "" : "s"}`;
      default: return e.kind.startsWith("command.") ? `JARVIS ${e.kind.slice(8)}${t}: ${e.outcome}` : e.kind;
    }
  }

  function feedItem(e, fresh) {
    const li = el("li", null, fresh ? "new" : "");
    li.append(el("time", clock(e.ts)), el("span", describeEvent(e), "k-" + e.kind.replace(".", "-")));
    li.title = new Date(e.ts * 1000).toLocaleString("en-GB") + (e.project ? " · " + e.project : "");
    if (e.task && e.project) li.addEventListener("click", () => focusNode(`task:${e.project}#${e.task}`));
    return li;
  }

  function animate(e) {
    if (!map) return;
    const task = e.task && e.project ? `task:${e.project}#${e.task}` : null;
    if (e.kind === "stage.started" && e.agent && task) map.flow(e.agent, task, "flow");
    else if (e.kind === "stage.passed" && e.agent && task) { map.flow(e.agent, task, "pass"); map.shock(task, "pass"); }
    else if (e.kind === "stage.rejected" && task) {
      map.shock(task, "");
      const t = state && state.tasks.find((x) => x.id === task);
      const builder = t && (t.journal.find((r) => r.stage === "ready") || {}).peer;
      if (builder) setTimeout(() => map.flow(task, "agent:" + builder, "reject"), 500);
    } else if (e.kind === "pr.merged" && task) map.shock(task, "pass");
    else if (e.kind === "job.started" && task) map.highlight(task);
  }

  async function loadEvents(initial) {
    const data = await api("/api/jarvis/events?after=" + lastSeq).catch(() => null);
    if (!data) return;
    handleEvents(data.events, !initial);
  }

  function handleEvents(events, fresh) {
    const feed = $("feed");
    for (const e of events) {
      if (e.seq <= lastSeq) continue;
      lastSeq = e.seq;
      if (project && e.project && e.project !== project) continue;
      feed.prepend(feedItem(e, fresh));
      if (fresh && !replay) animate(e);
    }
    while (feed.children.length > 150) feed.lastChild.remove();
    $("event-count").textContent = `· ${lastSeq} recorded`;
    if (fresh && events.length) setTimeout(refresh, 400);
  }

  function connectStream() {
    if (!window.EventSource) { setInterval(() => loadEvents(false), 15000); return; }
    let src = null;
    const open = () => {
      src = new EventSource("/api/jarvis/stream?after=" + lastSeq);
      src.addEventListener("jarvis", (m) => { try { handleEvents([JSON.parse(m.data)], true); } catch (_) { /* ignore */ } });
      src.onerror = () => { src.close(); setTimeout(open, 4000); };
    };
    open();
  }

  // ---------------------------------------------------------------- replay
  async function loadReplay() {
    const hours = Number($("replay-range").value);
    const now = Date.now() / 1000;
    const data = await api(`/api/jarvis/replay?since=${now - hours * 3600}&until=${now}`).catch(() => ({events: []}));
    const events = data.events.filter((e) => !project || !e.project || e.project === project);
    const from = events.length ? Math.max(now - hours * 3600, events[0].ts - 30) : now - hours * 3600;
    replay = {events, from, to: now, t: from, playing: false, idx: 0};
    closeInspector();
    const log = $("replay-log"); log.replaceChildren();
    if (!events.length) log.append(el("li", "No events recorded in this window. History starts when this host first observed the workforce."));
    events.forEach((e, i) => { const li = feedItem(e, false); li.dataset.i = i; log.append(li); });
    $("replay-banner").hidden = false;
    applyReplayTime(replay.from);
  }

  function replayState(t) {
    // Rebuild task phases and agent activity from recorded events up to time t.
    const tasks = new Map(), agents = new Map();
    for (const e of replay.events) {
      if (e.ts > t) break;
      if (!e.kind.startsWith("stage.") || !e.task) continue;
      const id = `task:${e.project}#${e.task}`;
      const cur = tasks.get(id) || {id, number: e.task, project: e.project, peers: []};
      cur.state = {"stage.started": "working", "stage.passed": "passed", "stage.rejected": "rejected", "stage.released": "released"}[e.kind];
      cur.fn = e.function; cur.peer = e.agent;
      if (!cur.peers.includes(e.agent)) cur.peers.push(e.agent);
      if (e.kind === "stage.passed" && e.function === "verify") cur.state = "verified";
      tasks.set(id, cur);
      agents.set(e.agent, {working: e.kind === "stage.started" ? id : null});
    }
    return {tasks, agents};
  }

  function applyReplayTime(t) {
    replay.t = t;
    const {tasks, agents} = replayState(t);
    const nodes = [], edges = [];
    for (const [id, a] of agents) nodes.push({id, kind: "agent", label: id.replace("agent:peer-", "").replace("agent:", ""), initial: id.replace("agent:peer-", "")[0].toUpperCase(), classes: a.working ? "working" : "idle"});
    for (const task of tasks.values()) {
      const live = state && state.tasks.find((x) => x.id === task.id);
      nodes.push({id: task.id, kind: "task", project: task.project, label: "#" + task.number, sub: live ? live.title.slice(0, 26) : "",
                  check: task.state === "verified", classes: `${task.state === "working" ? "working" : ""} ${task.state === "rejected" ? "blocked attention" : ""} ${task.state === "verified" ? "status-merged" : ""}`});
      task.peers.forEach((p, i) => {
        edges.push({source: p, target: task.id, kind: "works", active: task.state === "working" && task.peer === p});
        if (i) edges.push({source: task.peers[i - 1], target: p, kind: "handoff"});
      });
    }
    map.setData(nodes, edges);
    if (!replay.fitted && nodes.length) { replay.fitted = true; setTimeout(() => map.fit(), 900); }
    $("replay-clock").textContent = new Date(t * 1000).toLocaleString("en-GB");
    $("replay-scrub").value = Math.round(1000 * (t - replay.from) / Math.max(1, replay.to - replay.from));
    document.querySelectorAll("#replay-log li[data-i]").forEach((li) => {
      const e = replay.events[Number(li.dataset.i)];
      li.classList.toggle("past", e.ts <= t);
    });
  }

  function replayTick(prev) {
    if (!replay || !replay.playing) return;
    requestAnimationFrame((now) => {
      const dt = prev ? (now - prev) / 1000 : 0;
      const speed = Number($("replay-speed").value);
      let t = Math.min(replay.to, replay.t + dt * speed);
      // skip quiet stretches: jump to just before the next recorded event
      const next = replay.events.find((e) => e.ts > replay.t);
      if (next && next.ts - t > speed * 1.5) t = next.ts - speed * .5;
      if (!next) t = replay.to;
      for (const e of replay.events) if (e.ts > replay.t && e.ts <= t) setTimeout(() => animate(e), 30);
      applyReplayTime(t);
      if (t >= replay.to) { replay.playing = false; $("replay-play").textContent = "▶ Play"; return; }
      replayTick(now);
    });
  }
  $("replay-play").addEventListener("click", async () => {
    if (!replay) await loadReplay();
    replay.playing = !replay.playing;
    $("replay-play").textContent = replay.playing ? "❚❚ Pause" : "▶ Play";
    if (replay.playing) { if (replay.t >= replay.to) applyReplayTime(replay.from); replayTick(0); }
  });
  $("replay-scrub").addEventListener("input", (e) => { if (replay) applyReplayTime(replay.from + (replay.to - replay.from) * Number(e.target.value) / 1000); });
  $("replay-range").addEventListener("change", loadReplay);
  $("replay-exit").addEventListener("click", exitReplay);
  function exitReplay() { show("command"); }

  // ---------------------------------------------------------------- conversation
  const convo = $("convo");
  function say(who, text, extra) {
    const m = el("div", null, "msg " + who);
    if (who === "jarvis") m.append(el("b", "JARVIS"));
    const span = el("span"); m.append(span);
    if (who === "jarvis" && !reduced()) {
      let i = 0; const words = text.split(" ");
      const step = () => { span.textContent = words.slice(0, ++i).join(" "); convo.scrollTop = convo.scrollHeight; if (i < words.length) setTimeout(step, 22); else if (extra) m.append(extra); };
      step();
    } else { span.textContent = text; if (extra) m.append(extra); }
    convo.append(m);
    while (convo.children.length > 40) convo.firstChild.remove();
    convo.scrollTop = convo.scrollHeight;
    return m;
  }

  function confirmButtons(proposal) {
    const box = el("span", null, "confirm");
    const go = el("button", "Confirm", "go"); go.type = "button";
    const no = el("button", "Cancel"); no.type = "button";
    go.addEventListener("click", () => confirmPending(proposal)); no.addEventListener("click", () => cancelPending(box));
    box.append(go, no); proposal.box = box;
    return box;
  }

  async function confirmPending(proposal) {
    proposal = proposal || pending;
    if (!proposal) return;
    pending = null;
    if (proposal.box) proposal.box.remove();
    let reason = "";
    if (proposal.kind === "master_stop") reason = window.prompt("Reason for the emergency stop (recorded in the audit log):", "Emergency stop via JARVIS") || "";
    if (proposal.kind === "master_stop" && !reason.trim()) { reply({reply: "Cancelled: a reason is required for the kill switch."}); return; }
    try {
      const res = await api("/api/jarvis/confirm", {token: proposal.token, reason});
      reply({reply: res.message});
      if (res.number) setTimeout(() => focusNode(`task:Ledger’s Lab#${res.number}`), 2500);
      setTimeout(refresh, 1500);
    } catch (err) { reply({reply: "That didn't go through, so nothing changed. " + err.message}); }
  }
  function cancelPending(box) { pending = null; if (box) box.remove(); reply({reply: "Cancelled. Nothing was changed."}); }

  function reply(res) {
    const extra = res.proposal ? confirmButtons(res.proposal) : null;
    if (res.proposal) pending = res.proposal;
    say("jarvis", res.reply, extra);
    speak(res.reply);
    for (const d of res.ui || []) directive(d);
    if (res.subject) lastSubject = res.subject;
  }

  function directive(d) {
    if (d.do === "view") setView(d.view);
    else if (d.do === "select") focusNode(d.id);
    else if (d.do === "filter") { project = d.project; $("project").value = project; render(); }
    else if (d.do === "section") { if (d.section === "missions") renderMissions.loaded = false; show(d.section); }
    else if (d.do === "mission") openMission(d.installation, d.id);
    else if (d.do === "open") window.open(d.url, "_blank", "noopener");
    else if (d.do === "navigate") window.location.assign(d.href);
    else if (d.do === "fullscreen") enterFullscreen();
  }

  async function ask(text) {
    text = (text || "").trim();
    if (!text) return;
    stopSpeaking();
    say("you", text);
    if (pending && /^(yes|yeah|confirm|proceed|do it|go ahead|affirmative)\b/i.test(text.replace(/^jarvis[,\s]*/i, ""))) return confirmPending();
    if (pending && /^(no|cancel|stop|abort|never ?mind)\b/i.test(text.replace(/^jarvis[,\s]*/i, ""))) return cancelPending(pending.box);
    try {
      const res = await api("/api/jarvis/command", {text, context: {selected, last_subject: lastSubject, project, view: map ? map.view : "execution"}});
      reply(res);
    } catch (err) { say("jarvis", "I couldn't reach the command service: " + err.message); }
  }
  $("ask").addEventListener("submit", (e) => { e.preventDefault(); const t = $("ask-text").value; $("ask-text").value = ""; ask(t); });

  // ---------------------------------------------------------------- voice
  let audio = null, recorder = null, recognition = null, audioCtx = null, analyser = null, level = 0, speaking = false;
  function ensureAudio() {
    if (!audioCtx) { audioCtx = new (window.AudioContext || window.webkitAudioContext)(); analyser = audioCtx.createAnalyser(); analyser.fftSize = 256; }
    return audioCtx;
  }
  function stopSpeaking() {
    if (audio) { audio.pause(); audio = null; }
    if (window.speechSynthesis) window.speechSynthesis.cancel();
    speaking = false;
  }
  async function speak(text) {
    if (!$("speak-on").checked || !text) return;
    stopSpeaking();
    if (state && state.voice.provider === "elevenlabs" && state.operator) {
      try {
        const r = await api("/api/jarvis/voice/speak", {text}, {raw: true});
        const url = URL.createObjectURL(await r.blob());
        audio = new Audio(url); speaking = true;
        try { const ctx = ensureAudio(); const srcNode = ctx.createMediaElementSource(audio); srcNode.connect(analyser); analyser.connect(ctx.destination); } catch (_) { /* level falls back */ }
        audio.onended = () => { speaking = false; URL.revokeObjectURL(url); };
        await audio.play();
        return;
      } catch (err) { /* fall back to the browser voice */ }
    }
    if (!window.speechSynthesis) return;
    const u = new SpeechSynthesisUtterance(text.replace(/#(\d+)/g, "number $1"));
    u.lang = "en-GB"; u.rate = 1.02;
    const voice = window.speechSynthesis.getVoices().find((v) => v.lang === "en-GB" && /male|daniel|arthur|george|google uk english male/i.test(v.name))
      || window.speechSynthesis.getVoices().find((v) => v.lang === "en-GB");
    if (voice) u.voice = voice;
    u.onstart = () => { speaking = true; }; u.onend = () => { speaking = false; };
    window.speechSynthesis.speak(u);
  }

  async function startListening() {
    stopSpeaking();
    const mic = $("mic");
    if (state && state.voice.provider === "elevenlabs" && state.operator && window.MediaRecorder) {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({audio: true});
        const ctx = ensureAudio(); const srcNode = ctx.createMediaStreamSource(stream); srcNode.connect(analyser);
        const chunks = []; recorder = new MediaRecorder(stream);
        recorder.ondataavailable = (e) => chunks.push(e.data);
        recorder.onstop = async () => {
          stream.getTracks().forEach((t) => t.stop()); mic.setAttribute("aria-pressed", "false");
          const blob = new Blob(chunks, {type: recorder.mimeType || "audio/webm"}); recorder = null;
          try { const res = await api("/api/jarvis/voice/transcribe", blob); if (res.text) ask(res.text); else say("jarvis", "I didn't catch that."); }
          catch (err) { say("jarvis", "Transcription failed: " + err.message); }
        };
        recorder.start(); mic.setAttribute("aria-pressed", "true");
        // stop after ~1.4 s of quiet, or 30 s
        const data = new Uint8Array(analyser.frequencyBinCount); let quiet = 0, heard = false; const began = performance.now();
        const watch = () => {
          if (!recorder) return;
          analyser.getByteTimeDomainData(data);
          const amp = Math.max(...data.map((v) => Math.abs(v - 128)));
          if (amp > 10) { heard = true; quiet = 0; } else quiet += 100;
          if ((heard && quiet > 1400) || performance.now() - began > 30000) { recorder.stop(); return; }
          setTimeout(watch, 100);
        };
        watch();
        return;
      } catch (err) { say("jarvis", "Microphone unavailable: " + err.message); mic.setAttribute("aria-pressed", "false"); return; }
    }
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) { say("jarvis", "This browser has no speech recognition and ElevenLabs isn't configured. Typing works."); return; }
    recognition = new SR(); recognition.lang = "en-GB"; recognition.interimResults = false;
    recognition.onresult = (e) => ask(e.results[0][0].transcript);
    recognition.onend = () => { mic.setAttribute("aria-pressed", "false"); recognition = null; };
    recognition.start(); mic.setAttribute("aria-pressed", "true");
  }
  function stopListening() { if (recorder) recorder.stop(); if (recognition) recognition.stop(); }
  $("mic").addEventListener("click", () => {
    if (speaking) { stopSpeaking(); return; }
    if (recorder || recognition) stopListening(); else startListening();
  });

  // Wake word: browser recognition only, off unless the operator switches it on.
  let wake = null;
  $("wake").addEventListener("change", (e) => {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (e.target.checked) {
      if (!SR) { e.target.checked = false; say("jarvis", "Wake word needs browser speech recognition, which this browser lacks."); return; }
      if (!window.confirm("Allow JARVIS to listen continuously for the word “Jarvis” in this tab? Audio is handled by your browser's speech service. Untick to stop.")) { e.target.checked = false; return; }
      wake = new SR(); wake.lang = "en-GB"; wake.continuous = true; wake.interimResults = false;
      wake.onresult = (ev) => {
        const text = ev.results[ev.results.length - 1][0].transcript.trim();
        if (/^\s*(hey |ok )?jarvis\b/i.test(text)) { const rest = text.replace(/^\s*(hey |ok )?jarvis[,\s]*/i, ""); if (rest) ask(rest); else startListening(); }
      };
      wake.onend = () => { if ($("wake").checked && wake) try { wake.start(); } catch (_) { /* restarting */ } };
      wake.start(); say("jarvis", "Listening for my name. Untick Wake word to stop.");
    } else if (wake) { const w = wake; wake = null; w.stop(); }
  });

  // ---------------------------------------------------------------- orb
  function orb() {
    const c = $("orb"), g = c.getContext("2d"), dpr = window.devicePixelRatio || 1;
    c.width = 120 * dpr; c.height = 120 * dpr; g.scale(dpr, dpr);
    const data = new Uint8Array(128);
    let t = 0;
    const frame = () => {
      t += reduced() ? 0 : .02;
      let target = 0;
      if (analyser && (speaking || recorder)) { analyser.getByteFrequencyData(data); target = data.slice(2, 40).reduce((a, b) => a + b, 0) / (38 * 255); }
      else if (speaking) target = .25 + .15 * Math.sin(t * 9);
      level += (target - level) * .2;
      g.clearRect(0, 0, 120, 120);
      const r = 30 + level * 16;
      const grad = g.createRadialGradient(52, 50, 4, 60, 60, r + 16);
      grad.addColorStop(0, "#ffffff"); grad.addColorStop(.35, "#8fb0ff"); grad.addColorStop(.75, "#7b61ff"); grad.addColorStop(1, "rgba(168,85,247,0)");
      g.fillStyle = grad; g.beginPath(); g.arc(60, 60, r + 16, 0, Math.PI * 2); g.fill();
      g.strokeStyle = "rgba(255,255,255,.85)"; g.lineWidth = 1.5; g.beginPath();
      for (let i = 0; i <= 64; i++) {
        const a = i / 64 * Math.PI * 2;
        const wobble = (recorder || speaking) ? Math.sin(a * 5 + t * 6) * 3 * (0.3 + level * 3) : Math.sin(a * 3 + t) * 1.2;
        const rr = r - 6 + wobble; const x = 60 + Math.cos(a) * rr, y = 60 + Math.sin(a) * rr;
        i ? g.lineTo(x, y) : g.moveTo(x, y);
      }
      g.stroke();
      requestAnimationFrame(frame);
    };
    frame();
  }

  // ---------------------------------------------------------------- controls
  function setView(view) {
    document.querySelectorAll(".seg button").forEach((b) => b.classList.toggle("on", b.dataset.view === view));
    map.setView(view); renderMap(); setTimeout(() => map.fit(), 1200);
  }
  document.querySelectorAll(".seg button").forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));
  $("show-done").addEventListener("change", (e) => { showDone = e.target.checked; renderMap(); });
  $("fit").addEventListener("click", () => map.fit());
  function enterFullscreen() {
    const shell = $("map-shell");
    if (shell.requestFullscreen && !document.fullscreenElement) shell.requestFullscreen().then(() => setTimeout(() => map.fit(), 300)).catch(() => shell.classList.toggle("fullscreen"));
    else if (document.fullscreenElement) document.exitFullscreen();
    else shell.classList.toggle("fullscreen");
  }
  $("full").addEventListener("click", enterFullscreen);
  $("project").addEventListener("change", (e) => { project = e.target.value; sessionStorage.setItem("jarvis.project", project); render(); });
  $("estop").addEventListener("click", () => ask("emergency stop"));
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && document.activeElement.tagName !== "INPUT") { e.preventDefault(); $("ask-text").focus(); }
    if (e.key === "Escape") { closeInspector(); stopSpeaking(); }
  });

  // ---------------------------------------------------------------- boot
  map = new window.JarvisMap($("map"), {
    onSelect: (n) => { selected = n.id; lastSubject = n.id; openInspector(n.id, true); },
    onDropTask: (task, agent) => {
      say("you", `Assign ${task.label} to ${agent.label}`);
      reply({reply: `I won't move ${task.label} onto ${agent.label}: the runtime allocates functions itself and rotates vendors so no model reviews its own work, and pinning a task to one agent isn't supported yet. I can prioritise it instead.`});
    },
  });
  orb();
  (async () => {
    await refresh();
    await loadEvents(true);
    connectStream();
    setInterval(refresh, 30000);
    const s = state && state.summary;
    const hello = s ? `Good to see you. ${s.agents_working ? s.agents_working + " agent" + (s.agents_working === 1 ? " is" : "s are") + " working" : "No agent is mid-stage"}, and ${s.needs_you ? s.needs_you + (s.needs_you === 1 ? " item needs" : " items need") : "nothing needs"} you. Ask me anything, or say “brief me”.` : "Connecting to the workforce…";
    say("jarvis", hello);
    const daily = $("daily-brief");
    daily.checked = localStorage.getItem("jarvis.dailyBrief") === "on";
    daily.addEventListener("change", () => localStorage.setItem("jarvis.dailyBrief", daily.checked ? "on" : "off"));
    const today = new Date().toISOString().slice(0, 10);
    if (daily.checked && localStorage.getItem("jarvis.briefedOn") !== today) {
      localStorage.setItem("jarvis.briefedOn", today);
      setTimeout(() => ask("brief me"), 1500);
    }
  })();
})();
