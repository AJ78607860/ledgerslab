"use strict";

const byId = id => document.getElementById(id);
const text = (value, fallback = "Unknown") => value == null || value === "" ? fallback : String(value);
const integer = value => value == null ? "Unknown" : new Intl.NumberFormat().format(value);
const money = value => value == null ? "Unknown" : new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 6
}).format(value);
const localTime = value => {
  if (value == null) return "Unknown";
  const time = new Date(typeof value === "number" ? value * 1000 : value);
  return Number.isNaN(time.valueOf()) ? "Unknown" : time.toLocaleString([], {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"
  });
};
const seconds = value => {
  if (value == null) return "Unknown";
  if (value < 60) return `${Number(value.toFixed(2))} s`;
  if (value < 3600) return `${Math.round(value / 60)} min`;
  if (value < 86400) return `${(value / 3600).toFixed(1)} h`;
  return `${(value / 86400).toFixed(1)} d`;
};

function elem(tag, label, className) {
  const element = document.createElement(tag);
  if (label != null) element.textContent = label;
  if (className) element.className = className;
  return element;
}

function badge(label) {
  const name = text(label);
  return elem("span", name, `badge ${name.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`);
}

function evidenceLink(label, href) {
  const anchor = elem("a", label, "link");
  if (typeof href === "string" && href.startsWith("https://github.com/")) {
    anchor.href = href;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
  }
  return anchor;
}

function emptyRow(columns, message) {
  const row = elem("tr");
  const cell = elem("td", message, "empty");
  cell.colSpan = columns;
  row.append(cell);
  return row;
}

function rowWith(...children) {
  const row = elem("tr");
  for (const child of children) {
    const cell = elem("td");
    cell.append(child);
    row.append(cell);
  }
  return row;
}

let data = null;
let projectName = "";
let selected = null;
let detailRequest = 0;
let limit = 8;
let timer = null;
let refreshing = false;
const statuses = ["queued", "running", "in progress", "blocked", "failed", "in review",
  "awaiting CI", "awaiting approval", "merged", "open", "closed"];
for (const status of statuses) {
  const option = elem("option", status[0].toUpperCase() + status.slice(1));
  option.value = status;
  byId("status").append(option);
}

function viewProjects() {
  return data.projects.filter(project => !projectName || project.name === projectName);
}

function visibleTasks() {
  const term = byId("search").value.trim().toLowerCase();
  const status = byId("status").value;
  return viewProjects().flatMap(project => project.tasks.map(task => ({...task, project: project.name})))
    .sort((a, b) => Number(Boolean(b.focus)) - Number(Boolean(a.focus)))
    .filter(task => (!status || task.status === status) && (!term ||
      `#${task.number} ${task.title} ${task.project} ${task.assignees.join(" ")}`.toLowerCase()
        .includes(term)));
}

function projectFilter(label, value, status) {
  const button = elem("button", label, "project-filter");
  button.type = "button";
  button.setAttribute("aria-pressed", String(projectName === value));
  if (status) {
    button.append(elem("span", "", `source-dot ${status}`));
    button.title = status;
  }
  button.addEventListener("click", () => {
    projectName = value;
    limit = 8;
    render();
    const first = visibleTasks()[0];
    if (first && (selected?.project !== first.project || selected?.number !== first.number)) {
      selectTask(first.project, first.number);
    } else if (!first) {
      selected = null;
      detailRequest++;
      byId("detail-title").textContent = "Task details";
      byId("detail-content").replaceChildren(elem("p", "No issues to inspect in this view.", "empty-detail"));
    }
  });
  return button;
}

