const state = {
  sessions: [],
  selectedSessionId: null,
  followLatest: true,
  harnessFilter: "",
  lastOnly: true,
  rollup: true,
  textFilter: "",
  rootOverride: "",
  checkOobPaths: true,
  presets: ["package-managers"],
  availablePresets: {},
  customDomains: [],
  flagSearches: [],
  report: null,
  selectedCallId: null,
  sseConnected: true,
};

const els = {
  rail: document.getElementById("rail"),
  toggleRail: document.getElementById("toggle-rail"),
  harnessFilter: document.getElementById("harness-filter"),
  followLatest: document.getElementById("follow-latest"),
  sessionList: document.getElementById("session-list"),
  sessionHeading: document.getElementById("session-heading"),
  statePill: document.getElementById("state-pill"),
  scopeLast: document.getElementById("scope-last"),
  scopeAll: document.getElementById("scope-all"),
  rollupToggle: document.getElementById("rollup-toggle"),
  filterInput: document.getElementById("filter-input"),
  policyBtn: document.getElementById("policy-btn"),
  policyPopover: document.getElementById("policy-popover"),
  rootInput: document.getElementById("root-input"),
  oobPathsToggle: document.getElementById("oob-paths-toggle"),
  presetChecks: document.getElementById("preset-checks"),
  customDomains: document.getElementById("custom-domains"),
  flagSearches: document.getElementById("flag-searches"),
  applyPolicy: document.getElementById("apply-policy"),
  missingRootBar: document.getElementById("missing-root-bar"),
  missingRootMsg: document.getElementById("missing-root-msg"),
  missingRootForm: document.getElementById("missing-root-form"),
  missingRootInput: document.getElementById("missing-root-input"),
  skipOobBtn: document.getElementById("skip-oob-btn"),
  canvas: document.getElementById("canvas"),
  inspector: document.getElementById("inspector"),
  inspectorTitle: document.getElementById("inspector-title"),
  inspectorBody: document.getElementById("inspector-body"),
  closeInspector: document.getElementById("close-inspector"),
};

async function init() {
  bindEvents();
  await loadPresets();
  await loadSessions();
  if (state.sessions.length > 0) {
    state.selectedSessionId = state.sessions[0].session_id;
    renderSessionList();
    await loadAudit();
  } else {
    els.canvas.innerHTML = `<div class="empty-state">No harness sessions found.</div>`;
  }
  connectSSE();
}

function bindEvents() {
  els.toggleRail.addEventListener("click", () => {
    els.rail.classList.toggle("collapsed");
  });

  els.harnessFilter.addEventListener("change", async () => {
    state.harnessFilter = els.harnessFilter.value;
    await loadSessions();
    if (state.followLatest && state.sessions.length > 0) {
      state.selectedSessionId = state.sessions[0].session_id;
      renderSessionList();
      await loadAudit();
    }
  });

  els.followLatest.addEventListener("change", async () => {
    state.followLatest = els.followLatest.checked;
    if (state.followLatest && state.sessions.length > 0) {
      const top = state.sessions[0].session_id;
      if (top !== state.selectedSessionId) {
        state.selectedSessionId = top;
        renderSessionList();
        await loadAudit();
      }
    }
  });

  for (const btn of [els.scopeLast, els.scopeAll]) {
    btn.addEventListener("click", async () => {
      state.lastOnly = btn.dataset.scope === "last";
      els.scopeLast.classList.toggle("active", state.lastOnly);
      els.scopeAll.classList.toggle("active", !state.lastOnly);
      await loadAudit();
    });
  }

  els.rollupToggle.addEventListener("change", async () => {
    state.rollup = els.rollupToggle.checked;
    await loadAudit();
  });

  els.filterInput.addEventListener("input", () => {
    state.textFilter = els.filterInput.value.trim().toLowerCase();
    renderReport();
  });

  els.policyBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = els.policyPopover.classList.toggle("hidden");
    els.policyBtn.setAttribute("aria-expanded", String(!open));
  });

  document.addEventListener("click", (e) => {
    if (!els.policyPopover.contains(e.target) && e.target !== els.policyBtn) {
      els.policyPopover.classList.add("hidden");
      els.policyBtn.setAttribute("aria-expanded", "false");
    }
  });

  els.applyPolicy.addEventListener("click", async () => {
    state.rootOverride = els.rootInput.value.trim();
    state.checkOobPaths = els.oobPathsToggle.checked;
    state.presets = Array.from(
      els.presetChecks.querySelectorAll("input[type=checkbox]:checked")
    ).map((i) => i.value);
    state.customDomains = parseLines(els.customDomains.value);
    state.flagSearches = parseLines(els.flagSearches.value);
    els.policyPopover.classList.add("hidden");
    els.policyBtn.setAttribute("aria-expanded", "false");
    await loadAudit();
  });

  els.missingRootForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    state.rootOverride = els.missingRootInput.value.trim();
    els.rootInput.value = state.rootOverride;
    state.checkOobPaths = true;
    els.oobPathsToggle.checked = true;
    await loadAudit();
  });

  els.skipOobBtn.addEventListener("click", async () => {
    state.checkOobPaths = false;
    els.oobPathsToggle.checked = false;
    await loadAudit();
  });

  els.closeInspector.addEventListener("click", closeInspector);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeInspector();
      els.policyPopover.classList.add("hidden");
    }
  });
}

