"use strict";

const $ = (selector) => document.querySelector(selector);
const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g,
  ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch]);
const names = {
  overview: "Overview", sessions: "Sessions", tasks: "Tasks",
  schedules: "Schedules", activity: "Activity", config: "Configuration",
};
const icons = {
  overview: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  sessions: "M21 14a3 3 0 0 1-3 3H9l-6 4V6a3 3 0 0 1 3-3h12a3 3 0 0 1 3 3ZM8 8h8M8 12h5",
  tasks: "M4 4h16v16H4zM9 4v16M15 4v16M4 11h5M9 15h6M15 9h5",
  schedules: "M4 5h16v16H4zM8 3v4m8-4v4M4 10h16M8 14h2m4 0h2M8 17h2",
  activity: "M2 12h5l3-9 4 18 3-9h5",
  config: "M3 7h3m4 0h11M3 17h11m4 0h3M6 7a2 2 0 1 1 4 0 2 2 0 1 1-4 0M14 17a2 2 0 1 1 4 0 2 2 0 1 1-4 0",
  agents: "M4 7h16v13H4zM12 3v4M8 12v2m8-2v2M2 12h2m16 0h2M10 17h4",
  cli: "M4 5l7 7-7 7m9 0h7",
  mcp: "M4 8l8-5 8 5v9l-8 5-8-5zM4 8l8 5 8-5m-8 5v9",
  webhook: "M13 4a4 4 0 0 0-6 4l5 8m-9-2a4 4 0 0 0 7 4h8m-1-7a4 4 0 0 1 4 6M5 15l5-8m2 0 5 8",
  plus: "M12 5v14M5 12h14", close: "m6 6 12 12M18 6 6 18",
  refresh: "M20 10a8 8 0 1 0-1 7M20 4v6h-6",
  external: "M7 17 17 7M7 7h10v10",
  logout: "M11 4H4v16h7M9 12h12m-5-5 5 5-5 5",
  remove: "M4 6h16M6 6l1 15h10l1-15M9 6V3h6v3M10 10v7m4-7v7",
};
function icon(id) {
  return `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="${icons[id] || icons.activity}"/></svg>`;
}
function tile(id, color = "") {
  return `<span class="tile ${color}">${icon(id)}</span>`;
}
function clock(value, short = false) {
  if (!value) return "No activity yet";
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  if (Number.isNaN(date.valueOf())) return "Unknown time";
  const text = short ? date.toLocaleTimeString() : date.toLocaleString([], {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  });
  return `<time datetime="${date.toISOString()}" title="${date.toLocaleString()}">${text}</time>`;
}
function empty(id, heading, hint = "") {
  return `<div class="empty">${tile(id)}<h3>${heading}</h3><p>${hint}</p></div>`;
}
function heading(title, extra = "") {
  return `<div class="box-title"><h2>${title}</h2>${extra}</div>`;
}
function announce(message) {
  $("#notice").textContent = message;
  $("#notice").hidden = !message;
}
function connected(state) {
  $("#connection").textContent = state ? "Connected" : "Reconnecting";
  $("#light").className = "dot " + (state ? "up" : "down");
}

let page = "overview";
let data;
let events = [];
let editorRevision;
let editorDraft;
let selectedSession;
let selectedJob;
let historyRequest = 0;
let timelineRequest = 0;
let historyTask = "";
let attentionOnly = false;
let online = false;
let paused = false;
let viewing = 0;
let stream;
let retry;
const endpoint = `ws://${location.host}/api/v1/gateway/rpc`;

function rpc(method, params = {}) {
  // One socket per action. A dropped connection never replays a write.
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(endpoint);
    const id = crypto.randomUUID();
    const timer = setTimeout(() => socket.close(), 15000);
    socket.onopen = () => socket.send(JSON.stringify({ jsonrpc: "2.0", id, method, params }));
    socket.onmessage = event => {
      const response = JSON.parse(event.data);
      if (response.id !== id) return;
      socket.close();
      if (response.error) reject(new Error(response.error.message));
      else resolve(response.result);
    };
    socket.onclose = () => {
      clearTimeout(timer);
      reject(new Error("Connection closed. Refresh to see the latest state."));
    };
  });
}