function taskRow(task) {
  const taskButton = elem("button", "", "issue");
  taskButton.type = "button";
  taskButton.append(elem("span", `#${task.number}`, "issue-id"), task.title,
    elem("small", task.project));
  const blockers = Array.isArray(task.blockers) ? task.blockers : [];
  if (blockers.length) {
    const more = blockers.length > 1 ? ` +${blockers.length - 1} more` : "";
    const note = elem("small", `Blocked: ${text(blockers[0])}${more}`, "issue-blockers");
    note.title = blockers.map(item => text(item)).join("\n");
    taskButton.append(note);
  }
  taskButton.addEventListener("click", () => selectTask(task.project, task.number, true));
  const dependencies = elem("span");
  for (const dep of task.dependencies) {
    const target = data.projects.find(project => project.name === task.project)?.tasks
      .find(dependency => dependency.number === dep);
    if (target) {
      const button = elem("button", `↳ #${dep}`, "dep");
      button.type = "button";
      button.title = `${target.title} · ${target.status}`;
      button.addEventListener("click", () => selectTask(task.project, dep, true));
      dependencies.append(button);
    } else {
      const link = evidenceLink(`↳ #${dep}`, task.url.replace(/\d+$/, dep));
      link.classList.add("dep");
      link.title = "Dependency status unavailable";
      dependencies.append(link);
    }
  }
  if (!task.dependencies.length) dependencies.append(elem("span", "—", "meta"));
  const pr = task.prs[0];
  const pull = pr ? evidenceLink(`#${pr.number}`, pr.url) : elem("span", "—", "meta");
  const row = rowWith(taskButton, badge(task.status), dependencies, pull);
  if (task.project === selected?.project && task.number === selected?.number) {
    row.classList.add("active");
    taskButton.setAttribute("aria-current", "true");
  }
  return row;
}

function renderTasks() {
  const tasks = visibleTasks();
  const projects = viewProjects();
  const source = projects[0]?.status;
  const message = source === "not authorised" ? "Repository access has not been authorised."
    : projects.every(project => project.status === "unavailable") ?
      "GitHub data is unavailable for the selected projects." : "No issues match these filters.";
  byId("task-count").textContent = `${integer(tasks.length)} observed issues`;
  byId("projects").replaceChildren(projectFilter("All projects", ""),
    ...data.projects.map(project => projectFilter(project.name, project.name, project.status)));
  byId("tasks").replaceChildren(...(tasks.length ? tasks.slice(0, limit).map(taskRow) : [emptyRow(4, message)]));
  const lastGitHub = projectName ? projects[0]?.fetched_at : null;
  byId("range").textContent = tasks.length ? `Showing ${Math.min(limit, tasks.length)} of ${tasks.length}${lastGitHub ?
    ` · GitHub ${source === "stale" ? "stale since" : "refreshed"} ${localTime(lastGitHub)}` : ""}` : "";
  byId("more").hidden = tasks.length <= limit;
}

function uniqueAgents(projects) {
  const runs = projects.flatMap(project => project.workers.map(run => ({...run, project: project.name})));
  const groups = new Map();
  for (const run of runs) {
    const key = `${run.project}/${run.agent_id}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(run);
  }
  return [...groups.values()].map(group => {
    const latest = group.sort((a, b) => b.started_at - a.started_at)[0];
    return {...latest, runs: group.length,
      completed: group.filter(run => run.outcome === "pass" || run.outcome === "finished").length};
  });
}

function renderAgents(projects, agents) {
  const rows = agents.map(agent => {
    const [project] = projects.filter(item => item.name === agent.project);
    const task = project.tasks.find(item => item.key === agent.task);
    const identity = elem("span", text(agent.agent_id), "mono");
    identity.append(elem("small", [agent.project, agent.runner].filter(Boolean).join(" · ")));
    const model = elem("span", agent.response_models.length ? agent.response_models.join(", ") : "Exact response model unknown", "mono");
    model.append(elem("small", `${text(agent.provider)} · requested ${text(agent.model)}`));
    const work = task ? evidenceLink(`#${task.number}`, task.url) : elem("span", text(agent.task), "mono");
    const pr = task?.prs[0];
    const context = elem("span");
    context.append(work);
    if (pr) context.append(elem("small", pr.branch), evidenceLink(`PR #${pr.number}`, pr.url));
    const execution = elem("span", seconds(agent.active_seconds));
    execution.append(elem("small", `${agent.completed}/${agent.runs} stages completed`));
    return rowWith(identity, badge(agent.availability), text(agent.function), model, context, execution,
      localTime(agent.heartbeat_at));
  });
  byId("workers").replaceChildren(...(rows.length ? rows : [emptyRow(7,
    "No scoped heartbeat records. Agent availability and exact live models are unknown.")]));
}

