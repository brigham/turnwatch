const state = {
  sessions: [],
  selectedSessionId: null,
  followLatest: true,
  harnessFilter: "",
  activeView: "timeline",
  fileModeFilter: "all",
  permFilter: "all",
  lastOnly: true,
  rollup: true,
  textFilter: "",
  selectedCategories: new Set(),
  selectedTools: new Set(),
  rootOverride: "",
  checkOobPaths: true,
  includeOutputs: false,
  includeThinking: false,
  presets: ["package-managers"],
  availablePresets: {},
  customDomains: [],
  flagSearches: [],
  report: null,
  selectedCallId: null,
  selectedFilePath: null,
  collapsedTurns: new Set(),
  activeTurnIndex: null,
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
  viewTimeline: document.getElementById("view-timeline"),
  viewFiles: document.getElementById("view-files"),
  viewPermissions: document.getElementById("view-permissions"),
  scopeLast: document.getElementById("scope-last"),
  scopeAll: document.getElementById("scope-all"),
  rollupToggle: document.getElementById("rollup-toggle"),
  filterInput: document.getElementById("filter-input"),
  toolsBtn: document.getElementById("tools-btn"),
  toolsPopover: document.getElementById("tools-popover"),
  toolCatChecks: document.getElementById("tool-cat-checks"),
  toolNameChecks: document.getElementById("tool-name-checks"),
  clearTools: document.getElementById("clear-tools"),
  policyBtn: document.getElementById("policy-btn"),
  policyPopover: document.getElementById("policy-popover"),
  rootInput: document.getElementById("root-input"),
  oobPathsToggle: document.getElementById("oob-paths-toggle"),
  includeOutputsToggle: document.getElementById("include-outputs-toggle"),
  includeThinkingToggle: document.getElementById("include-thinking-toggle"),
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

  for (const btn of [els.viewTimeline, els.viewFiles, els.viewPermissions]) {
    btn.addEventListener("click", () => {
      state.activeView = btn.dataset.view;
      els.viewTimeline.classList.toggle("active", state.activeView === "timeline");
      els.viewFiles.classList.toggle("active", state.activeView === "files");
      els.viewPermissions.classList.toggle("active", state.activeView === "permissions");
      closeInspector();
      renderReport();
    });
  }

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

  els.toolsBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    els.policyPopover.classList.add("hidden");
    els.policyBtn.setAttribute("aria-expanded", "false");
    const closed = els.toolsPopover.classList.toggle("hidden");
    els.toolsBtn.setAttribute("aria-expanded", String(!closed));
  });

  els.clearTools.addEventListener("click", () => {
    state.selectedCategories.clear();
    state.selectedTools.clear();
    updateToolsButton();
    renderReport();
  });

  els.policyBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    els.toolsPopover.classList.add("hidden");
    els.toolsBtn.setAttribute("aria-expanded", "false");
    const open = els.policyPopover.classList.toggle("hidden");
    els.policyBtn.setAttribute("aria-expanded", String(!open));
  });

  document.addEventListener("click", (e) => {
    if (!els.policyPopover.contains(e.target) && e.target !== els.policyBtn) {
      els.policyPopover.classList.add("hidden");
      els.policyBtn.setAttribute("aria-expanded", "false");
    }
    if (!els.toolsPopover.contains(e.target) && e.target !== els.toolsBtn) {
      els.toolsPopover.classList.add("hidden");
      els.toolsBtn.setAttribute("aria-expanded", "false");
    }
  });

  els.applyPolicy.addEventListener("click", async () => {
    state.rootOverride = els.rootInput.value.trim();
    state.checkOobPaths = els.oobPathsToggle.checked;
    state.includeOutputs = els.includeOutputsToggle.checked;
    state.includeThinking = els.includeThinkingToggle.checked;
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
      els.toolsPopover.classList.add("hidden");
      return;
    }
    const tag = e.target?.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (e.key === "[" || e.key === "]") {
      stepTurn(e.key === "]" ? 1 : -1);
    }
  });

  els.canvas.addEventListener("scroll", syncActiveTurnOnScroll, { passive: true });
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
  state.includeOutputs = Boolean(d.include_outputs);
  state.includeThinking = Boolean(d.include_thinking);
  state.presets = d.allowed_domain_presets || ["package-managers"];
  state.customDomains = d.allowed_domains || [];
  state.flagSearches = d.flagged_search_patterns || [];
  state.rollup = d.rollup_subagents !== false;

  els.rootInput.value = state.rootOverride;
  els.oobPathsToggle.checked = state.checkOobPaths;
  els.includeOutputsToggle.checked = state.includeOutputs;
  els.includeThinkingToggle.checked = state.includeThinking;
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
      state.collapsedTurns.clear();
      state.selectedCategories.clear();
      state.selectedTools.clear();
      state.activeTurnIndex = null;
      updateToolsButton();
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
  params.set("include_outputs", state.includeOutputs ? "1" : "0");
  params.set("include_thinking", state.includeThinking ? "1" : "0");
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
  populateToolsPopover(primary, byId);

  const shortTitle = primary.cwd
    ? primary.cwd.split("/").filter(Boolean).pop()
    : (primary.title || primary.native_id);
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
  if (primary.permission_mode) parts.push(`<span>Permissions <strong class="mono">${esc(primary.permission_mode)}</strong></span>`);
  const sessUsage = sumTurnUsage(primary.turns || []);
  const sessUsageStr = formatUsageShort(sessUsage);
  if (sessUsageStr) parts.push(`<span>Tokens <strong class="mono">${esc(sessUsageStr)}</strong></span>`);
  parts.push(`</div>`);

  if (!primary.turns || primary.turns.length === 0) {
    parts.push(`<div class="empty-state">No human turns recorded in this session.</div>`);
    els.canvas.innerHTML = parts.join("");
    return;
  }

  if (state.activeView === "files") {
    renderFilesView(parts, primary, byId, root);
    return;
  }

  if (state.activeView === "permissions") {
    renderPermissionsView(parts, primary, byId, root);
    return;
  }

  const callLookup = new Map();
  const msgLookup = new Map();
  const isFiltered = hasActiveFilter();

  // Pre-evaluate matching turns when a filter is active so non-matching turns are hidden
  const renderedTurns = [];
  for (const turn of primary.turns) {
    const res = buildTurnRender(turn, byId, root, callLookup, msgLookup);
    if (!isFiltered || res.hasMatch) {
      renderedTurns.push(res);
    }
  }

  const multiTurn = !state.lastOnly && primary.turns.length > 1;
  const visibleTurns = renderedTurns.map((r) => r.turn);

  if (multiTurn) {
    if (
      visibleTurns.length > 0 &&
      (state.activeTurnIndex == null ||
        !visibleTurns.some((t) => t.turn_index === state.activeTurnIndex))
    ) {
      state.activeTurnIndex = visibleTurns[0].turn_index;
    }
    parts.unshift(
      renderTurnNavBar(renderedTurns, primary.turns.length, isFiltered)
    );
  }

  if (renderedTurns.length === 0) {
    parts.push(`<div class="empty-state">No turns match the current filter.</div>`);
  } else {
    for (const r of renderedTurns) {
      parts.push(renderTurnSection(r, multiTurn, isFiltered));
    }
  }

  els.canvas.innerHTML = parts.join("");

  if (multiTurn) {
    bindTurnNavBar(visibleTurns);
  }

  // Bind row clicks for the inspector
  els.canvas.querySelectorAll("tr[data-call-id]").forEach((row) => {
    row.addEventListener("click", () => {
      const id = row.dataset.callId;
      const call = callLookup.get(id);
      if (call) openInspector(call);
    });
  });

  els.canvas.querySelectorAll("tr[data-msg-id]").forEach((row) => {
    row.addEventListener("click", () => {
      const id = row.dataset.msgId;
      const msg = msgLookup.get(id);
      if (msg) openMessageInspector(msg);
    });
  });

  if (state.selectedCallId && callLookup.has(state.selectedCallId)) {
    openInspector(callLookup.get(state.selectedCallId));
  }
}