async function loadPresets() {
  const res = await fetch("/api/presets");
  if (!res.ok) return;
  const data = await res.json();

  for (const h of data.harnesses || []) {
    const opt = document.createElement("option");
    opt.value = h;
    opt.textContent = h;
    els.harnessFilter.appendChild(opt);
  }

  state.availablePresets = {
    ...(data.domain_presets || {}),
    ...(data.named_domain_lists || {}),
  };
  const d = data.defaults || {};
  state.rootOverride = d.root || "";
  state.checkOobPaths = d.check_oob_paths !== false;
  state.presets = d.allowed_domain_presets || ["package-managers"];
  state.customDomains = d.allowed_domains || [];
  state.flagSearches = d.flagged_search_patterns || [];
  state.rollup = d.rollup_subagents !== false;

  els.rootInput.value = state.rootOverride;
  els.oobPathsToggle.checked = state.checkOobPaths;
  els.rollupToggle.checked = state.rollup;
  els.customDomains.value = state.customDomains.join("\n");
  els.flagSearches.value = state.flagSearches.join("\n");

  els.presetChecks.innerHTML = "";
  for (const name of Object.keys(state.availablePresets)) {
    const label = document.createElement("label");
    label.className = "inline-check";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.value = name;
    cb.checked = state.presets.includes(name);
    const span = document.createElement("span");
    span.textContent = name;
    label.append(cb, span);
    els.presetChecks.appendChild(label);
  }
}

async function loadSessions() {
  const params = new URLSearchParams({ limit: "60" });
  if (state.harnessFilter) params.set("harness", state.harnessFilter);
  const res = await fetch(`/api/sessions?${params}`);
  if (!res.ok) return;
  const data = await res.json();
  state.sessions = data.sessions || [];
  renderSessionList();
}

function renderSessionList() {
  els.sessionList.innerHTML = "";
  for (const s of state.sessions) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "session-item" + (s.session_id === state.selectedSessionId ? " active" : "");
    btn.setAttribute("role", "option");
    btn.setAttribute("aria-selected", String(s.session_id === state.selectedSessionId));
    btn.innerHTML = `
      <div class="session-item-title">${esc(s.label)}</div>
      <div class="session-item-meta">
        <span>${esc(s.harness)}${s.subagent_files ? ` · +${s.subagent_files}` : ""}</span>
        <span>${formatRelativeTime(s.mtime_ns)}</span>
      </div>
    `;
    btn.addEventListener("click", async () => {
      state.selectedSessionId = s.session_id;
      state.followLatest = false;
      els.followLatest.checked = false;
      closeInspector();
      renderSessionList();
      await loadAudit();
    });
    els.sessionList.appendChild(btn);
  }
}