function coverage(projects, field) {
  const records = projects.map(project => project.metrics?.usage[field]).filter(Boolean);
  const reported = records.reduce((total, record) => total + record.reported, 0);
  return {
    reported,
    total: records.reduce((total, record) => total + record.total, 0),
    value: reported ? records.reduce((total, record) => total + (record.value ?? 0), 0) : null,
  };
}

function observed(value) {
  return value == null ? "—" : integer(value);
}

function renderOverview(projects, agents) {
  const connected = projects.some(project => ["connected", "stale"].includes(project.status));
  const tasks = projects.flatMap(project => project.tasks);
  byId("stat-tasks").textContent = observed(connected ?
    tasks.filter(task => !["merged", "closed"].includes(task.status)).length : null);
  byId("stat-tasks-note").textContent = connected ? "Open across observed projects" : "GitHub coverage unknown";
  byId("stat-agents").textContent = observed(agents.length ?
    agents.filter(agent => agent.availability === "busy").length : null);
  byId("stat-agents-note").textContent = agents.length ? "Heartbeats within the last 90 seconds" : "Live availability unknown";
  const reviews = new Set(tasks.flatMap(task => task.prs.filter(pr => pr.state === "open" && !pr.draft)
    .map(pr => pr.url)));
  byId("stat-reviews").textContent = observed(connected ? reviews.size : null);
  byId("stat-reviews-note").textContent = "Linked, open PRs excluding drafts";
  const cost = coverage(projects, "cost");
  byId("stat-cost").textContent = cost.value == null ? "—" : money(cost.value);
  byId("stat-cost-note").textContent = cost.reported
    ? `Estimated USD · ${cost.reported}/${cost.total} calls priced` : "Recorded cost unknown";
}

function renderMetrics(projects) {
  const input = coverage(projects, "input");
  const output = coverage(projects, "output");
  const cached = coverage(projects, "cached");
  const reasoning = coverage(projects, "reasoning");
  const spend = coverage(projects, "cost");
  const metrics = projects.map(p => p.metrics).filter(Boolean);
  const latency = metrics.length === 1 ? metrics[0] : null;
  const completed = metrics.reduce((total, m) => total + m.time_to_merge_samples, 0);
  const mergeTimeTotal = metrics.reduce((total, m) =>
    total + (m.time_to_merge_seconds ?? 0) * m.time_to_merge_samples, 0);
  const count = key => metrics.reduce((total, metric) => total + metric[key], 0);
  const cards = [
    ["Input tokens", integer(input.value), `${input.reported}/${input.total} calls reported`],
    ["Output tokens", integer(output.value), `${output.reported}/${output.total} calls reported`],
    ["Estimated spend", money(spend.value), `${spend.reported}/${spend.total} calls priced (USD)`],
    ["Time to merge", seconds(completed ? mergeTimeTotal / completed : null), `Average from PR opening · ${completed} merged PRs`],
    ["Invocation latency", latency?.latency_samples ? [50, 95, 99].map(p => seconds(latency.latency[String(p)])).join(" / ") : "Unknown",
      latency ? `p50 / p95 / p99 · ${latency.latency_samples} calls timed` : "Select a single project for percentiles"],
    ["Invocation errors", count("outcome_samples") ? `${count("error_calls")}/${count("outcome_samples")}` : "Unknown",
      "Errors per call with a recorded outcome"],
  ];
  byId("metrics").replaceChildren(...cards.map(([label, value, note]) => {
    const card = elem("article", "", "panel metric-card");
    card.append(elem("h3", label), elem("p", value, "metric-value"), elem("small", note));
    return card;
  }));
  const foot = byId("coverage");
  foot.replaceChildren(
    elem("p", `Cached input: ${integer(cached.value)} (${cached.reported}/${cached.total} reported) · Reasoning output: ${integer(reasoning.value)} (${reasoning.reported}/${reasoning.total} reported). Subsets are not added again to totals.`),
    elem("p", `Ledger: ${data.ledger.status} · Application total budget: ${money(data.ledger.total_budget_usd)} · Legacy unscoped calls excluded: ${integer(data.ledger.unscoped_calls)}. Covers up to ${integer(data.ledger.sample_limit)} recent settled calls.`),
    elem("p", "Deployment, first-pass acceptance, accepted-task cost and defect-rate coverage are unavailable.")
  );
  for (const project of projects) {
    if (project.historical_usage) {
      const history = project.historical_usage;
      const line = elem("p");
      line.append(elem("strong", `${project.name} historical pilot`),
        ` · ${integer(history.calls)} cumulative calls · ${integer(history.input_tokens)} input / ${integer(history.output_tokens)} output · ${money(history.estimated_usd)} estimated · requested ${text(history.model)} · ${text(history.outcome)} · job duration ${seconds(history.duration_seconds)}. `,
        evidenceLink("GitHub run evidence", history.url));
      foot.append(line);
    }
  }
  const history = projects.flatMap(project => (project.metrics?.days ?? []).map(day => ({...day, project: project.name})));
  if (history.length) {
    const table = elem("table", "", "history-table");
    const head = elem("thead");
    const header = elem("tr");
    for (const label of ["UTC day", "Project", "Calls", "Reported input", "Reported output", "Estimated USD"]) {
      const cell = elem("th", label);
      cell.scope = "col";
      header.append(cell);
    }
    head.append(header);
    const body = elem("tbody");
    body.append(...history.sort((a, b) => b.date.localeCompare(a.date)).map(day =>
      rowWith(day.date, day.project, integer(day.invocations), integer(day.usage.input.value),
        integer(day.usage.output.value), money(day.usage.cost.value))));
    table.append(head, body);
    const scroll = elem("div", "", "table-scroll");
    scroll.append(table);
    const trend = elem("details");
    trend.append(elem("summary", "Daily usage history"), scroll);
    foot.append(trend);
  }
}