function subscribe() {
  const current = new WebSocket(endpoint);
  stream = current;
  current.onopen = () => current.send(JSON.stringify({
    jsonrpc: "2.0", id: "watch", method: "events.subscribe",
  }));
  current.onmessage = event => {
    const frame = JSON.parse(event.data);
    if (frame.id === "watch") {
      connected(true);
      online = true;
      refresh();
    } else if (frame.method === "event") {
      events = [...events.filter(item => item.id !== frame.params.id), frame.params].slice(-100);
      if (!paused && $("#feed")) $("#feed").innerHTML = eventRows();
    }
  };
  current.onclose = () => {
    if (stream !== current) return;
    online = false;
    connected(false);
    clearTimeout(retry);
    retry = setTimeout(connect, 1800);
  };
}

async function connect(token = "") {
  try {
    if (token) {
      const auth = await fetch("/api/v1/auth/session", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token }),
      });
      if (!auth.ok) throw new Error("Token rejected. Check your local startup token or API key.");
    }
    const response = await fetch("/api/v1/capabilities", { cache: "no-store" });
    if (response.status === 401 || response.status === 403) {
      throw new Error("Authorize this browser to view your local runtime.");
    }
    if (!response.ok) throw new TypeError("The gateway is restarting.");
    $("#gate").hidden = true;
    $("#shell").hidden = false;
    $("#address").textContent = location.host;
    subscribe();
  } catch (error) {
    if (error instanceof TypeError) {
      clearTimeout(retry);
      retry = setTimeout(connect, 2000);
      return;
    }
    $("#gate").hidden = false;
    $("#shell").hidden = true;
    document.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
    data = undefined;
    events = [];
    $("#view").replaceChildren();
    $("#credentials").hidden = false;
    $("#auth-hint").textContent = error.message;
    $("#token").focus();
  }
}

let refreshing = false;
async function refresh(force = false) {
  if (refreshing || !online) return;
  refreshing = true;
  try {
    const previous = data;
    data = await rpc("status");
    $("#project").textContent = data.project.split(/[\\/]/).filter(Boolean).pop() || data.project;
    $("#project").title = data.project;
    events = data.events;
    const sessionsChanged = page === "sessions" && previous &&
      JSON.stringify(data.sessions) !== JSON.stringify(previous.sessions);
    if (!previous || force || sessionsChanged || ["overview", "tasks", "schedules"].includes(page)) {
      render();
    } else if (page === "activity" && !paused && $("#feed")) {
      $("#feed").innerHTML = eventRows();
    }
  } catch (error) {
    announce(error.message);
  } finally {
    refreshing = false;
  }
}

function eventRows() {
  const items = events.slice(page === "overview" ? -6 : -100).reverse();
  if (!items.length) {
    return empty("activity", "Waiting for activity", "Tool calls, token usage and agent events will appear here.");
  }
  return items.map(item => {
    const kind = item.event;
    const tokens = ["total_tokens", "current_tokens", "input_tokens", "output_tokens"]
      .filter(k => item[k] != null)
      .map(k => `${item[k].toLocaleString()} ${k.replaceAll("_", " ")}`).join(" · ");
    const label = kind.replaceAll(".", " ").replaceAll("_", " ");
    const session = item.session_id?.startsWith("gw_") ? item.session_id.slice(-8) : item.session_id;
    const detail = [item.job_id || item.channel, item.agent_id, item.run_id?.slice(-8) || session].filter(Boolean).join("  /  ");
    const color = /error|fail|warning|timed_out|unknown/.test(kind) ? "red" : tokens ? "purple" : "teal";
    return `<div class="row">${tile("activity", color)}
      <div class="flex"><div class="ellipsis"><b>${escapeHtml(label[0].toUpperCase() + label.slice(1))}</b>
      ${escapeHtml(item.tool || tokens)}</div><span class="sub ellipsis" title="${escapeHtml(item.session_id)}">${escapeHtml(detail)}</span></div>
      ${clock(item.time, true)}</div>`;
  }).join("");
}
function feed() {
  const buttons = page === "overview"
    ? '<a href="#activity" class="link">View all</a>'
    : `<button data-action="pause">${paused ? "Resume" : "Pause"}</button>`;
  return `<div class="box stream">${heading("Live activity", buttons)}<div id="feed">${eventRows()}</div></div>`;
}
function activity() {
  const title = data.tasks.find(task => task.id === historyTask)?.title || "Workspace";
  const reset = historyTask ? '<button class="link" data-action="all-runs">All tasks</button>' : "";
  const toggle = `<button type="button" data-action="attention" aria-pressed="${attentionOnly}">${attentionOnly ? "Recent runs" : "Needs attention"}</button>`;
  return `<div class="stack"><section class="box">
    <div class="box-title run-title"><h2 class="ellipsis">${escapeHtml(title)} · Runs</h2>
    <div class="actions">${reset}${toggle}</div></div>
    <div class="run-log" id="workspace-runs" aria-live="polite">Loading Runs…</div>
  </section>${feed()}</div>`;
}