function hasActiveFilter() {
  return Boolean(
    state.textFilter ||
    state.selectedCategories.size > 0 ||
    state.selectedTools.size > 0
  );
}

function buildTurnRender(turn, byId, root, callLookup, msgLookup) {
  const s = turn.summary || {};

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
  const turnMsgs = turn.assistant_messages || [];
  for (const m of turnMsgs) msgLookup.set(m.id, m);

  const mainCalls = filterCalls(turn.tool_calls || []);
  const subGroups = subSessions
    .map((sub) => ({
      sub,
      calls: filterCalls((sub.turns || []).flatMap((st) => st.tool_calls || [])),
    }))
    .filter((g) => g.calls.length > 0);
  const matchedCallCount =
    mainCalls.length + subGroups.reduce((sum, g) => sum + g.calls.length, 0);

  const maxMainSeq = (turn.tool_calls || []).reduce((mx, c) => Math.max(mx, c.seq || 0), 0);
  const visibleMsgs = state.includeThinking
    ? turnMsgs
    : turnMsgs.filter((m) => m.kind !== "thinking");
  const lastRespIdx = visibleMsgs.findLastIndex(
    (m) => m.kind !== "thinking" && m.after_tool_seq >= maxMainSeq && m.phase !== "commentary"
  );
  let finalMsg = null;
  let inlineMsgs = [];
  if (lastRespIdx !== -1) {
    finalMsg = visibleMsgs[lastRespIdx];
    inlineMsgs = visibleMsgs.filter((_, idx) => idx !== lastRespIdx);
  } else {
    inlineMsgs = visibleMsgs;
  }

  const toolFilterOnly =
    !state.textFilter &&
    (state.selectedCategories.size > 0 || state.selectedTools.size > 0);

  if (state.textFilter) {
    inlineMsgs = inlineMsgs.filter((m) => (m.text || "").toLowerCase().includes(state.textFilter));
  } else if (toolFilterOnly) {
    inlineMsgs = [];
  }

  const finalMsgMatches =
    Boolean(finalMsg) &&
    !toolFilterOnly &&
    (!state.textFilter || (finalMsg.text || "").toLowerCase().includes(state.textFilter));

  const oobSet = new Set(s.oob_paths || []);
  const fileRows = [];
  for (const p of s.files_written || []) fileRows.push({ mode: "W", path: p, oob: oobSet.has(p) });
  for (const p of s.files_read || []) {
    if (!(s.files_written || []).includes(p)) fileRows.push({ mode: "R", path: p, oob: oobSet.has(p) });
  }
  const filteredFiles = state.textFilter
    ? fileRows.filter((r) => r.path.toLowerCase().includes(state.textFilter))
    : (toolFilterOnly ? [] : fileRows);

  const promptMatches =
    Boolean(state.textFilter) &&
    (turn.prompt_text || "").toLowerCase().includes(state.textFilter);

  const hasMatch = toolFilterOnly
    ? matchedCallCount > 0
    : (matchedCallCount > 0 || inlineMsgs.length > 0 || finalMsgMatches || filteredFiles.length > 0 || promptMatches);

  return {
    turn,
    summary: s,
    root,
    allCalls,
    mainCalls,
    subGroups,
    matchedCallCount,
    inlineMsgs,
    finalMsg: finalMsgMatches ? finalMsg : null,
    filteredFiles,
    hasMatch,
  };
}