function renderTimeline(projects) {
  const tasks = projects.flatMap(project => project.tasks);
  const keyed = new Map(tasks.map(task => [task.key, task]));
  const events = data.events.filter(event => keyed.has(event.key));
  for (const task of tasks) {
    if (task.updated_at) events.push({ts: Date.parse(task.updated_at) / 1000, key: task.key,
      actor: "GitHub", action: "issue updated"});
  }
  const rows = events.sort((a, b) => b.ts - a.ts).slice(0, 15).map(event => {
    const task = keyed.get(event.key);
    const entry = elem("li");
    const label = elem("span");
    label.append(evidenceLink(`#${task.number}`, task.url),
      ` · ${event.action.replace(/_/g, " ")} · ${event.actor}`);
    entry.append(elem("time", localTime(event.ts)), label);
    return entry;
  });
  byId("timeline").replaceChildren(...(rows.length ? rows : [elem("li", "No observed events.", "empty")]));
}

function render() {
  const projects = viewProjects();
  const agents = uniqueAgents(projects);
  const connected = data.projects.filter(project => project.status === "connected").length;
  const stale = data.projects.filter(project => project.status === "stale").length;
  byId("github-source").textContent = `${connected} connected${stale ? ` · ${stale} stale` : ""}`;
  byId("github-signal").className = `source-dot ${connected ? "connected" : stale ? "stale" : ""}`;
  byId("ledger-source").textContent = data.ledger.status === "connected" ? "Connected" : "Telemetry unavailable";
  byId("ledger-signal").className = `source-dot ${data.ledger.status}`;
  byId("refresh-label").textContent = `Observed ${localTime(data.observed_at)}`;
  renderOverview(projects, agents);
  renderTasks();
  renderAgents(projects, agents);
  renderMetrics(projects);
  renderTimeline(projects);
}

function detailSection(container, label, children) {
  const section = elem("section");
  section.append(elem("h4", label), ...children);
  container.append(section);
}

function listItems(items, fallback) {
  if (!items.length) return elem("p", fallback, "detail-meta");
  const list = elem("ul");
  for (const item of items) {
    const entry = elem("li");
    entry.append(item);
    list.append(entry);
  }
  return list;
}