async function runData(path) {
  const response = await fetch(`/api/v1/runs${path}`, { cache: "no-store", credentials: "same-origin" });
  if (!response.ok) throw new Error("Run history is unavailable.");
  return response.json();
}

async function workspaceRuns() {
  const view = $("#workspace-runs");
  const params = new URLSearchParams({ needs_attention: String(attentionOnly) });
  if (historyTask) params.set("task_id", historyTask);
  try {
    const { runs } = await runData(`?${params}`);
    if (view !== $("#workspace-runs")) return;
    view.innerHTML = runs.map(run => {
      const title = data.tasks.find(t => t.id === run.task_id)?.title || run.kind.replaceAll("_", " ");
      return `<article class="row">${tile("activity", "teal")}
        <div class="flex run-summary"><strong>${escapeHtml(title)}</strong>
          <div class="outcomes">${runStatus(run.status)}${clock(run.started_at)}</div>
          <code>${escapeHtml(run.run_id)}</code>
        </div><button data-attempt="${escapeHtml(run.run_id)}">Inspect</button></article>`;
    }).join("") || empty("activity", attentionOnly ? "No outstanding actions or checks" : "No runs yet");
  } catch (error) {
    view.textContent = error.message;
  }
}

function overview() {
  const warnings = [];
  if (!data.model_ready) {
    warnings.push("Configure a model and provider credentials before sending prompts or running schedules.");
  }
  if (data.mcp_requested && !data.channels.includes("mcp")) {
    warnings.push("MCP is unavailable. Install the mcp extra and restart Penguin.");
  }
  const running = data.agents.filter(a => a.state === "running").length;
  const stats = [
    ["agents", "Agents", data.agents.length, `${running} running`, "teal", "roster"],
    ["sessions", "Sessions", data.sessions.length, `${data.sessions.filter(s => s.active).length} active`, "blue", "sessions"],
    ["tasks", "Tasks", data.tasks.length, `${data.tasks.filter(t => t.status === "completed").length} complete`, "amber", "tasks"],
    ["schedules", "Schedules", data.jobs.length, data.jobs.some(j => j.unresolved_actions)
      ? "Action review needed" : data.jobs.length ? `Next ${clock(data.jobs[0].next_run)}` : "None scheduled", "purple", "schedules"],
  ];
  const agents = data.agents.map(agent => `<div class="row">
    ${tile("agents")}<div class="flex"><h3 class="ellipsis">${escapeHtml(agent.id)}</h3>
    <div class="sub">Last active ${clock(agent.last_active)}</div></div>
    <span class="pill ${agent.state === "running" ? "green" : ""}">${agent.state === "running" ? "Running" : "Idle"}</span>
    </div>`).join("");
  const labels = { cli: "CLI", webhook: "Webhook", mcp: "MCP" };
  const channels = data.channels.map(channel => `<div class="row">${tile(channel)}
    <strong class="flex">${escapeHtml(labels[channel] || channel)}</strong><span class="pill green">Ready</span></div>`).join("");
  const packages = data.packages.map(name => `<div class="row">${tile("mcp")}<b class="ellipsis">${escapeHtml(name)}</b></div>`).join("");
  return warnings.map(text => `<div class="advisory">${text}</div>`).join("") +
    `<div class="stats">${stats.map(([id, label, number, meta, color, link]) =>
    `<a class="stat box" href="#${link}"><div class="row">${tile(id, color)}${label}</div>
    <strong>${number}</strong><div class="sub ellipsis">${meta}</div></a>`).join("")}</div>
    <div class="cols"><div class="stack">
      <div class="box" id="roster">${heading("Agent status")}${agents || empty("agents", "No agents registered")}</div>
      ${feed()}</div>
      <div class="stack">
        <div class="box">${heading("Channels")}${channels}</div>
        <div class="box">${heading("Installed skill tools")}${packages || empty("mcp", "No packages loaded", "Install a reviewed skill with <code>penguin skill install</code>.")}</div>
      </div></div>`;
}

