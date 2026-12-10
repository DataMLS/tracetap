// tracetap viewer. Trace content is only ever set with textContent: traces can hold any text, including HTML.
"use strict";
(() => {
  const token = new URLSearchParams(location.search).get("t") || "";
  const $ = (s, el = document) => el.querySelector(s);
  const api = (path, params = {}) =>
    fetch(`${path}?${new URLSearchParams({ ...params, t: token })}`).then((r) => (r.ok ? r.json() : Promise.reject(r.status)));

  function h(tag, attrs = {}, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v);
    }
    for (const k of kids.flat()) if (k != null && k !== false) el.append(k instanceof Node ? k : document.createTextNode(String(k)));
    return el;
  }

  const fmtDur = (s) => {
    if (s == null) return "–";
    s = Math.round(s);
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  };
  const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
  const fmtNum = (n) => (n == null ? "–" : n >= 10000 ? `${(n / 1000).toFixed(0)}k` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n));
  const ago = (iso) => {
    if (!iso) return "";
    const d = (Date.now() - Date.parse(iso)) / 1000;
    if (d < 60) return "just now";
    if (d < 3600) return `${Math.floor(d / 60)}m ago`;
    if (d < 86400) return `${Math.floor(d / 3600)}h ago`;
    if (d < 86400 * 30) return `${Math.floor(d / 86400)}d ago`;
    return new Date(iso).toLocaleDateString();
  };
  const time = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "");
  const AGENTS = { "claude-code": "Claude Code", codex: "Codex", cursor: "Cursor", "gemini-cli": "Gemini CLI", opencode: "OpenCode", pi: "Pi", antigravity: "Antigravity" };
  const agentName = (a) => AGENTS[a] || a;

  let sessions = [], agentFilter = null, current = null;

  // ---------- session list ----------
  function renderList() {
    const q = $("#search").value.trim().toLowerCase();
    const shown = sessions.filter((s) =>
      (!agentFilter || s.agent === agentFilter) &&
      (!q || [s.title, s.first_user_prompt, s.repo_id, s.cwd].some((x) => (x || "").toLowerCase().includes(q))));
    const list = $("#list");
    list.replaceChildren(...shown.map((s) =>
      h("div", { class: `item${current && current.file === s.file && current.agent === s.agent ? " on" : ""}`, onclick: () => open(s) },
        h("div", { class: "t", text: s.title || s.first_user_prompt || s.session_id }),
        h("div", { class: "m" },
          h("span", { class: "badge", text: agentName(s.agent) }),
          h("span", { text: ago(s.started_at) }),
          h("span", { text: `${plural(s.num_turns ?? 0, "turn")} · ${plural(s.num_tool_calls ?? 0, "tool call")}` }),
          s.num_tool_errors ? h("span", { class: "badge err", text: plural(s.num_tool_errors, "error") }) : null))));
    if (!shown.length) list.append(h("div", { class: "empty", text: sessions.length ? "No matches" : "No sessions yet" }));
  }

  function renderAgents() {
    const present = [...new Set(sessions.map((s) => s.agent))];
    $("#agents").replaceChildren(
      h("button", { class: `chip${agentFilter ? "" : " on"}`, text: "All", onclick: () => { agentFilter = null; renderAgents(); renderList(); } }),
      ...present.map((a) => h("button", { class: `chip${agentFilter === a ? " on" : ""}`, text: agentName(a), onclick: () => { agentFilter = a; renderAgents(); renderList(); } })));
  }

  // ---------- one session ----------
  async function open(s) {
    current = s;
    renderList();
    const main = $("#main");
    main.replaceChildren(h("div", { class: "empty", text: "Loading…" }));
    let data;
    try { data = await api("/api/session", { agent: s.agent, day: s.day, file: s.file }); }
    catch { main.replaceChildren(h("div", { class: "empty", text: "Couldn't load this session" })); return; }
    renderSession(data);
  }

  function renderSession(d) {
    const s = d.session;
    const commits = s.session_commits || [];
    const head = h("div", { class: "head" },
      h("h1", { text: s.title || s.first_user_prompt || s.session_id }),
      h("div", { class: "meta" },
        h("span", {}, h("b", { text: agentName(s.agent) }), s.model ? ` · ${s.model}` : ""),
        s.repo_id ? h("span", { class: "mono", text: s.repo_id }) : s.cwd ? h("span", { class: "mono", text: s.cwd }) : null,
        s.git_branch ? h("span", { class: "mono", text: `⎇ ${s.git_branch}` }) : null,
        h("span", { text: `${new Date(s.started_at).toLocaleString()} · ${fmtDur(s.duration_s)}` })));
    const stat = (v, l, bad) => h("div", { class: `stat${bad ? " bad" : ""}` }, h("div", { class: "v", text: v }), h("div", { class: "l", text: l }));
    const stats = h("div", { class: "stats" },
      stat(s.num_turns ?? 0, "Turns"), stat(s.num_steps ?? 0, "Steps"), stat(s.num_tool_calls ?? 0, "Tool calls"),
      stat(s.num_tool_errors ?? 0, "Tool errors", s.num_tool_errors), stat(commits.length, "Commits"),
      stat(fmtNum((s.output_tokens || 0) + (s.reasoning_tokens || 0)), "Output tokens"));

    const panes = {
      trajectory: () => renderTrajectory(d),
      runs: () => renderRuns(d.tool_runs, cutOff(d)),
      outcome: () => renderOutcome(s),
    };
    const tabs = [["trajectory", "Trajectory", d.steps.length], ["runs", "Tool runs", d.tool_runs.length], ["outcome", "Start & outcome", commits.length || null]];
    const body = h("div");
    const tabbar = h("div", { class: "tabs" }, tabs.map(([k, label, n]) =>
      h("button", { class: "tab", "data-k": k, onclick: () => show(k) }, label, n ? h("span", { class: "n", text: n }) : null)));
    function show(k) {
      for (const b of tabbar.children) b.classList.toggle("on", b.dataset.k === k);
      body.replaceChildren(panes[k]());
    }
    $("#main").replaceChildren(head, stats, tabbar, body);
    $("#main").scrollTop = 0;
    show("trajectory");
  }

  const isInterrupt = (text) => /\[Request interrupted by user|turn_aborted/.test(text || "");

  // Tool calls that never finished: the last one of a turn that was interrupted (or that the next turn's
  // interrupt notice ended). Their result says nothing, so they aren't shown as ok.
  function cutOff(d) {
    const first = new Map();
    for (const st of d.steps) if (st.kind === "user_message" && !first.has(st.turn_index)) first.set(st.turn_index, st.text);
    const ended = new Set(d.turns.filter((t) => t.interrupted || isInterrupt(first.get(t.turn_index + 1))).map((t) => t.turn_index));
    const last = new Map();
    for (const st of d.steps) if (st.kind === "tool_call" && ended.has(st.turn_index)) last.set(st.turn_index, st.tool_call_id);
    return new Set(last.values());
  }

  function toolLabel(st) {
    let input = st.tool_input;
    try { const o = JSON.parse(input); input = o.command || o.cmd || o.file_path || o.path || o.pattern || o.query || input; } catch {}
    return String(input || "").split("\n")[0];
  }

  function renderTrajectory(d) {
    const results = new Map(d.steps.filter((x) => x.kind === "tool_result" && x.tool_call_id).map((x) => [x.tool_call_id, x]));
    const cut = cutOff(d);
    const turns = new Map(d.turns.map((t) => [t.turn_index, t]));
    const byTurn = new Map();
    for (const st of d.steps) {
      if (st.kind === "tool_result" && st.tool_call_id && d.steps.some((x) => x.kind === "tool_call" && x.tool_call_id === st.tool_call_id)) continue;
      if (st.kind === "system" || st.kind === "other") continue;
      const k = st.turn_index ?? 0;
      if (!byTurn.has(k)) byTurn.set(k, []);
      byTurn.get(k).push(st);
    }
    const wrap = h("div");
    for (const [ti, steps] of byTurn) {
      const t = turns.get(ti) || {};
      const turn = h("div", { class: "turn" },
        h("div", { class: "turnhead" },
          h("b", { text: `Turn ${ti + 1}` }), h("span", { text: time(t.started_at) }), h("span", { text: fmtDur(t.duration_s) }),
          t.num_tool_calls ? h("span", { text: plural(t.num_tool_calls, "tool call") }) : null,
          t.num_tool_errors ? h("span", { class: "badge err", text: plural(t.num_tool_errors, "error") }) : null,
          t.interrupted ? h("span", { class: "badge warn", text: "interrupted (Esc)" }) : null,
          (t.commits || []).length ? h("span", { class: "badge ok", text: `${t.commits.length} commit${t.commits.length > 1 ? "s" : ""}` }) : null,
          h("span", { class: "line" })));
      for (const st of steps) turn.append(renderStep(st, results, cut));
      wrap.append(turn);
    }
    return wrap;
  }

  function renderStep(st, results, cut) {
    if (st.kind === "user_message" && isInterrupt(st.text))
      return h("div", { class: "notice" }, h("span", { class: "badge warn", text: "You interrupted (Esc)" }));
    if (st.kind === "user_message" || st.kind === "user_command")
      return h("div", { class: "step user" }, h("div", { class: "k", text: st.kind === "user_command" ? "You · command" : "You" }), h("div", { class: "txt", text: st.text || "" }));
    if (st.kind === "reasoning") {
      const txt = h("div", { class: "txt clamp", text: st.text || "" });
      return h("div", { class: "step reasoning", onclick: () => txt.classList.toggle("clamp") }, h("div", { class: "k", text: "Reasoning" }), txt);
    }
    if (st.kind === "tool_call") {
      const res = results.get(st.tool_call_id);
      const err = st.is_error || (res && res.is_error);
      let input = st.tool_input || "";
      try { input = JSON.stringify(JSON.parse(input), null, 2); } catch {}
      const card = h("div", { class: `step tool${err ? " err" : ""}` },
        h("div", { class: "bar", onclick: () => card.classList.toggle("open") },
          h("span", { class: "chev", text: "▶" }), h("span", { class: "name", text: st.tool_name || "tool" }),
          h("span", { class: "cmd", text: toolLabel(st) }),
          cut.has(st.tool_call_id) ? h("span", { class: "badge warn", text: "interrupted" })
            : err ? h("span", { class: "badge err", text: "error" }) : res ? h("span", { class: "badge ok", text: "ok" }) : null),
        h("div", { class: "body" },
          h("pre", { class: "in", text: input }),
          res ? h("pre", { class: `out${err ? " err" : ""}`, text: res.tool_output || res.text || "(no output)" }) : null));
      return card;
    }
    if (st.kind === "tool_result")
      return h("div", { class: "step" }, h("div", { class: "k", text: "Tool result" }), h("pre", { class: "out", text: st.tool_output || st.text || "" }));
    return h("div", { class: "step" }, h("div", { class: "k", text: st.model ? `Assistant · ${st.model}` : "Assistant" }), h("div", { class: "txt", text: st.text || "" }));
  }

  function renderRuns(runs, cut) {
    if (!runs.length) return h("div", { class: "note", text: "No build, test or EDA runs in this session." });
    const cat = { eda: "badge", test: "badge ok", build: "badge gray", scheduler: "badge warn" };
    return h("table", {},
      h("tr", {}, ["Time", "Kind", "Command", "Took", "Result", "Artifacts"].map((x) => h("th", { text: x }))),
      runs.map((r) => h("tr", {},
        h("td", { text: time(r.started_at) }),
        h("td", {}, h("span", { class: cat[r.category] || "badge gray", text: r.category || "?" })),
        h("td", { class: "mono" }, r.command || "", (r.tool_versions || []).length ? h("div", { class: "arts", text: r.tool_versions.map((v) => (typeof v === "string" ? v : `${v.tool} ${v.version || ""}`.trim())).join(" · ") }) : null),
        h("td", { text: fmtDur(r.duration_s) }),
        h("td", {}, cut.has(r.tool_call_id) ? h("span", { class: "badge warn", text: "interrupted" }) : r.exit_code != null
          ? h("span", { class: r.exit_code ? "badge err" : "badge ok", text: String(r.exit_code) })
          : h("span", { class: r.is_error ? "badge err" : "badge ok", text: r.is_error ? "failed" : "ok" })),
        h("td", {}, (r.artifacts || []).length
          ? h("div", { class: "arts" }, r.artifacts.map((a) => h("div", { text: `${a.path.split("/").pop()}  ${fmtNum(a.size)}B${a.sha256 ? "  " + a.sha256.slice(0, 10) : ""}` })))
          : "–"))));
  }

  function diffView(title, badge, text) {
    const pre = h("pre");
    for (const line of (text || "").split("\n")) {
      const c = line.startsWith("diff --git") ? "file" : line.startsWith("@@") ? "hunk" : line.startsWith("+") && !line.startsWith("+++") ? "add" : line.startsWith("-") && !line.startsWith("---") ? "del" : "";
      pre.append(h("span", { class: `ln ${c}`, text: line || " " }));
    }
    return h("div", { class: "diff" }, h("div", { class: "h" }, title, badge), pre);
  }

  function renderOutcome(s) {
    const wrap = h("div");
    const commits = s.session_commits || [];
    wrap.append(h("div", { class: "note gap" },
      `Started on ${s.start_git_head ? s.start_git_head.slice(0, 10) : "?"}`,
      s.start_git_dirty_files ? ` with ${s.start_git_dirty_files} uncommitted file${s.start_git_dirty_files === 1 ? "" : "s"}` : "",
      ` · ended on ${s.end_git_head ? s.end_git_head.slice(0, 10) : "?"}`));
    if (commits.length)
      wrap.append(h("div", { class: "commits" }, commits.map((c) =>
        h("div", { class: "commit" }, h("span", { class: "sha", text: (c.revision || "").slice(0, 10) }), h("span", { class: "badge gray", text: c.action || "commit" }), h("span", { text: c.subject || "" })))));
    if (s.start_git_diff) wrap.append(diffView("Uncommitted changes at the start", h("span", { class: "badge gray", text: "start state" }), s.start_git_diff));
    if (s.end_git_diff) wrap.append(diffView("Changes at the end", h("span", { class: "badge ok", text: s.end_git_diff_stat ? s.end_git_diff_stat.split("\n").pop().trim() : "outcome" }), s.end_git_diff));
    if (!commits.length && !s.start_git_diff && !s.end_git_diff) wrap.append(h("div", { class: "note", text: "No repository state was recorded for this session." }));
    return wrap;
  }

  // ---------- start ----------
  $("#search").addEventListener("input", renderList);
  api("/api/sessions").then((d) => {
    sessions = d.sessions;
    $("#folder").textContent = d.folder;
    $("#count").textContent = `${sessions.length} session${sessions.length === 1 ? "" : "s"}`;
    renderAgents();
    renderList();
    if (sessions.length) open(sessions[0]);
  }).catch(() => $("#main").replaceChildren(h("div", { class: "empty", text: "Couldn't read your traces. Open the link `tracetap view` printed." })));
})();