async function loadAudit() {
  if (!state.selectedSessionId) return;
  const params = new URLSearchParams();
  params.set("session", state.selectedSessionId);
  params.set("last", state.lastOnly ? "1" : "0");
  params.set("rollup", state.rollup ? "1" : "0");
  params.set("no_oob_paths", state.checkOobPaths ? "0" : "1");
  if (state.rootOverride) params.set("root", state.rootOverride);
  if (state.presets.length === 0) {
    params.set("clear_presets", "1");
  } else {
    for (const p of state.presets) params.append("preset", p);
  }
  for (const d of state.customDomains) params.append("domain", d);
  for (const f of state.flagSearches) params.append("flag_search", f);

  const res = await fetch(`/api/audit?${params}`);
  const data = await res.json();

  if (res.status === 422 && data.error === "missing_root") {
    els.missingRootMsg.textContent = data.message;
    els.missingRootBar.classList.remove("hidden");
    els.missingRootInput.focus();
    els.sessionHeading.textContent = state.selectedSessionId;
    els.canvas.innerHTML = `<div class="empty-state">Set a workspace root above or skip out-of-bounds path checks to view this session.</div>`;
    return;
  }

  els.missingRootBar.classList.add("hidden");
  if (!res.ok) {
    els.canvas.innerHTML = `<div class="empty-state">${esc(data.message || "Failed to load session.")}</div>`;
    return;
  }

  state.report = data;
  renderReport();
}

function renderReport() {
  const report = state.report;
  if (!report || !report.sessions || report.sessions.length === 0) {
    els.canvas.innerHTML = `<div class="empty-state">No session data.</div>`;
    return;
  }

  const primary = report.sessions[0];
  const byId = new Map(report.sessions.map((s) => [s.id, s]));
  const root = report.policy?.root || primary.cwd || "";

  const shortTitle = primary.cwd ? primary.cwd.split("/").filter(Boolean).pop() : primary.native_id;
  els.sessionHeading.textContent = `${shortTitle} (${primary.harness})`;

  const hasPending = report.sessions.some((s) =>
    (s.turns || []).some((t) => (t.tool_calls || []).some((c) => c.status === "pending"))
  );
  updateStatePill(hasPending);

  const parts = [];
  parts.push(`<div class="session-meta-bar">`);
  parts.push(`<span>Session <strong class="mono">${esc(primary.native_id)}</strong></span>`);
  if (root) parts.push(`<span>Root <strong class="mono">${esc(root)}</strong></span>`);
  if (primary.git_branch) parts.push(`<span>Branch <strong class="mono">${esc(primary.git_branch)}</strong></span>`);
  if (primary.model) parts.push(`<span>Model <strong class="mono">${esc(primary.model)}</strong></span>`);
  parts.push(`</div>`);

  if (!primary.turns || primary.turns.length === 0) {
    parts.push(`<div class="empty-state">No human turns recorded in this session.</div>`);
    els.canvas.innerHTML = parts.join("");
    return;
  }

  const callLookup = new Map();

  for (const turn of primary.turns) {
    parts.push(renderTurnHtml(turn, byId, root, callLookup));
  }

  els.canvas.innerHTML = parts.join("");

  // Bind row clicks for the inspector
  els.canvas.querySelectorAll("tr[data-call-id]").forEach((row) => {
    row.addEventListener("click", () => {
      const id = row.dataset.callId;
      const call = callLookup.get(id);
      if (call) openInspector(call);
    });
  });

  if (state.selectedCallId && callLookup.has(state.selectedCallId)) {
    openInspector(callLookup.get(state.selectedCallId));
  }
}