function stageHistory(runs) {
  const ordered = [...runs].sort((a, b) => (a.started_at ?? 0) - (b.started_at ?? 0));
  if (!ordered.length) return elem("p", "No runtime stages recorded for this issue.", "detail-meta");
  const attempts = new Map();
  // Unobserved values are shown as "Unknown" but never grouped or counted:
  // two runs with unknown vendors are not "the same vendor" (QA on #209).
  const agentsByVendor = new Map();
  const identity = value => {
    const id = typeof value === "string" ? value.trim() : "";
    return id.toLowerCase() === "unknown" ? "" : id;
  };
  for (const run of ordered) {
    const vendor = identity(run.vendor);
    const agent = identity(run.agent_id);
    if (!vendor || !agent) continue;
    if (!agentsByVendor.has(vendor)) agentsByVendor.set(vendor, new Set());
    agentsByVendor.get(vendor).add(agent);
  }
  const list = elem("ol", "", "stage-history");
  list.setAttribute("aria-label", `All ${ordered.length} observed execution stages`);
  for (const run of ordered) {
    const role = identity(run.function);
    const attempt = (attempts.get(role) || 0) + 1;
    if (role) attempts.set(role, attempt);
    const vendor = identity(run.vendor);
    const models = Array.isArray(run.response_models) && run.response_models.length ?
      run.response_models.map(model => text(model)).join(", ") : "Exact response model unknown";
    const notes = [];
    if (attempt > 1) notes.push(`retry: attempt ${attempt} of this role`);
    if (identity(run.agent_id) && agentsByVendor.get(vendor)?.size > 1) notes.push(`same-vendor workers: ${agentsByVendor.get(vendor).size} agents from ${vendor}`);
    const entry = elem("li");
    entry.append(
      `${text(role)} · agent ${text(identity(run.agent_id))} · vendor ${text(vendor)} · response models ${models}`,
      ` · configured model ${text(run.model)} · outcome ${text(run.outcome)}`,
      ` · started ${run.started_at == null ? "Unknown" : localTime(run.started_at)} · ${seconds(run.active_seconds)} active`,
      notes.length ? ` · ${notes.join(" · ")}` : "");
    list.append(entry);
  }
  return list;
}

function renderDetail(task) {
  const container = byId("detail-content");
  const summary = elem("p");
  summary.append(badge(task.status), " ", evidenceLink(`Issue #${task.number} ↗`, task.url));
  container.replaceChildren(summary, elem("p",
    `Ownership: ${task.assignees.length ? task.assignees.join(", ") : "Unassigned on GitHub"} · Runtime agent: ${text(task.worker)}`,
    "detail-meta"));
  if (task.dependencies.length) {
    detailSection(container, "Dependencies", [listItems(task.dependencies.map(number =>
      evidenceLink(`Issue #${number}`, task.url.replace(/\d+$/, number))), "")]);
  }
  detailSection(container, "Observed blockers", [
    listItems(task.blockers, task.evidence && task.evidence.reviews !== null ?
      "No blockers observed in available evidence." : "Unknown. GitHub or runtime gate evidence is incomplete."),
  ]);
  if (task.evidence) {
    const evidence = task.evidence;
    const pull = evidence.pull;
    const context = elem("p");
    context.append(evidenceLink(`PR #${pull.number} ↗`, pull.url), ` · ${text(pull.branch)}`);
    detailSection(container, "Pull request & review", [
      context, elem("p", `Head ${text(pull.head?.slice(0, 12))} · ${text(evidence.review_status)}`, "detail-meta"),
      elem("p", "Merge approval function: human maintainer", "detail-meta"),
      listItems((evidence.reviews ?? []).slice(-5).reverse().map(review =>
        `${text(review.reviewer)} · ${review.state.toLowerCase().replace(/_/g, " ")} · ${review.current_head ? "current head" : "other head"}`),
        evidence.reviews ? "No reviews observed." : "Reviews unavailable."),
    ]);
    detailSection(container, "Checks on current head", [
      listItems((evidence.checks ?? []).map(check => {
        const line = elem("span");
        line.append(check.name, " ", badge(check.conclusion || check.status));
        return line;
      }), evidence.checks ? "No check runs reported for this commit." : "Checks unavailable."),
    ]);
  }
  const counts = task.usage;
  const runs = task.runs;
  detailSection(container, "Task telemetry", [
    elem("p", `${integer(counts.input.value)} input · ${integer(counts.output.value)} output · ${money(counts.cost.value)} estimated USD`, "detail-meta"),
    elem("p", `${counts.cost.reported}/${counts.cost.total} recorded calls priced · ${runs.length} observed execution stages`, "detail-meta"),
    elem("p", `Time from runtime queue entry to first observed execution: ${seconds(task.before_first_run_seconds)}`, "detail-meta"),
    stageHistory(runs),
  ]);
  if (task.invocations.length) {
    const calls = elem("details");
    calls.append(elem("summary", "Recent invocations"));
    calls.append(listItems(task.invocations.slice(0, 25).map(call =>
      `${localTime(call.ts)} · ${call.provider} · response ${text(call.response_model)} · ${text(call.outcome)} · ${seconds(call.duration_seconds)} · ${integer(call.input_tokens)} in / ${integer(call.output_tokens)} out · ${money(call.cost_usd)} · pricing ${text(call.pricing_version)}`), ""));
    container.append(calls);
  }
  if (task.events.length) {
    detailSection(container, "Runtime history", [
      listItems(task.events.slice(0, 8).map(event => `${localTime(event.ts)} · ${event.actor} · ${event.action}`), ""),
    ]);
  }
}