function sessionLabel(session) {
  const channel = session.id.match(/^gw_(cli|mcp|job|webhook)_/)?.[1];
  if (channel && session.title === `Session ${session.id.slice(-8)}`) {
    const label = { cli: "CLI chat", mcp: "MCP chat", job: "Scheduled run", webhook: "Webhook" }[channel];
    return `${label} · ${session.id.slice(-8)}`;
  }
  return session.title;
}

function sessionPage() {
  if (!data.sessions.length) return `<div class="box">${empty("sessions", "No sessions yet", "Start a conversation to see it here.")}</div>`;
  if (!data.sessions.some(s => s.id === selectedSession)) selectedSession = data.sessions[0].id;
  const list = data.sessions.map(s => `<button class="${s.id === selectedSession ? "selected" : ""}" data-session="${escapeHtml(s.id)}">
    <span class="ellipsis">${s.active ? '<span class="dot up"></span>' : ""}${escapeHtml(sessionLabel(s))}</span>
    <span class="sub ellipsis">${escapeHtml(s.agent_id)} · ${clock(s.last_active)}</span></button>`).join("");
  return `<div class="box two-pane"><div class="list">${list}</div><div id="messages"></div></div>`;
}

async function loadTranscript(id) {
  const view = $("#messages");
  if (!view) return;
  selectedSession = id;
  document.querySelectorAll("[data-session]").forEach(button => {
    button.classList.toggle("selected", button.dataset.session === id);
  });
  view.innerHTML = `<div class="row">Loading conversation…</div>`;
  try {
    const messages = await rpc("sessions.get", { id });
    if (selectedSession !== id) return;
    const rows = messages.map(m => `<article>
      <div class="row"><strong>${m.role === "user" ? "You" : "Penguin"}</strong>${clock(m.time)}</div>
      <p>${escapeHtml(m.text)}</p></article>`).join("");
    view.innerHTML = `<div class="row"><code class="flex ellipsis" title="${escapeHtml(id)}">${escapeHtml(id)}</code>
      <button class="link" data-action="copy-session">Copy ID</button></div>
      ${rows || empty("sessions", "No messages yet")}`;
  } catch (error) {
    if (selectedSession === id) view.innerHTML = empty("sessions", "Transcript unavailable", escapeHtml(error.message));
  }
}

function board() {
  const lanes = [
    ["Ready", ["active"]], ["Running", ["running"]],
    ["In review", ["pending_review"]], ["Completed", ["completed"]],
    ["Other", ["failed", "cancelled", "archived"]],
  ];
  return `<div class="board">${lanes.map(([title, states]) => {
    const tasks = data.tasks.filter(t => states.includes(t.status));
    if (!tasks.length && title === "Other") return "";
    return `<section class="lane"><h3>${title}<small>${tasks.length}</small></h3>
      ${tasks.map(t => `<article class="box task">${escapeHtml(t.title)}
        <p>${escapeHtml(t.project_name || t.project_id || "Independent task")}</p>
        <small>${escapeHtml(t.status.replaceAll("_", " "))} · Priority ${escapeHtml(t.priority)}</small>
        <button class="link" data-task-runs="${escapeHtml(t.id)}">Run history</button>
        </article>`).join("") || "<small>No tasks</small>"}</section>`;
  }).join("")}</div>`;
}

function schedules() {
  if (!data.jobs.length) return `<div class="box">${empty("schedules", "No schedules yet", "Create an interval heartbeat or schedule a prompt with a UTC cron expression.")}</div>`;
  const rows = data.jobs.map(job => {
    const id = escapeHtml(job.id);
    const cadence = job.cron_expression
      ? `<code>${escapeHtml(job.cron_expression)}</code> UTC`
      : `Every ${job.interval_seconds} seconds`;
    const { channel, target } = job.delivery;
    const destination = channel === "human" ? "Message bus"
      : channel === "channel" && target === "cli" ? "CLI listener" : `${channel} · ${target}`;
    return `<div class="row job">${tile("schedules", "purple")}
      <div class="flex"><h3>${id}</h3><p>${escapeHtml(job.prompt)}</p>
      <span class="sub">${cadence} · ${escapeHtml(job.agent_id)} · ${escapeHtml(destination)}</span>
      <span class="sub">${job.unresolved_actions ? '<span class="pill amber">On hold</span> Check the previous action in Run history.' : `Next run ${clock(job.next_run)}`}</span></div>
      <div class="actions"><button data-runs="${id}">Run history</button>
      <button class="icon-btn" data-delete="${id}" aria-label="Remove ${id}">${icon("remove")}</button></div></div>`;
  }).join("");
  return `<div class="stack"><div class="box">${heading("Recurring jobs")}${rows}</div><div id="history"></div></div>`;
}