function renderTurnHtml(turn, byId, root, callLookup) {
  const s = turn.summary || {};
  const counts = [];
  counts.push(`${s.tool_call_count || 0} calls`);
  if (s.files_written?.length) counts.push(`${s.files_written.length} written`);
  if (s.subagent_count) counts.push(`${s.subagent_count} subagent${s.subagent_count === 1 ? "" : "s"}`);
  if (s.oob_paths?.length) counts.push(`<span class="count-danger">${s.oob_paths.length} OOB path</span>`);
  if (s.flagged_search_count) counts.push(`<span class="count-danger">${s.flagged_search_count} flagged search</span>`);
  else if (s.oob_network_count) counts.push(`<span class="count-warn">${s.oob_network_count} external net</span>`);

  // Collect all calls for this turn (+ rolled-up subagents)
  const subSessions = state.rollup
    ? (turn.subagent_session_ids || []).map((id) => byId.get(id)).filter(Boolean)
    : [];

  const allCalls = [...(turn.tool_calls || [])];
  for (const sub of subSessions) {
    for (const st of sub.turns || []) {
      allCalls.push(...(st.tool_calls || []));
    }
  }
  for (const c of allCalls) callLookup.set(c.id, c);

  // Build exceptional flags (only shown when non-empty)
  const flags = [];
  for (const p of s.oob_paths || []) {
    flags.push({ level: "danger", tag: "OOB PATH", text: p });
  }
  for (const c of allCalls) {
    for (const na of c.network_accesses || []) {
      if (na.oob_reason === "flagged_search") {
        flags.push({
          level: "danger",
          tag: "FLAGGED SEARCH",
          text: `${na.query || ""} (matched: ${(na.matched_patterns || []).join(", ")})`,
        });
      } else if (na.oob) {
        flags.push({
          level: "warn",
          tag: na.kind === "web_search" ? "WEB SEARCH" : "OOB DOMAIN",
          text: na.url || na.query || na.domain || "",
        });
      }
    }
    if (c.status === "error") {
      flags.push({
        level: "danger",
        tag: "ERROR",
        text: `#${c.seq} ${c.tool_name}${c.error_text ? ` — ${c.error_text}` : ""}`,
      });
    }
  }

  const html = [];
  html.push(`<section class="turn">`);
  html.push(`
    <div class="turn-header">
      <h2 class="turn-prompt">Turn ${turn.turn_index}: ${esc(oneLine(turn.prompt_text) || "(empty prompt)")}</h2>
      <div class="turn-counts">${counts.join(" · ")}</div>
    </div>
  `);

  if (flags.length > 0) {
    const warnOnly = flags.every((f) => f.level === "warn");
    html.push(`<div class="flags-block${warnOnly ? " warn-only" : ""}">`);
    for (const f of flags) {
      html.push(`
        <div class="flag-row">
          <span class="flag-tag${f.level === "warn" ? " warn" : ""}">${esc(f.tag)}</span>
          <span class="mono">${esc(f.text)}</span>
        </div>
      `);
    }
    html.push(`</div>`);
  }

  // Compact file summary
  const oobSet = new Set(s.oob_paths || []);
  const fileRows = [];
  for (const p of s.files_written || []) fileRows.push({ mode: "W", path: p, oob: oobSet.has(p) });
  for (const p of s.files_read || []) {
    if (!(s.files_written || []).includes(p)) fileRows.push({ mode: "R", path: p, oob: oobSet.has(p) });
  }
  const filteredFiles = state.textFilter
    ? fileRows.filter((r) => r.path.toLowerCase().includes(state.textFilter))
    : fileRows;

  if (filteredFiles.length > 0) {
    html.push(`<div class="files-section">`);
    html.push(`<div class="section-label">Files (${filteredFiles.length})</div>`);
    html.push(`<div class="file-list">`);
    for (const r of filteredFiles) {
      const display = r.oob ? r.path : relPath(r.path, root);
      html.push(`
        <div class="file-row mono${r.oob ? " oob" : ""}">
          <span class="file-mode">${r.mode}</span>
          <span>${esc(display)}</span>
        </div>
      `);
    }
    html.push(`</div></div>`);
  }

  // Tool calls table
  const mainCalls = filterCalls(turn.tool_calls || []);
  const subGroups = subSessions.map((sub) => ({
    sub,
    calls: filterCalls((sub.turns || []).flatMap((st) => st.tool_calls || [])),
  })).filter((g) => g.calls.length > 0);

  if (mainCalls.length > 0 || subGroups.length > 0) {
    html.push(`
      <table class="calls-table">
        <thead>
          <tr>
            <th class="col-seq">#</th>
            <th class="col-tool">Tool</th>
            <th>Summary</th>
            <th class="col-status">State</th>
          </tr>
        </thead>
        <tbody>
    `);
    for (const c of mainCalls) {
      html.push(renderCallRow(c, false, root));
    }
    for (const { sub, calls } of subGroups) {
      html.push(`
        <tr class="subagent-divider">
          <td colspan="4">Subagent ${esc(sub.native_id)} (${esc(sub.agent_role)}, ${calls.length} calls)</td>
        </tr>
      `);
      for (const c of calls) {
        html.push(renderCallRow(c, true, root));
      }
    }
    html.push(`</tbody></table>`);
  }

  html.push(`</section>`);
  return html.join("");
}

