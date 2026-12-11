"use strict";
// Administrator control centre. The token lives only in this closure.
(() => {
  let token = "";
  let view = null;
  let pending = null;
  let signedIn = false;
  const $ = (id) => document.getElementById(id);
  const FUNCTIONS = ["build", "improve", "verify"];

  function el(tag, text, cls) {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = text;
    if (cls) e.className = cls;
    return e;
  }
  function usd(v) {
    if (v === null || v === undefined) return el("span", "unknown", "unknown-value");
    return el("span", "$" + Number(v).toFixed(Math.abs(v) < 1 ? 4 : 2));
  }
  function usdText(v) { return v === null || v === undefined ? "unknown" : "$" + Number(v).toFixed(2); }
  function when(ts) { return ts ? new Date(ts * 1000).toISOString().replace("T", " ").slice(0, 16) : "—"; }
  function pill(label, level) { return el("span", label, "pill " + level); }
  function cell(row, content, cls) {
    const td = el("td", null, cls);
    if (content instanceof Node) td.append(content); else td.textContent = content ?? "—";
    row.append(td);
    return td;
  }
  function empty(tbody, cols, text) {
    const tr = el("tr"); const td = el("td", text, "empty"); td.colSpan = cols; tr.append(td); tbody.append(tr);
  }

  async function api(path, body) {
    const opts = {cache: "no-store", credentials: "same-origin",
                  headers: token ? {"X-Admin-Token": token} : {}};
    if (body) {
      opts.method = "POST";
      opts.headers["Content-Type"] = "application/json";
      opts.headers["X-Requested-With"] = "ledgerslab-admin";
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(path, opts);
    const data = await r.json().catch(() => ({error: "unreadable response"}));
    if (!r.ok) throw Object.assign(new Error(data.error || ("HTTP " + r.status)), {status: r.status});
    return data;
  }

  // ---- confirmation dialog: every change needs a reason; resumes need RESUME
  function confirmChange(title, text, change, resuming) {
    pending = {change, resuming};
    $("confirm-title").textContent = title;
    $("confirm-text").textContent = text;
    $("reason").value = "";
    $("resume").value = "";
    $("resume-box").hidden = !resuming;
    $("confirm-error").hidden = true;
    $("confirm").showModal();
    $("reason").focus();
  }
  $("confirm-cancel").addEventListener("click", () => $("confirm").close());
  $("confirm-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!pending) return;
    const reason = $("reason").value.trim();
    const err = $("confirm-error");
    if (!reason) { err.textContent = "A reason is required."; err.hidden = false; return; }
    const change = Object.assign({}, pending.change);
    if (pending.resuming) {
      if ($("resume").value !== "RESUME") { err.textContent = "Type RESUME to authorise."; err.hidden = false; return; }
      change.confirm = "RESUME";
    }
    $("confirm-ok").disabled = true;
    try {
      const result = await api("/api/control/change", {change, reason, expected_version: view.control.version});
      $("confirm").close();
      pending = null;
      if (result.publication && result.publication.status === "failed") {
        showError("Saved locally as version " + result.version + ", but publication to hosted runners FAILED. Hosted runs keep the previous state until it is published.");
      }
      await refresh();
    } catch (e) {
      err.textContent = e.message; err.hidden = false;
    } finally {
      $("confirm-ok").disabled = false;
    }
  });
  function showError(text) { const b = $("load-error"); b.textContent = text; b.hidden = !text; }

  // ---- rendering
  function render() {
    const s = view.control.state;
    const status = view.status;
    $("status").className = "status " + status.level;
    $("status-label").textContent = status.label;
    $("version").textContent = view.control.version ? "Control v" + view.control.version : "Control state unverifiable";
    const pub = view.publication;
    const pubEl = $("publication");
    pubEl.className = "meta " + (pub.status === "confirmed" && pub.version === view.control.version ? "ok"
      : pub.status === "not configured" ? "" : "bad");
    pubEl.textContent = pub.status === "not configured" ? "Hosted runners: publication not configured"
      : pub.status === "confirmed" ? (pub.version === view.control.version ? "Hosted runners: v" + pub.version + " confirmed" : "Hosted runners: v" + pub.version + " (behind)")
      : "Hosted runners: publication " + pub.status;
    $("observed").textContent = "Updated " + new Date(view.observed_at * 1000).toLocaleTimeString();
    if (!s) { showError("Control state cannot be verified. The runtime fails closed until it can."); return; }

    $("kill-card").classList.toggle("on", s.master_stop);
    $("kill").textContent = s.master_stop ? "RESUME DEVELOPMENT…" : "STOP ALL DEVELOPMENT";
    $("kill-text").textContent = s.master_stop
      ? "ON. No new work is dispatched and no model requests are made in any project."
      : "Stops all autonomous development across every project. Queued work is held; running work is released at its next model request. Existing commits and PRs are preserved.";
    $("llm-card").classList.toggle("on", s.llm_stop);
    $("llm").textContent = s.llm_stop ? "Re-enable LLMs…" : "Disable all LLMs";
    $("llm").className = s.llm_stop ? "" : "danger";
    $("llm-text").textContent = s.llm_stop ? "OFF. Every model request is refused." : "Disable every model request and all paid inference.";
    const open = view.cancellations.filter((c) => !c.acknowledged_at).length;
    $("cancel-open").textContent = open;
    $("cancel-done").textContent = view.cancellations.length - open;

    renderSpend(s);
    renderModels(s);
    renderProjects(s);
    renderAgents(s);
    renderForms(s);
    renderLogs();
  }

  function renderSpend(s) {
    const L = view.ledger;
    $("ledger-status").textContent = L.status === "connected" ? "connected" : "unavailable (figures unknown, not zero)";
    const tiles = $("windows"); tiles.replaceChildren();
    for (const w of ["hour", "day", "week", "month"]) {
      const t = el("article", null, "tile");
      t.append(el("p", "This " + w));
      const m = L.windows && L.windows[w];
      t.append(el("strong", m ? usdText(m.committed_usd) : "unknown"));
      const dl = el("dl");
      for (const [k, label] of [["actual_usd", "Actual"], ["estimated_usd", "Estimated"], ["reserved_usd", "Reserved"]]) {
        dl.append(el("dt", label)); const dd = el("dd"); dd.append(usd(m ? m[k] : null)); dl.append(dd);
      }
      dl.append(el("dt", "Calls")); dl.append(el("dd", m ? String(m.calls) : "unknown"));
      if (m && m.unpriced_calls) { dl.append(el("dt", "Unpriced calls")); dl.append(el("dd", String(m.unpriced_calls))); }
      t.append(dl); tiles.append(t);
    }
    const chart = $("hourly"); chart.replaceChildren();
    const table = $("hourly-table"); table.replaceChildren();
    const hours = L.hourly || [];
    if (!hours.length) { chart.append(el("p", "No ledger data", "empty")); }
    const max = Math.max(0.0001, ...hours.map((h) => h.committed_usd));
    for (const h of hours) {
      const b = el("div", null, "b" + (h.committed_usd ? "" : " zero"));
      b.style.height = Math.max(1, (h.committed_usd / max) * 100) + "%";
      b.title = when(h.start) + " UTC · " + usdText(h.committed_usd) + " (" + h.calls + " calls)";
      chart.append(b);
      const tr = el("tr"); cell(tr, when(h.start)); cell(tr, usdText(h.committed_usd)); table.append(tr);
    }
    if (hours.length) {
      const axis = el("div", null, "axis"); axis.append(el("span", "48 h ago"), el("span", "max " + usdText(max)), el("span", "now"));
      chart.after(axis);
      const old = chart.parentElement.querySelectorAll(".axis"); if (old.length > 1) old[0].remove();
    }
    const box = $("budgets"); box.replaceChildren();
    if (!Object.keys(s.budgets).length) box.append(el("p", "No budgets configured. Provider limits still apply.", "empty"));
    const usage = new Map((L.budgets || []).map((b) => [b.scope + "|" + b.window, b]));
    for (const [scope, windows] of Object.entries(s.budgets)) {
      for (const [w, limit] of Object.entries(windows)) {
        const u = usage.get(scope + "|" + w);
        const frac = u && limit ? u.committed_usd / limit : null;
        const level = frac === null ? "" : frac >= 1 ? "critical" : frac >= Math.max(...s.alerts.thresholds, 0.8) ? "warning" : "";
        const row = el("div", null, "budget " + level);
        const label = el("div", null, "label");
        label.append(el("span", scope + " · " + w),
          el("span", (u ? usdText(u.committed_usd) : "unknown") + " of " + usdText(limit) + (u ? " · " + usdText(u.remaining_usd) + " left" : "")));
        const track = el("div", null, "track");
        const fill = el("div", null, "fill"); fill.style.width = Math.min(100, (frac || 0) * 100) + "%";
        track.append(fill);
        for (const t of s.alerts.thresholds) { const tick = el("span", null, "tick"); tick.style.left = (t * 100) + "%"; track.append(tick); }
        row.append(label, track); box.append(row);
      }
    }
  }

  function renderModels(s) {
    const body = $("models"); body.replaceChildren();
    const stats = new Map(((view.ledger && view.ledger.models) || []).map((m) => [m.model, m]));
    const ids = Array.from(new Set([...Object.keys(s.models), ...stats.keys()])).sort();
    if (!ids.length) empty(body, 8, "No models registered. Unregistered models are " + (s.unlisted_models === "allow" ? "allowed" : "refused") + ".");
    for (const id of ids) {
      const spec = s.models[id];
      const m = stats.get(id);
      const tr = el("tr");
      cell(tr, el("code", id));
      const toggle = el("button", spec ? (spec.enabled ? "Enabled" : "Disabled") : "Unregistered", spec && spec.enabled ? "" : "danger");
      toggle.type = "button";
      toggle.addEventListener("click", () => {
        if (!spec) return confirmChange("Register " + id, "Registers the model, disabled.", {model: id, enabled: false}, false);
        const on = !spec.enabled;
        confirmChange((on ? "Enable " : "Disable ") + id, on ? "Requests may use this model again." : "All requests to this model are refused immediately.", {model: id, enabled: on}, on);
      });
      cell(tr, toggle);
      const fns = el("div", null, "fns");
      for (const f of FUNCTIONS) {
        const l = el("label"); const c = el("input"); c.type = "checkbox"; c.checked = !!spec && spec.functions.includes(f); c.disabled = !spec;
        c.addEventListener("change", () => {
          const next = FUNCTIONS.filter((x) => (x === f ? c.checked : spec.functions.includes(x)));
          confirmChange("Assign functions for " + id, "Functions: " + (next.join(", ") || "none"), {model: id, functions: next}, false);
        });
        l.append(c, document.createTextNode(f)); fns.append(l);
      }
      cell(tr, fns);
      const fb = el("input"); fb.value = spec ? spec.fallbacks.join(", ") : ""; fb.disabled = !spec; fb.setAttribute("aria-label", "Fallbacks for " + id);
      fb.addEventListener("change", () => {
        const list = fb.value.split(",").map((x) => x.trim()).filter(Boolean);
        confirmChange("Set fallbacks for " + id, "Approved fallbacks: " + (list.join(", ") || "none"), {model: id, fallbacks: list}, false);
      });
      cell(tr, fb);
      cell(tr, usd(m ? m.committed_usd : null), "num");
      cell(tr, m ? String(m.calls) : "—", "num");
      cell(tr, m && m.error_rate !== null ? (m.error_rate * 100).toFixed(1) + "%" : "—", "num");
      cell(tr, m && m.p50_seconds !== null ? m.p50_seconds.toFixed(1) : "—", "num");
      body.append(tr);
    }
    $("unlisted").checked = s.unlisted_models === "allow";
  }

  function renderProjects(s) {
    const body = $("projects"); body.replaceChildren();
    const spend = new Map(((view.ledger && view.ledger.projects) || []).map((p) => [p.project, p]));
    const names = Array.from(new Set([...view.projects, ...Object.keys(s.projects)])).sort();
    for (const name of names) {
      const paused = !!(s.projects[name] && s.projects[name].paused);
      const tr = el("tr");
      cell(tr, name);
      cell(tr, s.master_stop ? pill("stopped (master)", "critical") : paused ? pill("paused", "warning") : pill("running", "good"));
      cell(tr, usd(spend.has(name) ? spend.get(name).committed_usd : null), "num");
      const b = el("button", paused ? "Resume…" : "Pause", paused ? "" : "danger"); b.type = "button";
      b.addEventListener("click", () => confirmChange((paused ? "Resume " : "Pause ") + name,
        paused ? "Agents may pick up this project’s work again." : "No new work is dispatched for " + name + "; running work is released at its next model request.",
        {project: name, paused: !paused}, paused));
      cell(tr, b);
      body.append(tr);
    }
  }

  function renderAgents(s) {
    const body = $("agents"); body.replaceChildren();
    const agents = (view.ledger && view.ledger.agents) || [];
    if (!agents.length) empty(body, 7, view.ledger.status === "connected" ? "No agent runs recorded yet." : "Runtime ledger unavailable: agent state unknown.");
    const levels = {active: "good", idle: "", paused: "warning", blocked: "critical"};
    for (const a of agents) {
      const paused = !!(s.agents[a.agent] && s.agents[a.agent].paused);
      const tr = el("tr");
      cell(tr, el("code", a.agent));
      cell(tr, pill(a.status, levels[a.status] || ""));
      cell(tr, a.function || "—");
      cell(tr, a.model ? el("code", a.model) : "—");
      cell(tr, a.task ? el("code", a.task) : "—");
      cell(tr, usd(a.week ? a.week.committed_usd : null), "num");
      const b = el("button", paused ? "Resume…" : "Pause", paused ? "" : "danger"); b.type = "button";
      b.addEventListener("click", () => confirmChange((paused ? "Resume " : "Pause ") + a.agent, "", {agent: a.agent, paused: !paused}, paused));
      cell(tr, b);
      body.append(tr);
    }
  }

  function renderForms(s) {
    if (document.activeElement && document.activeElement.closest("#limits-form")) return;
    $("l-task").value = s.limits.per_task_usd ?? "";
    $("l-request").value = s.limits.per_request_usd ?? "";
    $("a-thresholds").value = s.alerts.thresholds.join(", ");
    $("a-hard").checked = s.alerts.hard_stop;
  }

  function renderLogs() {
    const alerts = $("alerts"); alerts.replaceChildren();
    if (!view.alerts.length) alerts.append(el("li", "No budget alerts.", "empty"));
    for (const a of view.alerts) {
      const li = el("li", `${a.scope} ${a.window}: ${Math.round(a.threshold * 100)}% reached (${usdText(a.spent_usd)} of ${usdText(a.limit_usd)})`);
      li.append(el("small", when(a.ts) + " UTC")); alerts.append(li);
    }
    const canc = $("cancellations"); canc.replaceChildren();
    if (!view.cancellations.length) canc.append(el("li", "No cancellation requests.", "empty"));
    for (const c of view.cancellations) {
      const li = el("li", c.scope + (c.acknowledged_at ? " — acknowledged" : " — outstanding"));
      li.append(el("small", when(c.ts) + " UTC · " + c.reason + (c.acknowledged_by ? " · by " + c.acknowledged_by : "")));
      canc.append(li);
    }
    const hist = $("history"); hist.replaceChildren();
    for (const h of view.history) {
      const tr = el("tr");
      cell(tr, String(h.version), "num"); cell(tr, when(h.ts)); cell(tr, h.actor);
      cell(tr, el("code", JSON.stringify(h.change))); cell(tr, h.reason);
      hist.append(tr);
    }
  }

  // ---- actions
  $("kill").addEventListener("click", () => {
    const on = !view.control.state.master_stop;
    confirmChange(on ? "Stop ALL development" : "Resume development",
      on ? "Every project stops: no dispatch, no model requests. Work already pushed is kept." : "Autonomous development resumes in every unpaused project.",
      {master_stop: on}, !on);
  });
  $("llm").addEventListener("click", () => {
    const off = !view.control.state.llm_stop;
    confirmChange(off ? "Disable all LLMs" : "Re-enable LLMs", off ? "All model requests are refused." : "Enabled models may be called again.", {llm_stop: off}, !off);
  });
  $("add-model").addEventListener("submit", (e) => {
    e.preventDefault();
    const id = $("new-model").value.trim();
    confirmChange("Register " + id, "Registered disabled; enable it separately.", {model: id, enabled: false}, false);
  });
  $("unlisted").addEventListener("change", (e) => {
    const allow = e.target.checked;
    e.target.checked = !allow;
    confirmChange(allow ? "Allow unregistered models" : "Refuse unregistered models",
      allow ? "Any model not in the registry may be called. Not recommended." : "Only registered, enabled models may be called.",
      {unlisted_models: allow ? "allow" : "deny"}, allow);
  });
  $("pause-agent").addEventListener("submit", (e) => {
    e.preventDefault();
    const id = $("agent-id").value.trim();
    confirmChange("Pause " + id, "This agent will not claim work or make model requests.", {agent: id, paused: true}, false);
  });
  function num(id) { const v = $(id).value.trim(); return v === "" ? null : Number(v); }
  $("budget-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const kind = $("b-kind").value; const name = $("b-name").value.trim();
    const scope = kind === "overall" ? "overall" : kind + ":" + name;
    const windows = {hour: num("b-hour"), day: num("b-day"), week: num("b-week"), month: num("b-month")};
    confirmChange("Set budget " + scope, Object.entries(windows).map(([k, v]) => k + ": " + (v === null ? "none" : "$" + v)).join(" · "),
      {budget: scope, windows}, false);
  });
  $("limits-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const thresholds = $("a-thresholds").value.split(",").map((x) => Number(x.trim())).filter((x) => x > 0);
    const s = view.control.state;
    const limits = {per_task_usd: num("l-task"), per_request_usd: num("l-request")};
    const alerts = {thresholds, hard_stop: $("a-hard").checked};
    if (JSON.stringify(limits) !== JSON.stringify(s.limits)) {
      confirmChange("Set spending limits", `Per task: ${usdText(limits.per_task_usd)} · per request: ${usdText(limits.per_request_usd)}`, {limits}, false);
    } else {
      const loosening = s.alerts.hard_stop && !alerts.hard_stop;
      confirmChange("Set alerts", `Thresholds ${thresholds.join(", ")} · hard stop ${alerts.hard_stop ? "on" : "off"}`, {alerts}, loosening);
    }
  });

  async function refresh() {
    try {
      view = await api("/api/control");
      showError("");
      render();
    } catch (e) {
      if (e.status === 401 || e.status === 429 || e.status === 503) { lock(e.message); return; }
      showError("Control centre data unavailable: " + e.message);
    }
  }
  function lock(message) {
    token = ""; view = null;
    $("app").hidden = true; $("login").hidden = false;
    const err = $("login-error"); err.textContent = message || ""; err.hidden = !message;
    $("status").className = "status unknown"; $("status-label").textContent = "Locked";
  }
  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    token = $("token").value; $("token").value = "";
    try {
      view = await api("/api/control");
      $("login").hidden = true; $("app").hidden = false;
      render();
    } catch (err) { lock(err.message); }
  });
  // Hosted mode: a signed-in session unlocks the controls without the token.
  (async () => {
    try {
      view = await api("/api/control");
      token = token || "";
      $("login").hidden = true; $("app").hidden = false;
      signedIn = true;
      render();
    } catch (err) { /* not signed in: use the token form */ }
  })();
  setInterval(() => { if ((token || signedIn) && !$("confirm").open) refresh(); }, 10000);
})();