function runStatus(value, delivery = false) {
  const labels = {
    not_attempted: "Not sent", pending: delivery ? "Queued" : "Pending", delivered: "Delivered",
    dispatching: "Sending", unknown: delivery ? "Delivery unknown" : "Unknown",
    failed: delivery ? "Delivery failed" : "Failed", awaiting_verification: "Needs verification",
    not_applicable: "Not applicable",
  };
  const text = Object.hasOwn(labels, value) ? labels[value] : value.replaceAll("_", " ");
  const color = ["succeeded", "delivered", "verified", "approved", "passed", "applied"].includes(value) ? "green"
    : ["failed", "timed_out", "interrupted"].includes(value) ? "red"
    : ["unknown", "stale", "unavailable", "pending_review", "awaiting_verification"].includes(value) ? "amber" : "";
  return `<span class="pill ${color}">${escapeHtml(text[0].toUpperCase() + text.slice(1))}</span>`;
}

function runRow(run) {
  const runId = escapeHtml(run.run_id);
  const note = run.unresolved_actions ? "This schedule is on hold. Inspect the action before continuing."
    : run.delivery_status === "unknown" ? "Check with the recipient before sending again."
    : run.delivery_status === "failed" ? "Check the destination or listener."
    : run.status === "interrupted" ? "Review any changes before starting new work."
    : run.error;
  const transcript = data.sessions.some(s => s.id === run.session_id);
  return `<article class="row run">
    <div class="run-summary flex">
      <div class="outcomes">${runStatus(run.status)}${runStatus(run.delivery_status, true)}${clock(run.started)}</div>
      <code>${runId}</code>
      ${note ? `<small>${escapeHtml(note)}</small>` : ""}
    </div>
    <div class="actions">
      ${run.status === "running" ? `<button data-stop="${runId}">Stop run</button>` : ""}
      ${transcript ? `<button class="link" data-transcript="${escapeHtml(run.session_id)}">Transcript</button>` : ""}
      <button data-attempt="${runId}">Inspect</button>
    </div></article>`;
}

async function loadRuns(id) {
  selectedJob = id;
  const element = $("#history");
  if (!element) return;
  const request = ++historyRequest;
  const runs = await rpc("jobs.runs", { id });
  if (request !== historyRequest || element !== $("#history") || selectedJob !== id) return;
  const rows = runs.map(runRow).join("");
  element.innerHTML = `<section class="box">${heading(`Run history · ${escapeHtml(id)}`)}
    ${rows || empty("schedules", "No runs yet")}</section>`;
}

const eventNames = {
  "run.running": "Execution started", "run.cancelling": "Stop requested",
  "run.cancelled": "Execution cancelled", "run.timed_out": "Time limit reached",
  "run.interrupted": "Execution interrupted", "run.failed": "Execution failed",
  "run.succeeded": "Execution succeeded", "run.pending_review": "Awaiting review",
  "delivery.pending": "Delivery queued", "delivery.dispatching": "Delivery started",
  "delivery.delivered": "Delivery confirmed",
  "delivery.unknown": "Delivery unconfirmed", "delivery.failed": "Delivery failed",
};

function runFacts(outcome) {
  const states = ["execution", "acceptance", "review", "delivery"].map(field =>
    `<div><dt>${field[0].toUpperCase() + field.slice(1)}</dt><dd>${runStatus(outcome[field], field === "delivery")}</dd></div>`);
  const notes = [];
  if (outcome.unresolved_actions) notes.push("Work is on hold. Check with the recipient or compare the affected files. Use penguin runs resolve only after confirming the outcome.");
  if (outcome.review === "awaiting_verification") notes.push("The worker finished. Verify this Run locally, then submit it for review.");
  if (outcome.delivery === "unknown") notes.push("Delivery is uncertain. Check with the recipient before sending again.");
  if (outcome.acceptance === "stale") notes.push("Inputs changed after verification. Review the affected checks before approving.");
  const checks = outcome.checks.map(check => {
    const counts = Object.entries(check.counts).map(([k, v]) => `${k.replaceAll("_", " ")} ${v}`);
    return `<details class="run-record">
      <summary>Criterion ${check.ordinal} · ${escapeHtml(check.checker)} ${runStatus(check.status)}</summary>
      <p>${escapeHtml(check.reason.replaceAll("_", " "))} · ${clock(check.observed_at)}</p>
      ${counts.length ? `<small>${escapeHtml(counts.join(" · "))}</small>` : ""}
      ${check.revision ? `<code>Revision ${escapeHtml(check.revision)}</code>` : ""}
      ${check.input_digest ? `<code>Input ${escapeHtml(check.input_digest)}</code>` : ""}
      <code>Validator ${escapeHtml(check.validator_digest)}</code>
      <code>Evidence ${escapeHtml(check.evidence_id)}</code>
    </details>`;
  });
  const emptyText = outcome.criteria ? "No current report is available." : "No acceptance criteria were defined.";
  return `<dl class="run-facts">${states.join("")}</dl>
    ${notes.map(note => `<p class="advisory">${note}</p>`).join("")}
    <section><h3>Acceptance checks</h3>${checks.join("") || `<p class="hint">${emptyText}</p>`}</section>`;
}