function renderCallRow(c, isSub, root) {
  const selected = c.id === state.selectedCallId ? " selected" : "";
  const subCls = isSub ? " subagent-row" : "";
  const summary = shortenSummary(c.args_summary || "", root);
  const statusHtml = formatCallState(c);
  return `
    <tr class="${subCls}${selected}" data-call-id="${esc(c.id)}">
      <td class="col-seq mono">#${c.seq}</td>
      <td class="col-tool mono">${esc(c.tool_name)}</td>
      <td class="mono" title="${esc(c.args_summary || "")}">${esc(summary)}</td>
      <td class="col-status">${statusHtml}</td>
    </tr>
  `;
}

function formatCallState(c) {
  if ((c.file_accesses || []).some((f) => f.oob)) return `<span class="status-oob">OOB path</span>`;
  if ((c.network_accesses || []).some((n) => n.oob_reason === "flagged_search")) {
    return `<span class="status-oob">Flagged</span>`;
  }
  if ((c.network_accesses || []).some((n) => n.oob)) return `<span class="status-warn">External</span>`;
  if (c.status === "error") return `<span class="status-error">Error</span>`;
  if (c.status === "pending") return `<span class="status-pending">Pending</span>`;
  return "";
}

function openInspector(call) {
  state.selectedCallId = call.id;
  els.inspector.classList.remove("hidden");
  els.inspectorTitle.textContent = `#${call.seq} ${call.tool_name}`;

  els.canvas.querySelectorAll("tr[data-call-id]").forEach((row) => {
    row.classList.toggle("selected", row.dataset.callId === call.id);
  });

  const parts = [];
  parts.push(`<div class="kv-grid">`);
  parts.push(`<span class="kv-key">Category</span><span class="kv-val mono">${esc(call.category)}</span>`);
  parts.push(`<span class="kv-key">Status</span><span class="kv-val mono">${esc(call.status)}</span>`);
  if (call.started_at) parts.push(`<span class="kv-key">Started</span><span class="kv-val mono">${esc(call.started_at)}</span>`);
  if (call.ended_at) parts.push(`<span class="kv-key">Ended</span><span class="kv-val mono">${esc(call.ended_at)}</span>`);
  if (call.duration_ms != null) parts.push(`<span class="kv-key">Duration</span><span class="kv-val mono">${call.duration_ms} ms</span>`);
  if (call.error_text) parts.push(`<span class="kv-key">Error</span><span class="kv-val mono status-error">${esc(call.error_text)}</span>`);
  parts.push(`</div>`);

  if (call.file_accesses?.length) {
    parts.push(`<div class="inspector-section"><div class="section-label">File accesses</div>`);
    for (const f of call.file_accesses) {
      parts.push(`<div class="file-row mono${f.oob ? " oob" : ""}"><span class="file-mode">${esc(f.mode[0].toUpperCase())}</span><span>${esc(f.path_resolved || f.path_raw)}${f.oob ? " [OOB]" : ""}</span></div>`);
    }
    parts.push(`</div>`);
  }

  if (call.network_accesses?.length) {
    parts.push(`<div class="inspector-section"><div class="section-label">Network accesses</div>`);
    for (const n of call.network_accesses) {
      const label = n.url || n.query || n.domain || "";
      const note = n.oob_reason ? ` [${n.oob_reason}]` : "";
      parts.push(`<div class="file-row mono${n.oob ? " oob" : ""}"><span>${esc(n.kind)}: ${esc(label)}${esc(note)}</span></div>`);
    }
    parts.push(`</div>`);
  }

  parts.push(`<div class="inspector-section"><div class="section-label">Arguments</div>`);
  parts.push(`<pre class="code-block">${esc(JSON.stringify(call.args || {}, null, 2))}</pre></div>`);

  els.inspectorBody.innerHTML = parts.join("");
}