async function selectTask(project, number, showOnMobile = false) {
  const request = ++detailRequest;
  selected = {project, number};
  renderTasks();
  const known = data.projects.find(item => item.name === project)?.tasks.find(task => task.number === number);
  byId("detail-title").textContent = known ? `#${number} ${known.title}` : `Issue #${number}`;
  const container = byId("detail-content");
  container.replaceChildren(elem("p", "Loading evidence…", "empty-detail"));
  if (showOnMobile && window.matchMedia("(max-width: 620px)").matches) byId("detail").scrollIntoView();
  const query = new URLSearchParams({project, number});
  try {
    const response = await fetch(`/api/task?${query}`, {cache: "no-store"});
    if (!response.ok) throw new Error("evidence unavailable");
    const task = await response.json();
    if (request === detailRequest) renderDetail(task);
  } catch {
    if (request === detailRequest) {
      container.replaceChildren(elem("p", "Task evidence unavailable. Select the issue again to retry.", "empty-detail"));
    }
  }
}

function renderStalled(stalled, message = "No stalled tasks observed") {
  const rows = stalled.map(task => {
    const row = elem("tr");
    const issue = elem("td");
    const key = /^([\w.-]+\/[\w.-]+)#(\d+)$/.exec(task.issue ?? "");
    if (key) issue.append(evidenceLink(task.issue, `https://github.com/${key[1]}/issues/${key[2]}`));
    else issue.textContent = text(task.issue, "unknown");
    row.append(issue, elem("td", text(task.agent, "unknown")),
      elem("td", task.last_heartbeat_at == null ? "unknown" : localTime(task.last_heartbeat_at)));
    return row;
  });
  if (!rows.length) {
    const row = elem("tr");
    const cell = elem("td", message, "empty");
    cell.colSpan = 3;
    row.append(cell);
    rows.push(row);
  }
  byId("stalled-tasks").replaceChildren(...rows);
}

function renderQueue(overview) {
  const {queued, in_progress: inProgress, last_agent_activity_at: activity} = overview?.queue ?? {};
  const blocked = overview?.tasks?.blocked;
  const isCount = value => Number.isInteger(value) && value >= 0;
  const count = value => integer(isCount(value) ? value : null);
  const hasWork = value => isCount(value) && value > 0;
  const state = hasWork(blocked) ? "Blocked" : hasWork(queued) || hasWork(inProgress) ? "Active"
    : queued === 0 && inProgress === 0 && blocked === 0 ? "Idle" : "Unknown";
  queueSummary.textContent = `Queue: ${state} · Queued: ${count(queued)} · In progress: ${count(inProgress)} · ` +
    `Blocked: ${count(blocked)} · Last observed agent activity: ${localTime(Number.isFinite(activity) ? activity : null)}`;
}

async function refreshStalled() {
  try {
    const response = await fetch("/api/overview", {cache: "no-store"});
    if (!response.ok) throw new Error("overview unavailable");
    renderStalled((await response.json()).stalled);
  } catch {
    renderStalled([], "Stalled task data unavailable");
  }
}

function cohortNotice(message) {
  const row = elem("tr");
  const cell = elem("td", message, "empty");
  cell.colSpan = 9;
  row.append(cell);
  return row;
}