function actionDetails(action) {
  const result = action.resolution || action.state;
  const status = action.review_required ? '<span class="pill amber">Needs a decision</span>' : runStatus(result);
  return `<details class="run-record" ${action.review_required ? "open" : ""}>
    <summary>${escapeHtml(action.tool)} ${status}</summary>
    <p>${escapeHtml(action.effect.replaceAll("_", " "))} · ${escapeHtml(action.state.replaceAll("_", " "))} · ${clock(action.created_at)}</p>
    <code>${escapeHtml(action.operation_id)}</code>
    <code>Input ${escapeHtml(action.input_digest)}</code>
    <code>Scope ${escapeHtml(action.scope_digest)}</code>
    ${action.result_digest ? `<code>Result ${escapeHtml(action.result_digest)}</code>` : ""}
    ${action.review_required ? "<small>Shell exit or tool return alone cannot confirm the recipient’s state. Leave the action on hold if the outcome is uncertain.</small>" : ""}
  </details>`;
}

function transition(event) {
  const name = event.type === "run.imported" ? `Imported · ${event.status}`
    : Object.hasOwn(eventNames, event.type) ? eventNames[event.type] : event.type;
  const label = name.replaceAll(".", " ").replaceAll("_", " ");
  return `<div class="transition">
    <div><b>${escapeHtml(label.charAt(0).toUpperCase() + label.slice(1))}</b>
    ${event.reason ? `<small>${escapeHtml(event.reason)}</small>` : ""}</div>
    ${clock(event.timestamp, true)}</div>`;
}

function runPage(part, response) {
  const rows = response[part];
  const cursor = part === "actions" ? response.next_offset : response.next_after;
  const html = rows.map(part === "actions" ? actionDetails : transition).join("");
  const more = rows.length === 100 ? `<button type="button" class="link" data-more="${part}" data-cursor="${cursor}">More ${part}</button>` : "";
  return html + more;
}

async function showRun(id) {
  const dialog = $("#attempt");
  const request = ++timelineRequest;
  const base = `/api/v1/runs/${encodeURIComponent(id)}`;
  const timeline = $("#timeline");
  $("#attempt-id").textContent = id;
  $("#attempt-link").href = base;
  timeline.textContent = "Loading Run details…";
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
  try {
    const path = `/${encodeURIComponent(id)}`;
    const [outcome, actions, events] = await Promise.all(
      ["completion", "actions", "events"].map(part => runData(`${path}/${part}`))
    );
    if (!dialog.open || request !== timelineRequest) return;
    timeline.innerHTML = runFacts(outcome)
      + `<section><h3>Tool actions${outcome.unresolved_actions ? ` · ${outcome.unresolved_actions} unresolved` : ""}</h3>
        ${runPage("actions", actions) || '<p class="hint">No recorded tool calls.</p>'}</section>
        <section><h3>Events</h3>${runPage("events", events) || "No recorded events."}</section>`;
  } catch {
    if (request === timelineRequest) timeline.textContent = "Could not load Run details. Check your connection and refresh.";
  }
}