function renderTurnSection(r, collapsible, isFiltered) {
  const { turn, summary: s, root, allCalls, mainCalls, subGroups, matchedCallCount, inlineMsgs, finalMsg, filteredFiles } = r;

  const counts = [];
  const totalCalls = s.tool_call_count || 0;
  if (isFiltered) {
    counts.push(`<strong>${matchedCallCount}</strong> / ${totalCalls} calls`);
  } else {
    counts.push(`${totalCalls} calls`);
  }
  if (s.files_written?.length) counts.push(`${s.files_written.length} written`);
  if (s.subagent_count) counts.push(`${s.subagent_count} subagent${s.subagent_count === 1 ? "" : "s"}`);
  const uShort = formatUsageShort(s.usage);
  if (uShort) counts.push(`<span class="mono">${esc(uShort)}</span>`);
  if (s.oob_paths?.length) counts.push(`<span class="count-danger">${s.oob_paths.length} OOB path</span>`);
  if (s.flagged_search_count) counts.push(`<span class="count-danger">${s.flagged_search_count} flagged search</span>`);
  else if (s.oob_network_count) counts.push(`<span class="count-warn">${s.oob_network_count} external net</span>`);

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

  const isCollapsed = collapsible && state.collapsedTurns.has(turn.id);
  const html = [];
  html.push(`<section class="turn${isCollapsed ? " collapsed" : ""}" data-turn-id="${esc(turn.id)}" data-turn-index="${turn.turn_index}">`);
  html.push(`
    <div class="turn-header${collapsible ? " collapsible" : ""}" data-toggle-turn="${esc(turn.id)}">
      <div class="turn-title-wrap">
        ${collapsible ? `<span class="turn-chevron">${isCollapsed ? "▸" : "▾"}</span>` : ""}
        <h2 class="turn-prompt">Turn ${turn.turn_index}: ${esc(oneLine(turn.prompt_text) || "(empty prompt)")}</h2>
      </div>
      <div class="turn-counts">${counts.join(" · ")}</div>
    </div>
  `);
  html.push(`<div class="turn-body${isCollapsed ? " hidden" : ""}">`);

  if (flags.length > 0 && !isFiltered) {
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

  if (filteredFiles.length > 0) {
    html.push(`<div class="files-section">`);
    html.push(`<div class="section-label">Files (${filteredFiles.length})</div>`);
    html.push(`<div class="file-list">`);
    for (const fr of filteredFiles) {
      const display = fr.oob ? fr.path : relPath(fr.path, root);
      html.push(`
        <div class="file-row mono${fr.oob ? " oob" : ""}">
          <span class="file-mode">${fr.mode}</span>
          <span>${esc(display)}</span>
        </div>
      `);
    }
    html.push(`</div></div>`);
  }

  // Merge mainCalls and inlineMsgs chronologically using after_tool_seq
  const timelineItems = [];
  for (const c of mainCalls) {
    timelineItems.push({ kind: "call", sortToolSeq: c.seq, sortSub: 1, seq: c.seq, item: c });
  }
  for (const m of inlineMsgs) {
    timelineItems.push({ kind: "msg", sortToolSeq: m.after_tool_seq, sortSub: 2, seq: m.seq, item: m });
  }
  timelineItems.sort((a, b) =>
    a.sortToolSeq !== b.sortToolSeq
      ? a.sortToolSeq - b.sortToolSeq
      : (a.sortSub !== b.sortSub ? a.sortSub - b.sortSub : a.seq - b.seq)
  );

  if (timelineItems.length > 0 || subGroups.length > 0) {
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
    for (const entry of timelineItems) {
      if (entry.kind === "call") {
        html.push(renderCallRow(entry.item, false, root));
      } else {
        const m = entry.item;
        const label = m.kind === "thinking" ? "thinking" : (m.phase || "agent");
        html.push(`
          <tr class="msg-row" data-msg-id="${esc(m.id)}">
            <td class="col-seq mono"></td>
            <td class="col-tool">${esc(label)}</td>
            <td title="${esc(m.text)}">${esc(oneLine(m.text))}</td>
            <td class="col-status"></td>
          </tr>
        `);
      }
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

  if (finalMsg) {
    html.push(`
      <div class="final-response">
        <div class="final-response-label">Response</div>
        <div>${esc(finalMsg.text)}</div>
      </div>
    `);
  }

  html.push(`</div></section>`);
  return html.join("");
}

function renderTurnNavBar(renderedTurns, totalTurnCount, isFiltered) {
  const turns = renderedTurns.map((r) => r.turn);
  const allCollapsed = turns.length > 0 && turns.every((t) => state.collapsedTurns.has(t.id));
  const opts = renderedTurns
    .map((r) => {
      const t = r.turn;
      const sm = t.summary || {};
      const badges = [];
      if (sm.oob_paths?.length) badges.push(`${sm.oob_paths.length} OOB`);
      if (sm.flagged_search_count) badges.push(`${sm.flagged_search_count} flagged`);
      if (sm.denied_count) badges.push(`${sm.denied_count} denied`);
      const suffix = badges.length ? ` [${badges.join(", ")}]` : "";
      const prompt = oneLine(t.prompt_text || "(empty)").slice(0, 60);
      const sel = t.turn_index === state.activeTurnIndex ? " selected" : "";
      const countText = isFiltered
        ? `${r.matchedCallCount}/${sm.tool_call_count || 0} calls`
        : `${sm.tool_call_count || 0} calls`;
      return `<option value="${t.turn_index}"${sel}>Turn ${t.turn_index}/${totalTurnCount} (${countText})${esc(suffix)} — ${esc(prompt)}</option>`;
    })
    .join("");

  const matchLabel = isFiltered
    ? `<span class="touch-meta">${renderedTurns.length} of ${totalTurnCount} turns</span>`
    : "";

  return `
    <div class="turn-nav-bar" id="turn-nav-bar">
      <div class="turn-nav-group">
        <button type="button" class="btn" id="turn-first" title="First turn"${turns.length === 0 ? " disabled" : ""}>First</button>
        <button type="button" class="btn" id="turn-prev" title="Previous turn ([)"${turns.length === 0 ? " disabled" : ""}>Prev</button>
        <select class="turn-select" id="turn-select" aria-label="Jump to turn"${turns.length === 0 ? " disabled" : ""}>${opts || "<option>No matching turns</option>"}</select>
        <button type="button" class="btn" id="turn-next" title="Next turn (])"${turns.length === 0 ? " disabled" : ""}>Next</button>
        <button type="button" class="btn" id="turn-last" title="Last turn"${turns.length === 0 ? " disabled" : ""}>Last</button>
        ${matchLabel}
      </div>
      <button type="button" class="btn" id="toggle-all-turns"${turns.length === 0 ? " disabled" : ""}>${allCollapsed ? "Expand all" : "Collapse all"}</button>
    </div>
  `;
}

function bindTurnNavBar(turns) {
  const select = document.getElementById("turn-select");
  const firstBtn = document.getElementById("turn-first");
  const prevBtn = document.getElementById("turn-prev");
  const nextBtn = document.getElementById("turn-next");
  const lastBtn = document.getElementById("turn-last");
  const toggleAllBtn = document.getElementById("toggle-all-turns");

  if (select) {
    select.addEventListener("change", () => jumpToTurn(Number(select.value)));
  }
  if (firstBtn) firstBtn.addEventListener("click", () => jumpToTurn(turns[0].turn_index));
  if (prevBtn) prevBtn.addEventListener("click", () => stepTurn(-1));
  if (nextBtn) nextBtn.addEventListener("click", () => stepTurn(1));
  if (lastBtn) lastBtn.addEventListener("click", () => jumpToTurn(turns[turns.length - 1].turn_index));

  if (toggleAllBtn) {
    toggleAllBtn.addEventListener("click", () => {
      const allCollapsed = turns.every((t) => state.collapsedTurns.has(t.id));
      if (allCollapsed) {
        for (const t of turns) state.collapsedTurns.delete(t.id);
      } else {
        for (const t of turns) state.collapsedTurns.add(t.id);
      }
      els.canvas.querySelectorAll("section.turn[data-turn-id]").forEach((sec) => {
        const tid = sec.dataset.turnId;
        const collapsed = state.collapsedTurns.has(tid);
        sec.classList.toggle("collapsed", collapsed);
        const body = sec.querySelector(".turn-body");
        if (body) body.classList.toggle("hidden", collapsed);
        const chev = sec.querySelector(".turn-chevron");
        if (chev) chev.textContent = collapsed ? "▸" : "▾";
      });
      toggleAllBtn.textContent = allCollapsed ? "Collapse all" : "Expand all";
    });
  }

  els.canvas.querySelectorAll(".turn-header.collapsible[data-toggle-turn]").forEach((hdr) => {
    hdr.addEventListener("click", () => {
      const tid = hdr.dataset.toggleTurn;
      const sec = hdr.closest("section.turn");
      if (!sec) return;
      const nowCollapsed = !state.collapsedTurns.has(tid);
      if (nowCollapsed) state.collapsedTurns.add(tid);
      else state.collapsedTurns.delete(tid);
      sec.classList.toggle("collapsed", nowCollapsed);
      const body = sec.querySelector(".turn-body");
      if (body) body.classList.toggle("hidden", nowCollapsed);
      const chev = sec.querySelector(".turn-chevron");
      if (chev) chev.textContent = nowCollapsed ? "▸" : "▾";
      if (toggleAllBtn) {
        const allCollapsed = turns.every((t) => state.collapsedTurns.has(t.id));
        toggleAllBtn.textContent = allCollapsed ? "Expand all" : "Collapse all";
      }
    });
  });
}

function stepTurn(delta) {
  if (state.lastOnly || state.activeView !== "timeline") return;
  const visible = Array.from(
    els.canvas.querySelectorAll("section.turn[data-turn-index]")
  ).map((el) => Number(el.dataset.turnIndex));
  if (visible.length <= 1) return;
  const curIdx = visible.indexOf(state.activeTurnIndex);
  const nextPos = Math.max(0, Math.min(visible.length - 1, (curIdx === -1 ? 0 : curIdx) + delta));
  jumpToTurn(visible[nextPos]);
}

function jumpToTurn(turnIndex) {
  state.activeTurnIndex = turnIndex;
  const select = document.getElementById("turn-select");
  if (select) select.value = String(turnIndex);

  const sec = els.canvas.querySelector(`section.turn[data-turn-index="${turnIndex}"]`);
  if (!sec) return;
  const tid = sec.dataset.turnId;
  if (tid && state.collapsedTurns.has(tid)) {
    state.collapsedTurns.delete(tid);
    sec.classList.remove("collapsed");
    const body = sec.querySelector(".turn-body");
    if (body) body.classList.remove("hidden");
    const chev = sec.querySelector(".turn-chevron");
    if (chev) chev.textContent = "▾";
  }
  sec.scrollIntoView({ behavior: "smooth", block: "start" });
}

function syncActiveTurnOnScroll() {
  const select = document.getElementById("turn-select");
  if (!select) return;
  const canvasTop = els.canvas.getBoundingClientRect().top + 56;
  const sections = els.canvas.querySelectorAll("section.turn[data-turn-index]");
  let current = null;
  for (const sec of sections) {
    if (sec.getBoundingClientRect().top <= canvasTop) {
      current = Number(sec.dataset.turnIndex);
    } else {
      break;
    }
  }
  if (current == null && sections.length > 0) {
    current = Number(sections[0].dataset.turnIndex);
  }
  if (current != null && current !== state.activeTurnIndex) {
    state.activeTurnIndex = current;
    select.value = String(current);
  }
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
  if (c.permission_decision === "denied") return `<span class="status-oob">Denied</span>`;
  if (c.permission_decision === "escalated" || c.sandboxed === false) return `<span class="status-warn">Escalated</span>`;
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
  if (call.sandboxed != null) parts.push(`<span class="kv-key">Sandboxed</span><span class="kv-val mono">${call.sandboxed ? "yes" : "no (unsandboxed)"}</span>`);
  if (call.permission_decision) parts.push(`<span class="kv-key">Permission</span><span class="kv-val mono">${esc(call.permission_decision)}</span>`);
  if (call.permission_reason) parts.push(`<span class="kv-key">Reason</span><span class="kv-val">${esc(call.permission_reason)}</span>`);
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

  if (call.output_text) {
    parts.push(`<div class="inspector-section"><div class="section-label">Output</div>`);
    parts.push(`<pre class="code-block">${esc(call.output_text)}</pre></div>`);
  }

  els.inspectorBody.innerHTML = parts.join("");
}

function openMessageInspector(msg) {
  state.selectedCallId = null;
  state.selectedFilePath = null;
  els.inspector.classList.remove("hidden");
  els.inspectorTitle.textContent =
    msg.kind === "thinking"
      ? "Thinking"
      : (msg.phase ? `Agent (${msg.phase})` : "Agent message");
  els.canvas.querySelectorAll("tr.selected").forEach((r) => r.classList.remove("selected"));
  const row = els.canvas.querySelector(`tr[data-msg-id="${CSS.escape(msg.id)}"]`);
  if (row) row.classList.add("selected");

  const parts = [];
  parts.push(`<div class="kv-grid">`);
  parts.push(`<span class="kv-key">Message</span><span class="kv-val mono">#${msg.seq}</span>`);
  parts.push(`<span class="kv-key">After tool</span><span class="kv-val mono">#${msg.after_tool_seq}</span>`);
  if (msg.phase) parts.push(`<span class="kv-key">Phase</span><span class="kv-val mono">${esc(msg.phase)}</span>`);
  if (msg.created_at) parts.push(`<span class="kv-key">Time</span><span class="kv-val mono">${esc(msg.created_at)}</span>`);
  parts.push(`</div>`);
  parts.push(`<div class="inspector-section"><div class="section-label">Text</div>`);
  parts.push(`<pre class="code-block">${esc(msg.text || "")}</pre></div>`);
  els.inspectorBody.innerHTML = parts.join("");
}

function closeInspector() {
  state.selectedCallId = null;
  state.selectedFilePath = null;
  els.inspector.classList.add("hidden");
  els.canvas.querySelectorAll("tr.selected").forEach((r) => r.classList.remove("selected"));
}

function renderPermissionsView(headerParts, primary, byId, root) {
  const rows = [];
  const callLookup = new Map();

  for (const turn of primary.turns) {
    const groups = [{ label: null, calls: turn.tool_calls || [] }];
    if (state.rollup) {
      for (const subId of turn.subagent_session_ids || []) {
        const sub = byId.get(subId);
        if (!sub) continue;
        groups.push({
          label: sub.native_id,
          calls: (sub.turns || []).flatMap((st) => st.tool_calls || []),
        });
      }
    }
    for (const { label: subLabel, calls } of groups) {
      for (const call of calls) {
        if (!matchesToolFilter(call)) continue;
        const isDenied = call.permission_decision === "denied";
        const isEscalated = !isDenied && (call.permission_decision === "escalated" || call.sandboxed === false);
        const isSandboxed = call.sandboxed === true && !isDenied && !isEscalated;
        if (!isDenied && !isEscalated && !isSandboxed && !call.permission_decision) continue;
        callLookup.set(call.id, call);
        rows.push({ turnIndex: turn.turn_index, subagent: subLabel, call, isDenied, isEscalated, isSandboxed });
      }
    }
  }

  // Sort: denied first, then escalated, then sandboxed/allowed
  rows.sort((a, b) => {
    const rank = (r) => (r.isDenied ? 0 : r.isEscalated ? 1 : 2);
    if (rank(a) !== rank(b)) return rank(a) - rank(b);
    return a.call.seq - b.call.seq;
  });

  const deniedCount = rows.filter((r) => r.isDenied).length;
  const escalatedCount = rows.filter((r) => r.isEscalated).length;
  const sandboxedCount = rows.filter((r) => r.isSandboxed).length;

  const filtered = rows.filter((r) => {
    if (state.permFilter === "escalated" && !r.isEscalated) return false;
    if (state.permFilter === "denied" && !r.isDenied) return false;
    if (state.permFilter === "sandboxed" && !r.isSandboxed) return false;
    if (state.textFilter) {
      const q = state.textFilter;
      const hay = `${r.call.tool_name} ${r.call.args_summary || ""} ${r.call.permission_reason || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const stats = [
    `${rows.length} permission-tracked call${rows.length === 1 ? "" : "s"}`,
    escalatedCount ? `<span class="count-warn">${escalatedCount} escalated</span>` : "0 escalated",
    deniedCount ? `<span class="count-danger">${deniedCount} denied</span>` : "0 denied",
    `${sandboxedCount} sandboxed`,
  ];

  const tabs = [
    { id: "all", label: `All (${rows.length})` },
    { id: "escalated", label: `Escalated (${escalatedCount})` },
    { id: "denied", label: `Denied (${deniedCount})` },
    { id: "sandboxed", label: `Sandboxed (${sandboxedCount})` },
  ];

  const parts = [...headerParts];
  parts.push(`
    <div class="files-toolbar">
      <div class="files-stats">${stats.join(" · ")}</div>
      <div class="filter-tabs" role="tablist" aria-label="Filter permission events">
        ${tabs
          .map(
            (t) =>
              `<button type="button" class="filter-tab${state.permFilter === t.id ? " active" : ""}" data-perm-filter="${t.id}">${esc(t.label)}</button>`
          )
          .join("")}
      </div>
    </div>
  `);

  if (filtered.length === 0) {
    parts.push(`<div class="empty-state">No permission or sandbox events match the current filter.</div>`);
    els.canvas.innerHTML = parts.join("");
  } else {
    parts.push(`
      <table class="calls-table">
        <thead>
          <tr>
            <th class="col-seq">#</th>
            <th class="col-tool">Tool</th>
            <th>Command / Summary</th>
            <th class="col-tools">Reason</th>
            <th class="col-status">Decision</th>
          </tr>
        </thead>
        <tbody>
    `);
    for (const r of filtered) {
      const c = r.call;
      const selected = c.id === state.selectedCallId ? " selected" : "";
      const summary = shortenSummary(c.args_summary || "", root);
      const stateHtml = r.isDenied
        ? `<span class="status-oob">Denied</span>`
        : r.isEscalated
          ? `<span class="status-warn">Escalated</span>`
          : r.isSandboxed
            ? `<span class="touch-meta">Sandboxed</span>`
            : `<span class="touch-meta">${esc(c.permission_decision || "")}</span>`;
      parts.push(`
        <tr class="${selected}" data-call-id="${esc(c.id)}">
          <td class="col-seq mono">#${c.seq}</td>
          <td class="col-tool mono">${esc(c.tool_name)}</td>
          <td class="mono" title="${esc(c.args_summary || "")}">${esc(summary)}</td>
          <td class="col-tools" title="${esc(c.permission_reason || "")}">${esc(c.permission_reason || "")}</td>
          <td class="col-status">${stateHtml}</td>
        </tr>
      `);
    }
    parts.push(`</tbody></table>`);
    els.canvas.innerHTML = parts.join("");
  }

  els.canvas.querySelectorAll("button[data-perm-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.permFilter = btn.dataset.permFilter;
      renderReport();
    });
  });

  els.canvas.querySelectorAll("tr[data-call-id]").forEach((row) => {
    row.addEventListener("click", () => {
      const call = callLookup.get(row.dataset.callId);
      if (call) openInspector(call);
    });
  });

  if (state.selectedCallId && callLookup.has(state.selectedCallId)) {
    openInspector(callLookup.get(state.selectedCallId));
  }
}

const WRITE_MODES = new Set(["write", "create", "delete", "rename"]);

function renderFilesView(headerParts, primary, byId, root) {
  const byPath = new Map();

  for (const turn of primary.turns) {
    const groups = [{ label: null, calls: turn.tool_calls || [] }];
    if (state.rollup) {
      for (const subId of turn.subagent_session_ids || []) {
        const sub = byId.get(subId);
        if (!sub) continue;
        const subCalls = (sub.turns || []).flatMap((st) => st.tool_calls || []);
        groups.push({ label: sub.native_id, calls: subCalls });
      }
    }

    for (const { label: subLabel, calls } of groups) {
      for (const call of calls) {
        if (!matchesToolFilter(call)) continue;
        for (const fa of call.file_accesses || []) {
          const key = fa.path_resolved || fa.path_raw;
          if (!key) continue;
          let entry = byPath.get(key);
          if (!entry) {
            entry = {
              path: key,
              oob: false,
              oobReason: null,
              modeCounts: new Map(),
              tools: new Set(),
              turns: new Set(),
              touches: [],
              modified: false,
              hasExact: false,
            };
            byPath.set(key, entry);
          }
          if (fa.oob) {
            entry.oob = true;
            entry.oobReason = fa.oob_reason || entry.oobReason;
          }
          if (fa.confidence !== "inferred") entry.hasExact = true;
          if (WRITE_MODES.has(fa.mode)) entry.modified = true;
          entry.modeCounts.set(fa.mode, (entry.modeCounts.get(fa.mode) || 0) + 1);
          entry.tools.add(call.tool_name);
          entry.turns.add(turn.turn_index);
          entry.touches.push({
            turnIndex: turn.turn_index,
            subagent: subLabel,
            mode: fa.mode,
            confidence: fa.confidence || "exact",
            oob: fa.oob,
            call,
          });
        }
      }
    }
  }

  const allEntries = Array.from(byPath.values()).sort((a, b) => {
    if (a.oob !== b.oob) return a.oob ? -1 : 1;
    if (a.modified !== b.modified) return a.modified ? -1 : 1;
    return a.path.localeCompare(b.path);
  });

  const totalCount = allEntries.length;
  const modCount = allEntries.filter((e) => e.modified).length;
  const readOnlyCount = totalCount - modCount;
  const oobCount = allEntries.filter((e) => e.oob).length;

  const filtered = allEntries.filter((e) => {
    if (state.fileModeFilter === "modified" && !e.modified) return false;
    if (state.fileModeFilter === "read" && e.modified) return false;
    if (state.fileModeFilter === "oob" && !e.oob) return false;
    if (state.textFilter) {
      const q = state.textFilter;
      const inPath = e.path.toLowerCase().includes(q);
      const inTools = Array.from(e.tools).some((t) => t.toLowerCase().includes(q));
      if (!inPath && !inTools) return false;
    }
    return true;
  });

  const stats = [
    `${totalCount} file${totalCount === 1 ? "" : "s"}`,
    `${modCount} modified`,
    `${readOnlyCount} read-only`,
  ];
  if (oobCount > 0) {
    stats.push(`<span class="count-danger">${oobCount} OOB</span>`);
  }

  const tabs = [
    { id: "all", label: `All (${totalCount})` },
    { id: "modified", label: `Modified (${modCount})` },
    { id: "read", label: `Read only (${readOnlyCount})` },
  ];
  if (oobCount > 0 || state.fileModeFilter === "oob") {
    tabs.push({ id: "oob", label: `OOB (${oobCount})` });
  }

  const parts = [...headerParts];
  parts.push(`
    <div class="files-toolbar">
      <div class="files-stats">${stats.join(" · ")}</div>
      <div class="filter-tabs" role="tablist" aria-label="Filter files">
        ${tabs
          .map(
            (t) =>
              `<button type="button" class="filter-tab${state.fileModeFilter === t.id ? " active" : ""}" data-file-filter="${t.id}">${esc(t.label)}</button>`
          )
          .join("")}
      </div>
    </div>
  `);

  if (filtered.length === 0) {
    parts.push(`<div class="empty-state">No file accesses match the current filter.</div>`);
    els.canvas.innerHTML = parts.join("");
  } else {
    parts.push(`
      <table class="calls-table">
        <thead>
          <tr>
            <th>Path</th>
            <th class="col-modes">Access</th>
            <th class="col-tools">Tools</th>
            <th class="col-touches">Calls</th>
            <th class="col-status">State</th>
          </tr>
        </thead>
        <tbody>
    `);
    for (const e of filtered) {
      const display = e.oob ? e.path : relPath(e.path, root);
      const selected = e.path === state.selectedFilePath ? " selected" : "";
      const pathCls = e.oob ? "status-oob" : "";
      const stateHtml = e.oob
        ? `<span class="status-oob">OOB</span>`
        : (!e.hasExact ? `<span class="touch-meta">inferred</span>` : "");
      parts.push(`
        <tr class="${selected}" data-file-path="${esc(e.path)}">
          <td class="mono ${pathCls}" title="${esc(e.path)}">${esc(display)}</td>
          <td class="col-modes mono">${formatModeCounts(e.modeCounts)}</td>
          <td class="col-tools mono">${esc(Array.from(e.tools).join(", "))}</td>
          <td class="col-touches mono">${e.touches.length}</td>
          <td class="col-status">${stateHtml}</td>
        </tr>
      `);
    }
    parts.push(`</tbody></table>`);
    els.canvas.innerHTML = parts.join("");
  }

  els.canvas.querySelectorAll("button[data-file-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.fileModeFilter = btn.dataset.fileFilter;
      renderReport();
    });
  });

  els.canvas.querySelectorAll("tr[data-file-path]").forEach((row) => {
    row.addEventListener("click", () => {
      const entry = byPath.get(row.dataset.filePath);
      if (entry) openFileInspector(entry, root);
    });
  });

  if (state.selectedFilePath && byPath.has(state.selectedFilePath)) {
    openFileInspector(byPath.get(state.selectedFilePath), root);
  }
}

function formatModeCounts(modeCounts) {
  const order = ["create", "write", "delete", "rename", "read", "search", "list"];
  const labels = {
    create: ["C", "mode-write"],
    write: ["W", "mode-write"],
    delete: ["D", "mode-delete"],
    rename: ["M", "mode-write"],
    read: ["R", "mode-read"],
    search: ["S", "mode-read"],
    list: ["L", "mode-read"],
  };
  const out = [];
  for (const m of order) {
    const n = modeCounts.get(m);
    if (!n) continue;
    const [short, cls] = labels[m] || [m[0].toUpperCase(), "mode-read"];
    out.push(`<span class="${cls}">${short}${n > 1 ? `×${n}` : ""}</span>`);
  }
  return out.join(" ");
}

function openFileInspector(entry, root) {
  state.selectedFilePath = entry.path;
  state.selectedCallId = null;
  els.inspector.classList.remove("hidden");
  els.inspectorTitle.textContent = entry.path.split("/").pop() || entry.path;

  els.canvas.querySelectorAll("tr[data-file-path]").forEach((row) => {
    row.classList.toggle("selected", row.dataset.filePath === entry.path);
  });

  const parts = [];
  parts.push(`<div class="kv-grid">`);
  parts.push(`<span class="kv-key">Path</span><span class="kv-val mono">${esc(entry.path)}</span>`);
  if (!entry.oob && root) {
    parts.push(`<span class="kv-key">Relative</span><span class="kv-val mono">${esc(relPath(entry.path, root))}</span>`);
  }
  parts.push(`<span class="kv-key">Access</span><span class="kv-val mono">${formatModeCounts(entry.modeCounts)}</span>`);
  if (entry.oob) {
    parts.push(`<span class="kv-key">Out of bounds</span><span class="kv-val mono status-oob">${esc(entry.oobReason || "outside workspace")}</span>`);
  }
  parts.push(`</div>`);

  parts.push(`<div class="inspector-section"><div class="section-label">Activity (${entry.touches.length})</div>`);
  for (const t of entry.touches) {
    const c = t.call;
    const subTag = t.subagent ? ` · subagent ${t.subagent}` : "";
    const statusTag = c.status === "error" ? ` · <span class="status-error">error</span>` : "";
    const diffHtml = renderChangePreview(c, entry.path);
    parts.push(`
      <div class="touch-item">
        <div class="touch-header">
          <span class="mono"><strong>${esc(t.mode)}</strong> · #${c.seq} ${esc(c.tool_name)}</span>
          <span class="touch-meta">Turn ${t.turnIndex}${esc(subTag)}${statusTag}</span>
        </div>
        ${diffHtml}
      </div>
    `);
  }
  parts.push(`</div>`);

  els.inspectorBody.innerHTML = parts.join("");
}

function renderChangePreview(call, targetPath) {
  const args = call.args || {};
  const name = (call.tool_name || "").toLowerCase();

  // Claude Edit / Gemini replace: old_string -> new_string
  if (typeof args.old_string === "string" || typeof args.new_string === "string") {
    return renderSimpleDiff(args.old_string || "", args.new_string || "");
  }

  // Antigravity edit_file: Target/Replacement or Edits[]
  if (Array.isArray(args.Edits) && args.Edits.length > 0) {
    return args.Edits.map((ed) => renderSimpleDiff(ed.Target || "", ed.Replacement || "")).join("");
  }
  if (typeof args.Target === "string" || typeof args.Replacement === "string") {
    return renderSimpleDiff(args.Target || "", args.Replacement || "");
  }

  // Codex apply_patch
  if (name === "apply_patch" && typeof args.patch === "string") {
    const section = extractPatchForFile(args.patch, targetPath) || args.patch;
    return renderPatchText(section);
  }

  // Write / write_file: content preview
  const written = typeof args.content === "string" ? args.content : (typeof args.Content === "string" ? args.Content : null);
  if (written !== null) {
    const lines = written.split("\n");
    const preview = lines.slice(0, 20).join("\n");
    const more = lines.length > 20 ? `\n… (${lines.length - 20} more lines)` : "";
    return `<pre class="code-block">${esc(preview + more)}</pre>`;
  }

  // Read with line range
  if (args.offset != null || args.limit != null || args.StartLine != null || args.EndLine != null) {
    const range = args.StartLine != null
      ? `lines ${args.StartLine}–${args.EndLine ?? "end"}`
      : `offset ${args.offset ?? 1}, limit ${args.limit ?? "all"}`;
    return `<div class="touch-meta mono">${esc(range)}</div>`;
  }

  // Shell command preview for inferred file accesses
  if (call.category === "shell") {
    const cmd = args.command || args.CommandLine || args.cmd || "";
    if (typeof cmd === "string" && cmd.trim()) {
      const lines = cmd.trim().split("\n");
      const preview = lines.slice(0, 12).join("\n");
      const more = lines.length > 12 ? `\n… (${lines.length - 12} more lines)` : "";
      return `<pre class="code-block">${esc(preview + more)}</pre>`;
    }
  }

  return "";
}

function renderSimpleDiff(oldStr, newStr) {
  const lines = [];
  if (oldStr) {
    for (const l of oldStr.split("\n").slice(0, 25)) {
      lines.push(`<div class="diff-line diff-del">-${esc(l)}</div>`);
    }
  }
  if (newStr) {
    for (const l of newStr.split("\n").slice(0, 25)) {
      lines.push(`<div class="diff-line diff-add">+${esc(l)}</div>`);
    }
  }
  if (lines.length === 0) return "";
  return `<div class="diff-block">${lines.join("")}</div>`;
}

function renderPatchText(patch) {
  const rawLines = patch.split("\n").slice(0, 50);
  const html = rawLines.map((l) => {
    if (l.startsWith("+") && !l.startsWith("+++")) return `<div class="diff-line diff-add">${esc(l)}</div>`;
    if (l.startsWith("-") && !l.startsWith("---")) return `<div class="diff-line diff-del">${esc(l)}</div>`;
    if (l.startsWith("@@") || l.startsWith("*** ")) return `<div class="diff-line diff-hunk">${esc(l)}</div>`;
    return `<div class="diff-line">${esc(l)}</div>`;
  });
  return `<div class="diff-block">${html.join("")}</div>`;
}

function extractPatchForFile(patch, targetPath) {
  const lines = patch.split("\n");
  const base = targetPath.split("/").pop();
  let collecting = false;
  const out = [];
  for (const l of lines) {
    if (l.startsWith("*** Update File:") || l.startsWith("*** Add File:") || l.startsWith("*** Delete File:")) {
      const p = l.split(":", 2)[1]?.trim() || "";
      collecting = targetPath.endsWith(p) || (base && p.endsWith(base));
      if (collecting) out.push(l);
      continue;
    }
    if (l.startsWith("*** End Patch")) {
      if (collecting) break;
      continue;
    }
    if (collecting) out.push(l);
  }
  return out.length > 0 ? out.join("\n") : null;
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

function matchesToolFilter(c) {
  const hasCat = state.selectedCategories.size > 0;
  const hasTool = state.selectedTools.size > 0;
  if (!hasCat && !hasTool) return true;
  if (hasCat && state.selectedCategories.has(c.category)) return true;
  if (hasTool && state.selectedTools.has(c.tool_name)) return true;
  return false;
}

function updateToolsButton() {
  const total = state.selectedCategories.size + state.selectedTools.size;
  els.toolsBtn.textContent = total > 0 ? `Tools (${total})` : "Tools";
  els.toolsBtn.classList.toggle("active-filter", total > 0);
}

function populateToolsPopover(primary, byId) {
  const catCounts = new Map();
  const toolCounts = new Map();

  for (const turn of primary.turns || []) {
    const calls = [...(turn.tool_calls || [])];
    if (state.rollup) {
      for (const subId of turn.subagent_session_ids || []) {
        const sub = byId.get(subId);
        if (!sub) continue;
        for (const st of sub.turns || []) calls.push(...(st.tool_calls || []));
      }
    }
    for (const c of calls) {
      if (c.category) catCounts.set(c.category, (catCounts.get(c.category) || 0) + 1);
      if (c.tool_name) toolCounts.set(c.tool_name, (toolCounts.get(c.tool_name) || 0) + 1);
    }
  }

  const renderList = (container, countsMap, selectedSet, isMono) => {
    const sorted = Array.from(countsMap.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    if (sorted.length === 0) {
      container.innerHTML = `<div class="touch-meta">None in current view</div>`;
      return;
    }
    container.innerHTML = "";
    for (const [name, count] of sorted) {
      const label = document.createElement("label");
      label.className = "tool-check-row";
      const left = document.createElement("span");
      left.className = "tool-check-left";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = selectedSet.has(name);
      cb.addEventListener("change", () => {
        if (cb.checked) selectedSet.add(name);
        else selectedSet.delete(name);
        updateToolsButton();
        renderReport();
      });
      const text = document.createElement("span");
      text.className = "tool-check-name" + (isMono ? " mono" : "");
      text.textContent = name;
      left.append(cb, text);
      const cnt = document.createElement("span");
      cnt.className = "tool-check-count mono";
      cnt.textContent = String(count);
      label.append(left, cnt);
      container.appendChild(label);
    }
  };

  renderList(els.toolCatChecks, catCounts, state.selectedCategories, false);
  renderList(els.toolNameChecks, toolCounts, state.selectedTools, true);
  updateToolsButton();
}

function filterCalls(calls) {
  let out = calls;
  if (state.selectedCategories.size > 0 || state.selectedTools.size > 0) {
    out = out.filter(matchesToolFilter);
  }
  if (!state.textFilter) return out;
  const q = state.textFilter;
  return out.filter((c) => {
    if ((c.tool_name || "").toLowerCase().includes(q)) return true;
    if ((c.args_summary || "").toLowerCase().includes(q)) return true;
    if ((c.output_text || "").toLowerCase().includes(q)) return true;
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

function sumTurnUsage(turns) {
  const acc = { input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0, cost_usd: null };
  for (const t of turns) {
    const u = t.summary?.usage;
    if (!u) continue;
    acc.input_tokens += u.input_tokens || 0;
    acc.output_tokens += u.output_tokens || 0;
    acc.cache_read_tokens += u.cache_read_tokens || 0;
    acc.cache_write_tokens += u.cache_write_tokens || 0;
    acc.reasoning_tokens += u.reasoning_tokens || 0;
    if (u.cost_usd != null) acc.cost_usd = (acc.cost_usd || 0) + u.cost_usd;
  }
  return acc;
}

function formatUsageShort(u) {
  if (!u) return "";
  const totalIn = (u.input_tokens || 0) + (u.cache_read_tokens || 0) + (u.cache_write_tokens || 0);
  const out = u.output_tokens || 0;
  if (!totalIn && !out && !(u.cost_usd > 0)) return "";
  const parts = [];
  if (totalIn || out) parts.push(`${fmtTok(totalIn)} in / ${fmtTok(out)} out`);
  if (u.cost_usd > 0) parts.push(`$${u.cost_usd.toFixed(4)}`);
  return parts.join(" · ");
}

function fmtTok(n) {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(n);
}

init();