function renderCohorts(cohorts) {
  const format = (value, formatter = String) => value == null ? "unknown" : formatter(value);
  const rows = cohorts.map(cohort => {
    const row = elem("tr");
    const cells = [
      format(cohort.agent), format(cohort.model), format(cohort.function),
      `${format(cohort.completed_runs, integer)} / ${format(cohort.runs, integer)}`,
      format(cohort.active_seconds, seconds), format(cohort.input_tokens, integer),
      format(cohort.output_tokens, integer), format(cohort.cost_usd, money),
      format(cohort.usage_reported_runs, integer),
    ];
    row.append(...cells.map(value => elem("td", value)));
    return row;
  });
  byId("cohort-rows").replaceChildren(...(rows.length ? rows : [cohortNotice("No cohorts observed.")]));
}

function renderProposals(proposals, message = "No proposals") {
  const rows = proposals.map(proposal => {
    const kind = text(proposal.kind);
    const issue = text(proposal.issue);
    const title = text(proposal.title, "Untitled proposal");
    const key = /^([\w.-]+\/[\w.-]+)#(\d+)$/.exec(issue);
    const url = key ? `https://github.com/${key[1]}/issues/${key[2]}` : null;
    const reason = proposal.reason && typeof proposal.reason === "object"
      ? `Agent: ${text(proposal.reason.agent)}; last heartbeat: ${localTime(proposal.reason.last_heartbeat_at)}`
      : text(proposal.reason);
    const copy = elem("button", "Copy as issue");
    copy.type = "button";
    const status = elem("span");
    status.setAttribute("role", "status");
    copy.addEventListener("click", async () => {
      status.textContent = "";
      try {
        await navigator.clipboard.writeText(`${title}\n\nKind: ${kind}\nSource issue: ${url ?? issue}\n\nReason: ${reason}`);
        status.textContent = " Copied to clipboard.";
      } catch {
        status.textContent = " Could not copy to clipboard.";
      }
    });
    const row = rowWith(kind, url ? evidenceLink(issue, url) : issue, title, reason, copy);
    copy.parentNode.append(status);
    return row;
  });
  byId("proposals").replaceChildren(...(rows.length ? rows : [emptyRow(5, message)]));
}

async function refreshCohorts() {
  try {
    const response = await fetch("/api/overview", {cache: "no-store"});
    if (!response.ok) throw new Error("overview unavailable");
    const overview = await response.json();
    renderQueue(overview);
    renderProposals(overview.proposals ?? []);
    renderCohorts(overview.cohorts);
  } catch {
    renderQueue();
    byId("cohort-rows").replaceChildren(cohortNotice("Cohort data unavailable."));
    renderProposals([], "Proposal data unavailable.");
  }
}

async function refresh(manual) {
  if (refreshing) return;
  refreshing = true;
  byId("refresh").disabled = true;
  const stalledRefresh = refreshStalled();
  const cohortsRefresh = refreshCohorts();
  try {
    const response = await fetch("/api/snapshot", {cache: "no-store"});
    if (!response.ok) throw new Error("snapshot unavailable");
    data = await response.json();
    render();
    byId("load-error").hidden = true;
    const initial = visibleTasks()[0];
    if (!selected && initial) selectTask(initial.project, initial.number);
    else if (manual && selected) selectTask(selected.project, selected.number);
  } catch {
    byId("load-error").hidden = false;
    byId("refresh-label").textContent = data ? `Stale · ${localTime(data.observed_at)}` : "Sources unavailable";
  } finally {
    await stalledRefresh;
    await cohortsRefresh;
    refreshing = false;
    byId("refresh").disabled = false;
    clearTimeout(timer);
    timer = setTimeout(() => refresh(false), Math.max(30, data?.refresh_seconds ?? 45) * 1000);
  }
}

const queueSummary = elem("small");
byId("stat-tasks-note").parentElement.append(queueSummary);
renderQueue();

byId("refresh").addEventListener("click", () => refresh(true));
byId("search").addEventListener("input", () => { if (data) { limit = 8; renderTasks(); } });
byId("status").addEventListener("change", () => { if (data) { limit = 8; renderTasks(); } });
byId("more").addEventListener("click", () => { limit += 12; renderTasks(); });
for (const link of document.querySelectorAll(".rail nav a")) {
  link.addEventListener("click", () => {
    for (const nav of document.querySelectorAll(".rail nav a")) nav.classList.toggle("selected", nav === link);
  });
}
refresh(false);