function closeInspector() {
  state.selectedCallId = null;
  els.inspector.classList.add("hidden");
  els.canvas.querySelectorAll("tr.selected").forEach((r) => r.classList.remove("selected"));
}

function updateStatePill(hasPending) {
  if (!state.sseConnected) {
    els.statePill.textContent = "Disconnected";
    els.statePill.className = "state-pill danger";
  } else if (hasPending) {
    els.statePill.textContent = "Running";
    els.statePill.className = "state-pill warn";
  } else {
    els.statePill.className = "state-pill hidden";
  }
}

function connectSSE() {
  const es = new EventSource("/api/events");
  es.onopen = () => {
    state.sseConnected = true;
    renderReport();
  };
  es.onerror = () => {
    state.sseConnected = false;
    updateStatePill(false);
  };
  es.addEventListener("session_updated", async (e) => {
    try {
      const msg = JSON.parse(e.data);
      await loadSessions();
      if (state.followLatest && msg.session_id) {
        state.selectedSessionId = msg.session_id;
        renderSessionList();
        await loadAudit();
      } else if (msg.session_id === state.selectedSessionId) {
        await loadAudit();
      }
    } catch {
      // Ignore malformed SSE event
    }
  });
  es.addEventListener("sessions_changed", async (e) => {
    try {
      const msg = JSON.parse(e.data);
      await loadSessions();
      if (state.followLatest && msg.latest_session_id) {
        state.selectedSessionId = msg.latest_session_id;
        renderSessionList();
        await loadAudit();
      }
    } catch {
      // Ignore malformed SSE event
    }
  });
}

function filterCalls(calls) {
  if (!state.textFilter) return calls;
  const q = state.textFilter;
  return calls.filter((c) => {
    if ((c.tool_name || "").toLowerCase().includes(q)) return true;
    if ((c.args_summary || "").toLowerCase().includes(q)) return true;
    if ((c.file_accesses || []).some((f) => (f.path_resolved || f.path_raw || "").toLowerCase().includes(q))) return true;
    if ((c.network_accesses || []).some((n) => `${n.url || ""} ${n.query || ""} ${n.domain || ""}`.toLowerCase().includes(q))) return true;
    return false;
  });
}

function relPath(path, root) {
  if (!root || !path) return path;
  const prefix = root.endsWith("/") ? root : `${root}/`;
  return path.startsWith(prefix) ? path.slice(prefix.length) : path;
}

function shortenSummary(text, root) {
  if (!root || !text) return text;
  const prefix = root.endsWith("/") ? root : `${root}/`;
  return text.startsWith(prefix) ? text.slice(prefix.length) : text;
}

function oneLine(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}

function parseLines(raw) {
  return raw.split("\n").map((s) => s.trim()).filter(Boolean);
}

function formatRelativeTime(mtimeNs) {
  if (!mtimeNs) return "";
  const secs = Math.max(0, Math.floor(Date.now() / 1000 - mtimeNs / 1e9));
  if (secs < 60) return `${secs}s`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h`;
  return `${Math.floor(hrs / 24)}d`;
}

function esc(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

init();