async function editConfig(version) {
  try {
    const config = editorDraft || await rpc("config.read");
    if (version !== viewing) return;
    editorRevision = config.revision;
    $("#view").innerHTML = `<section class="box">
      ${heading("<code>.penguin/config.yml</code>", '<button class="link" data-action="reload">Reload file</button>')}
      <textarea id="editor" aria-label="Project configuration YAML" spellcheck="false" autocomplete="off"
         placeholder="Enter project settings here"></textarea>
      <div class="form-actions"><span class="hint flex">Valid changes reload after active turns finish.</span>
      <button data-action="save" class="primary">Save changes</button></div></section>
      <p class="hint row">Keep API keys and other credentials in your environment.</p>`;
    const editor = $("#editor");
    editor.title = data.config_path;
    editor.value = config.text;
    editor.oninput = () => {
      editorDraft = { text: editor.value, revision: editorRevision };
    };
  } catch (error) {
    if (version === viewing) $("#view").innerHTML = `<div class="box">${empty("config", "Local editing required", escapeHtml(error.message))}</div>`;
  }
}

function render() {
  if (!data) return;
  viewing += 1;
  const hash = location.hash.slice(1);
  page = Object.hasOwn(names, hash) ? hash : "overview";
  $("#page-name").textContent = names[page];
  $("#title").textContent = ({ overview: "Runtime overview", tasks: "Task board", config: "Project configuration" })[page] || names[page];
  $("#new-job").hidden = !["overview", "schedules"].includes(page);
  document.querySelectorAll("nav a").forEach(link => {
    if (link.hash === `#${page}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  const pages = { overview, sessions: sessionPage, tasks: board, schedules, activity };
  $("#view").innerHTML = page === "config" ? "Reading configuration…" : pages[page]();
  if (page === "sessions" && selectedSession) loadTranscript(selectedSession);
  if (page === "activity") workspaceRuns();
  if (page === "schedules" && selectedJob) loadRuns(selectedJob).catch(e => announce(e.message));
  if (page === "config") editConfig(viewing);
}

function configureScheduleForm() {
  const form = $("#add").elements;
  const cron = form.type.value === "cron";
  $("#cadence-label").textContent = cron ? "Cron expression" : "Every (seconds)";
  form.cadence.type = cron ? "text" : "number";
  form.cadence.value = cron ? "0 9 * * 1-5" : "3600";
}
function configureDelivery() {
  const channel = $("#delivery").value;
  const needsTarget = ["session", "webhook"].includes(channel);
  $("#target-label").hidden = !needsTarget;
  $("#listener-hint").hidden = channel !== "cli";
  $("#target-label span").textContent = channel === "session" ? "Session ID" : "Webhook name";
  $("#add").elements.target.required = needsTarget;
}

$("#add").addEventListener("submit", async event => {
  event.preventDefault();
  const form = Object.fromEntries(new FormData(event.currentTarget));
  const job = {
    id: form.id, agent_id: form.agent_id, prompt: form.prompt,
    [form.type === "cron" ? "cron_expression" : "interval_seconds"]:
      form.type === "cron" ? form.cadence : Number(form.cadence),
    timeout_seconds: Number(form.timeout), offset_seconds: Number(form.offset),
    delivery: form.delivery === "cli" ? { channel: "channel", target: "cli" }
      : { channel: form.delivery, target: form.delivery === "human" ? null : form.target },
  };
  const button = event.submitter;
  button.disabled = true;
  try {
    await rpc("jobs.add", job);
    $("#schedule").close();
    location.hash = "schedules";
    await refresh(true);
  } catch (error) {
    $("#form-error").textContent = error.message;
    $("#form-error").hidden = false;
  } finally {
    button.disabled = false;
  }
});

document.addEventListener("click", async event => {
  const button = event.target.closest("button");
  if (!button) return;
  const action = button.dataset.action;
  try {
    if (action === "new") {
      $("#add").reset();
      $("#form-error").hidden = true;
      $("#agents").innerHTML = data.agents.map(a => `<option>${escapeHtml(a.id)}</option>`).join("");
      configureScheduleForm();
      configureDelivery();
      $("#schedule").showModal();
    } else if (action === "close") {
      $("#schedule").close();
    } else if (action === "logout") {
      if (editorDraft && !confirm("Discard unsaved configuration changes and sign out?")) return;
      const result = await fetch("/api/v1/auth/logout", { method: "POST", credentials: "same-origin" });
      if (!result.ok) throw new Error("Sign out failed. Try again.");
      editorDraft = undefined;
      history.replaceState(null, "", "/dashboard");
      location.reload();
    } else if (action === "copy-session") {
      await navigator.clipboard.writeText(selectedSession);
      button.textContent = "Copied";
      setTimeout(() => { button.textContent = "Copy ID"; }, 1800);
    } else if (action === "refresh" || action === "reload") {
      announce("");
      if (page === "config" && action === "refresh") return;
      if (action === "reload") {
        if (editorDraft && !confirm("Discard unsaved changes and reload the file?")) return;
        editorDraft = undefined;
      }
      await refresh(true);
    } else if (action === "pause") {
      paused = !paused;
      button.textContent = paused ? "Resume" : "Pause";
      if (!paused) $("#feed").innerHTML = eventRows();
    } else if (action === "save") {
      button.disabled = true;
      const text = $("#editor").value;
      const updated = await rpc("config.save", { text, revision: editorRevision });
      editorRevision = updated.revision;
      if (editorDraft?.text === text) editorDraft = undefined;
      else if (editorDraft) editorDraft.revision = updated.revision;
      announce("Configuration saved. The gateway will reconnect automatically.");
    } else if (button.dataset.session) {
      await loadTranscript(button.dataset.session);
    } else if (button.dataset.taskRuns) {
      historyTask = button.dataset.taskRuns;
      attentionOnly = false;
      location.hash = "activity";
    } else if (action === "attention" || action === "all-runs") {
      if (action === "attention") attentionOnly = !attentionOnly;
      else historyTask = "";
      render();
    } else if (button.dataset.runs) {
      await loadRuns(button.dataset.runs);
    } else if (button.dataset.more) {
      const part = button.dataset.more;
      const id = encodeURIComponent($("#attempt-id").textContent);
      const param = part === "actions" ? "offset" : "after";
      button.disabled = true;
      try {
        const response = await runData(`/${id}/${part}?${param}=${button.dataset.cursor}`);
        if (button.isConnected) button.outerHTML = runPage(part, response);
      } catch {
        button.textContent = "Try again";
        button.disabled = false;
      }
    } else if (button.dataset.attempt || action === "refresh-run") {
      await showRun(button.dataset.attempt || $("#attempt-id").textContent);
    } else if (button.dataset.stop) {
      const id = selectedJob;
      if (!confirm(`Stop this run of ${id}? Future runs will stay scheduled.`)) return;
      button.disabled = true;
      const run = await rpc("jobs.cancel", { run_id: button.dataset.stop });
      announce(run.status === "cancelling" ? "Stop requested. Future runs are still scheduled." : "This run has already ended.");
      if (page === "schedules" && id === selectedJob) await loadRuns(id);
    } else if (button.dataset.transcript) {
      selectedSession = button.dataset.transcript;
      location.hash = "sessions";
    } else if (button.dataset.delete) {
      const id = button.dataset.delete;
      const modal = $("#confirm");
      modal.returnValue = "";
      $("#removal").textContent = `Remove ${id} from future schedules? A run already in progress can finish.`;
      modal.onclose = async () => {
        if (modal.returnValue !== "remove") return;
        try {
          await rpc("jobs.remove", { id });
          selectedJob = null;
          await refresh(true);
        } catch (error) {
          announce(error.message);
        }
      };
      modal.showModal();
    }
  } catch (error) {
    announce(error.message);
  } finally {
    if (action === "save" || button.dataset.stop) button.disabled = false;
  }
});

$("#type").onchange = configureScheduleForm;
$("#delivery").onchange = configureDelivery;
$("#login").onsubmit = event => {
  event.preventDefault();
  const token = $("#token").value.trim();
  $("#token").value = "";
  connect(token);
};
$("#nav").innerHTML = Object.entries(names).map(([key, name]) =>
  `<a href="#${key}">${icon(key)}${name}</a>`).join("");
$("[data-action=refresh]").innerHTML = icon("refresh");
$("[data-action=logout]").innerHTML = icon("logout");
$("[data-action=close]").innerHTML = icon("close");
$("#new-job").insertAdjacentHTML("afterbegin", icon("plus"));
$("#open-chat").insertAdjacentHTML("beforeend", icon("external"));
window.addEventListener("hashchange", () => {
  if (location.hash !== "#activity") {
    historyTask = "";
    attentionOnly = false;
  }
  announce("");
  paused = false;
  render();
});
window.addEventListener("beforeunload", event => {
  if (editorDraft) {
    event.preventDefault();
    event.returnValue = true;
  }
});
setInterval(() => {
  if (!document.hidden && !$("dialog[open]")) refresh();
}, 12000);
const bootstrap = new URLSearchParams(location.hash.slice(1)).get("local_token");
if (bootstrap) history.replaceState(null, "", location.pathname);
connect(bootstrap || "");
