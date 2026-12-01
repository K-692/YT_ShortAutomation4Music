"use strict";
/* Shorts Automation — minimal dashboard (Home + Settings), live via Server-Sent Events. */

const $ = (s) => document.querySelector(s);
const state = { status: null, runs: [], runId: null, follow: true, tz: "Asia/Kolkata", stages: [] };

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTime = (iso) => {
  if (!iso) return "—";
  const d = new Date(iso);
  return isNaN(d) ? esc(iso) : d.toLocaleString("en-IN", { timeZone: state.tz, day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
};
const fmtSec = (s) => { if (s == null) return "—"; const m = Math.floor(s / 60); return `${m}:${String(Math.round(s - m * 60)).padStart(2, "0")}`; };
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
  return body;
}
function toast(msg, err = false) {
  const el = document.createElement("div");
  el.className = "toast" + (err ? " err" : "");
  el.textContent = msg;
  $("#toast").appendChild(el);
  setTimeout(() => el.remove(), 4500);
}

/* ------------------------------------------------------------------ views */
function showView() {
  const p = location.pathname.replace(/\/+$/, "");
  const view = p === "/settings" ? "settings" : p === "/history" ? "history" : "home";
  $("#view-home").hidden = view !== "home";
  $("#view-history").hidden = view !== "history";
  $("#view-settings").hidden = view !== "settings";
  if (view === "history") loadHistoryTab().catch((e) => toast(e.message, true));
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === view));
}
window.addEventListener("popstate", showView);
// Clean URLs (/, /history, /settings) instead of #fragments; old #links still work.
function go(path, replace = false) {
  if (location.pathname !== path) history[replace ? "replaceState" : "pushState"](null, "", path);
  showView();
}
document.addEventListener("click", (e) => {
  const a = e.target.closest("a[data-go]");
  if (!a || e.metaKey || e.ctrlKey || e.shiftKey) return;
  e.preventDefault(); go(a.dataset.go);
});
{ const h = { "#settings": "/settings", "#history": "/history", "#home": "/" }[location.hash]; if (h) history.replaceState(null, "", h); }

/* ------------------------------------------------------------ stage viewer */
// stages: [{name,status,error}] for one run. Shows every pipeline stage as done / stopped / skipped / pending.
function stageViewer(stages) {
  const by = Object.fromEntries((stages || []).map((x) => [x.name, x]));
  return `<ul class="stages">${state.stages.map((def) => {
    const x = by[def.name], st = x ? x.status : "pending";
    const mark = { succeeded: "done", failed: "stopped", skipped: "skipped", running: "running", pending: "not reached" }[st] || st;
    return `<li class="${esc(st)}" title="${esc(def.label)} — ${mark}${x?.error ? ": " + esc(x.error) : ""}"><span><i></i>${esc(def.label)}</span></li>`;
  }).join("")}</ul>`;
}
// What actually happened to a run: published / uploaded privately / processed only / stopped.
function outcomeOf(r, stages) {
  const by = Object.fromEntries((stages || []).map((x) => [x.name, x.status]));
  const failed = (stages || []).find((x) => x.status === "failed");
  if (r.youtube_video_id && !r.dry_run) {
    return r.privacy_status === "public" ? ["pub", "Published"] : ["proc", "Uploaded — private, not published"];
  }
  if (r.status === "running" || r.status === "queued") return ["proc", "In progress"];
  const at = failed ? state.stages.find((d) => d.name === failed.name)?.label : null;
  if (at) return ["stop", `Stopped at ${at}`];
  if (by.render === "succeeded") return ["proc", r.dry_run ? "Processed only (test mode, not uploaded)" : "Processed only — not uploaded"];
  return ["stop", at ? `Stopped at ${at}` : r.status === "skipped" ? "Skipped" : "Stopped before rendering"];
}

/* ---------------------------------------------------------- history (saved) */
const mmss = (s) => { const m = Math.floor(s / 60); return `${m}:${String(Math.round(s - m * 60)).padStart(2, "0")}`; };
async function loadHistoryTab() {
  if (!state.stages.length) await loadStatus();
  const runs = await api("/api/history/runs");
  $("#history-runs").innerHTML = runs.length ? runs.map((r) => {
    const [cls, text] = outcomeOf(r, r.stages);
    return `<div class="card runcard"><div class="head"><span class="t">${esc(r.track_title || "No track chosen")}</span><span class="hint">${fmtTime(r.created_at)}</span></div>
      <div class="outcome ${cls}">${esc(text)}${r.clip_start != null ? ` · ${mmss(r.clip_start)} – ${mmss(r.clip_end)}` : ""}</div>
      ${r.error ? `<div class="error-text">${esc(r.error)}</div>` : ""}${stageViewer(r.stages)}</div>`;
  }).join("") : `<div class="hint">No runs yet.</div>`;
  const items = await api("/api/history");
  const total = items.reduce((n, g) => n + g.segments.length, 0);
  $("#history-summary").textContent = items.length ? `${items.length} video${items.length > 1 ? "s" : ""} · ${total} Short${total > 1 ? "s" : ""} uploaded` : "No Shorts uploaded yet";
  $("#history-list").innerHTML = items.map((g) => {
    const dur = g.source_duration || 0;
    const bar = dur ? `<div class="coverage" title="Used parts of the video">${g.segments.map((s) => `<i style="left:${(s.clip_start / dur) * 100}%;width:${Math.max(0.8, ((s.clip_end - s.clip_start) / dur) * 100)}%"></i>`).join("")}</div>` : "";
    return `<div class="card hist">
      <div class="hist-head"><img src="${esc(g.thumbnail)}" alt="">
        <div><div class="hist-title"><a target="_blank" rel="noopener" href="https://www.youtube.com/watch?v=${encodeURIComponent(g.source_video_id)}">${esc(g.source_title || g.source_video_id)}</a></div>
        <div class="hint">${dur ? mmss(dur) + " long · " : ""}${g.segments.length} Short${g.segments.length > 1 ? "s" : ""} · ${g.covered_seconds}s used</div></div></div>
      ${bar}
      <ul class="segs">${g.segments.map((s) => `<li><span class="seg-time">${mmss(s.clip_start)} – ${mmss(s.clip_end)}</span>
        <span class="seg-title">${esc(s.title || "")}</span>
        <span class="hint">${fmtTime(s.created_at)} · ${esc(s.privacy_status || "")}</span>
        ${s.youtube_video_id ? `<a target="_blank" rel="noopener" href="https://www.youtube.com/shorts/${encodeURIComponent(s.youtube_video_id)}">Open</a>` : ""}</li>`).join("")}</ul></div>`;
  }).join("");
}

/* ----------------------------------------------------------------- status */
async function loadStatus() {
  const s = await api("/api/status");
  state.status = s; state.tz = s.config.timezone; state.stages = s.stages;
  const st = $("#status");
  st.className = "state " + s.status.split(" ")[0];
  st.querySelector("span").textContent = s.status;
  $("#next").textContent = s.next_run ? `Next run ${fmtTime(s.next_run)}` : s.config.configured ? "Schedule paused" : "Finish Settings to start";
  $("#today").textContent = `${s.counts.uploads_today} of ${s.config.max_daily_uploads} uploaded today`;
  const mode = $("#mode");
  mode.textContent = s.dry_run ? "Test mode — not uploading" : `Live — ${s.config.youtube_privacy === "public" ? "public" : "private"} uploads`;
  mode.className = "mode" + (s.dry_run ? "" : " live");
  $("#warnings").innerHTML = (s.youtube_auth?.expired
      ? `<div class="warn row-warn"><span>YouTube sign-in expired. Reconnect to keep uploading — the failed Short is retried automatically.</span>
         <button class="btn small primary" data-yt="connect" type="button" ${s.youtube_auth.state === "waiting" ? "disabled" : ""}>${s.youtube_auth.state === "waiting" ? "Waiting for Google…" : "Reconnect YouTube"}</button></div>
         ${s.youtube_auth.state === "waiting" && s.youtube_auth.url ? `<div class="warn">No sign-in window? <a href="${esc(s.youtube_auth.url)}" target="_blank" rel="noopener">Open the Google sign-in page</a> and finish there.</div>` : ""}` : "")
    + (!s.youtube_auth?.expired && s.youtube_auth?.needs_playlist_access
      ? `<div class="warn row-warn"><span>Reconnect YouTube once to let the app add Shorts to your playlist.</span>
         <button class="btn small primary" data-yt="connect" type="button" ${s.youtube_auth.state === "waiting" ? "disabled" : ""}>${s.youtube_auth.state === "waiting" ? "Waiting for Google…" : "Reconnect YouTube"}</button></div>`
        + (s.youtube_auth.state === "waiting" && s.youtube_auth.url ? `<div class="warn">No sign-in window? <a href="${esc(s.youtube_auth.url)}" target="_blank" rel="noopener">Open the Google sign-in page</a>.</div>` : "") : "")
    + s.warnings.map((w) => `<div class="warn">${esc(w)}</div>`).join("");
  $("#channel-label").textContent = s.config.channel_title || "";
  $("#setup-dot").hidden = s.config.configured;
  $("#btn-run").disabled = s.status === "Running" || !s.config.configured;
  $("#live-toggle").checked = !s.dry_run;
  $("#sched-toggle").checked = !s.scheduler_paused;
  $("#sched-desc").textContent = `Runs at ${s.config.slots.join(" and ")} (${s.config.timezone}). Missed times are skipped.`;
  renderYouTubeConnect(s);
  if (state.follow && s.active_run && s.active_run.id !== state.runId) selectRun(s.active_run.id, true);
}

/* ------------------------------------------------------------------- runs */
const LABEL = { succeeded: "Done", failed: "Failed", running: "Working", queued: "Queued", skipped: "Skipped" };
async function loadRuns() {
  state.runs = await api("/api/runs?limit=50");
  const shown = state.runs.filter((r) => r.status !== "skipped" || r.trigger === "manual");
  if (!state.runId && shown.length) state.runId = shown[0].id;
  $("#history").innerHTML = shown.length ? shown.slice(0, 20).map((r) => {
    const label = r.status === "succeeded" ? (r.dry_run ? "Test" : r.youtube_video_id ? "Uploaded" : "Done") : LABEL[r.status] || r.status;
    return `<li data-run="${r.id}" class="${r.id === state.runId ? "sel" : ""}">
      <span class="when">${fmtTime(r.created_at)}</span>
      <span class="what">${esc(r.track_title || (r.status === "failed" ? "Run failed before choosing a track" : "—"))}</span>
      <span class="pill ${esc(r.status)}">${esc(label)}</span></li>`;
  }).join("") : `<li class="empty-row">Nothing yet.</li>`;
  document.querySelectorAll("#history li[data-run]").forEach((li) => li.addEventListener("click", () => selectRun(+li.dataset.run)));
}

async function selectRun(id, auto = false) {
  if (!auto) state.follow = false;
  state.runId = id;
  document.querySelectorAll("#history li").forEach((li) => li.classList.toggle("sel", +li.dataset.run === id));
  await loadDetail();
}

async function loadDetail() {
  if (!state.runId) return;
  const d = await api(`/api/runs/${state.runId}`);
  renderProgress(d);
  const [cls, text] = outcomeOf({ ...d.run, privacy_status: d.upload?.privacy_status }, d.stages);
  $("#home-stages").innerHTML = `<div class="outcome ${cls}">${esc(text)}</div>${stageViewer(d.stages)}`;
  renderShort(d);
}

function renderProgress(d) {
  const r = d.run, active = r.status === "running" || r.status === "queued";
  $("#progress").hidden = !active;
  if (!active) return;
  const label = state.stages.find((s) => s.name === r.current_stage)?.label || "Starting";
  $("#progress-stage").textContent = label + "…";
  $("#progress-pct").textContent = `${Math.round((r.progress || 0) * 100)}%`;
  $("#progress-bar").style.width = `${Math.round((r.progress || 0) * 100)}%`;
}

function renderShort(d) {
  const r = d.run, v = r.video_info, m = r.metadata, up = d.upload;
  const player = $("#player"), cur = player.querySelector("video");
  if (v?.file) {
    if (!cur || cur.dataset.src !== v.file)
      player.innerHTML = `<video controls playsinline preload="metadata" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'empty',textContent:'Video removed to save space'}))" data-src="${esc(v.file)}" ${v.poster ? `poster="${esc(v.poster)}"` : ""} src="${esc(v.file)}"></video>`;
  } else {
    player.innerHTML = `<div class="empty">${r.status === "running" || r.status === "queued" ? "Making your Short…" : "No video for this run."}</div>`;
  }

  const clip = d.decisions.filter((x) => x.kind === "clip_selection").slice(-1)[0]?.response;
  const src = d.decisions.find((x) => x.kind === "source_selection")?.response;
  let upload = "—";
  if (r.dry_run) upload = "Not uploaded (test mode)";
  else if (up?.youtube_video_id) upload = `<a target="_blank" rel="noopener" href="https://studio.youtube.com/video/${encodeURIComponent(up.youtube_video_id)}/edit">Open in YouTube Studio</a> · ${esc(up.privacy_status || "private")}`;
  else if (up) upload = esc(up.status);

  $("#short-info").innerHTML = `
    <div class="meta">${fmtTime(r.created_at)} · <span class="pill ${esc(r.status)}">${esc(LABEL[r.status] || r.status)}</span></div>
    <div class="title">${esc(m?.recommended_title || r.track_title || "Untitled")}</div>
    ${r.track_title && m ? `<div class="meta">From “${esc(r.track_title)}”</div>` : ""}
    ${r.error ? `<div class="error-text">${esc(r.error)}</div>` : ""}
    ${r.skip_reason ? `<div class="meta" style="margin-top:8px">${esc(r.skip_reason)}</div>` : ""}
    <div class="kv">
      <div>Clip</div><div>${r.clip_start != null ? `${fmtSec(r.clip_start)} – ${fmtSec(r.clip_end)} (${Math.round(r.clip_end - r.clip_start)} s)` : "—"}</div>
      <div>Source</div><div>${r.source_video_id ? `<a target="_blank" rel="noopener" href="https://www.youtube.com/watch?v=${encodeURIComponent(r.source_video_id)}">Watch original</a>` : "—"}</div>
      <div>YouTube</div><div>${upload}</div>
    </div>
    ${m?.hashtags?.length ? `<div class="tags">${m.hashtags.map((h) => `<span class="tag">${esc(h)}</span>`).join("")}</div>` : ""}
    ${src || clip || m ? `<details class="more"><summary>Why these choices</summary><div class="reason">
      ${src ? `<b>Track</b>${esc(src.explanation)}` : ""}
      ${clip ? `<b>Clip</b>${esc(clip.reasoning)}` : ""}
      ${m ? `<b>Description</b><span style="white-space:pre-wrap">${esc(m.description)}</span>` : ""}
      ${r.evidence_limitations?.length ? `<b>Limits</b>${r.evidence_limitations.map(esc).join(" ")}` : ""}
    </div></details>` : ""}`;
}

/* -------------------------------------------------------------------- log */
async function loadLogs() {
  const rows = await api("/api/logs?limit=300&level=INFO");
  $("#logbox").innerHTML = rows.reverse().map(logLine).join("") || `<div class="hint">No activity yet.</div>`;
}
function logLine(l) {
  const t = new Date(l.ts || Date.now()).toLocaleTimeString("en-IN", { timeZone: state.tz, hour12: false });
  return `<div class="logline ${esc(l.level)}"><span class="t">${t}</span>${esc(l.message)}</div>`;
}
function appendLog(l) {
  if (["DEBUG"].includes(l.level)) return;
  const box = $("#logbox");
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.insertAdjacentHTML("beforeend", logLine(l));
  while (box.children.length > 600) box.firstChild.remove();
  if (atBottom) box.scrollTop = box.scrollHeight;
}

/* --------------------------------------------------------------- controls */
function bindControls() {
  $("#btn-run").addEventListener("click", async () => {
    try {
      const r = await api("/api/runs", { method: "POST" });
      toast("Started"); state.follow = true; go("/");
      await refreshAll(); selectRun(r.run_id, true);
    } catch (e) { toast(e.message, true); }
  });
  $("#live-toggle").addEventListener("change", async (ev) => {
    const live = ev.target.checked;
    if (live && !confirm(`Turn on uploading? From now on each Short is uploaded to YouTube as ${state.status?.config?.youtube_privacy === "public" ? "PUBLIC (live immediately)" : "PRIVATE"}.`)) { ev.target.checked = false; return; }
    try { await api("/api/settings/dry-run", { method: "POST", body: JSON.stringify({ enabled: !live }) }); toast(live ? "Uploading is on" : "Test mode on"); }
    catch (e) { toast(e.message, true); ev.target.checked = !live; }
    loadStatus();
  });
  $("#sched-toggle").addEventListener("change", async (ev) => {
    try { await api(`/api/scheduler/${ev.target.checked ? "resume" : "pause"}`, { method: "POST" }); toast(ev.target.checked ? "Schedule on" : "Schedule paused"); }
    catch (e) { toast(e.message, true); }
    loadStatus();
  });
}

/* -------------------------------------------------------------------- SSE */
const refreshDetail = debounce(() => loadDetail().catch(console.error), 300);
const refreshRuns = debounce(() => loadRuns().catch(console.error), 400);
const refreshStatus = debounce(() => loadStatus().catch(console.error), 400);

/* Tell the server this page is open; when every page is closed the server stops itself. */
const clientId = Math.random().toString(36).slice(2) + Date.now().toString(36);
function beat() {
  fetch("/api/ping", { method: "POST", keepalive: true, headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id: clientId, hidden: document.hidden }) }).catch(() => {});
}
setInterval(beat, 2000); beat();
document.addEventListener("visibilitychange", beat);
window.addEventListener("pagehide", () => navigator.sendBeacon("/api/bye", JSON.stringify({ id: clientId })));

function connect() {
  const es = new EventSource("/api/events");
  es.onmessage = (msg) => {
    let ev; try { ev = JSON.parse(msg.data); } catch { return; }
    switch (ev.type) {
      case "hello": refreshAll(); break;
      case "log": appendLog(ev); break;
      case "run":
        refreshRuns(); refreshStatus();
        if (ev.run && state.follow && (ev.run.status === "running" || ev.run.status === "queued") && ev.run.id !== state.runId) selectRun(ev.run.id, true);
        if (ev.run && ev.run.id === state.runId) refreshDetail();
        if (ev.run && ev.run.status === "failed" && ev.run.finished_at) toast("A run failed — see History", true);
        break;
      case "stage": if (ev.stage?.run_id === state.runId) refreshDetail(); break;
      case "decision": if (ev.run_id === state.runId) refreshDetail(); break;
      case "upload_progress": $("#progress-stage").textContent = `Uploading… ${ev.percent}%`; break;
      case "status": refreshStatus(); refreshSetupValues(); break;
    }
  };
}

async function refreshAll() {
  await Promise.allSettled([loadStatus(), loadRuns()]);
  await Promise.allSettled([loadDetail(), loadLogs()]);
}

/* ------------------------------------------------------------------ setup */
const setup = { schema: null, values: {}, dirty: {} };
const GROUP_HINT = {
  channel: "Your YouTube channel. Only your own uploads are used.",
  ai: "Chooses the track, the clip and the title. The key is stored in the macOS Keychain.",
  youtube: "Needed to upload. In Google Cloud, enable YouTube Data API v3 and YouTube Analytics API, create a “Desktop app” OAuth client, then upload its JSON here.",
  branding: "",
  schedule: "",
  pipeline: "",
};
const TESTS = { channel: ["channel", "Verify"], ai: ["groq", "Test key"] };

async function loadSetup() {
  const cfg = await api("/api/config");
  setup.schema = cfg; setup.values = cfg.values; setup.dirty = {};
  renderSetup(cfg);
}
const refreshSetupValues = debounce(async () => {
  if (!setup.schema || Object.keys(setup.dirty).length) return; // keep unsaved edits
  try { await loadSetup(); } catch {}
}, 800);

function fieldInput(f, v) {
  const id = `cfg-${f.key}`;
  if (f.type === "bool") return `<label class="switch"><input type="checkbox" id="${id}" ${v ? "checked" : ""}><span></span></label>`;
  if (f.type === "select") return `<select id="${id}">${f.options.map((o) => `<option ${o === v ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
  if (f.type === "playlist") {
    loadPlaylists(id, v);
    return `<select id="${id}" data-current="${esc(v || "")}"><option value="${esc(v || "")}">${v ? esc(v) : "Don't add to a playlist"}</option></select>`;
  }
  if (f.type === "secret") return `<div class="secret-row"><input type="password" id="${id}" autocomplete="off" placeholder="${v?.set ? "Saved " + esc(v.hint || "") : "Not set"}">${v?.set ? `<button class="btn small" data-clear="${f.key}" type="button">Remove</button>` : ""}</div>`;
  if (f.type === "int") return `<input type="number" id="${id}" value="${esc(v)}" ${f.min != null ? `min="${f.min}"` : ""} ${f.max != null ? `max="${f.max}"` : ""}>`;
  const val = Array.isArray(v) ? v.join(", ") : v ?? "";
  return `<input type="text" id="${id}" value="${esc(val)}" placeholder="${esc(f.placeholder || "")}" spellcheck="false">`;
}

// Fill the playlist dropdown with the channel's current playlists (names are read live from YouTube).
async function loadPlaylists(id, current) {
  try {
    const r = await api("/api/youtube/playlists");
    const el = document.getElementById(id); if (!el) return;
    const cur = (current || "").trim(), norm = (t) => t.toLowerCase().split(/\s+/).join(" ");
    const match = r.playlists.find((p) => p.id === cur) || r.playlists.find((p) => norm(p.title) === norm(cur));
    el.innerHTML = `<option value="">Don't add to a playlist</option>` +
      r.playlists.map((p) => `<option value="${esc(p.id)}" ${match && match.id === p.id ? "selected" : ""}>${esc(p.title)}${p.count != null ? ` (${p.count})` : ""}</option>`).join("") +
      (cur && !match ? `<option value="${esc(cur)}" selected>${esc(cur)} — not found on the channel</option>` : "");
    if (!r.connected) el.insertAdjacentHTML("afterbegin", `<option disabled>Connect YouTube to list playlists</option>`);
  } catch (e) { /* keep the saved value shown */ }
}

function renderSetup(cfg) {
  const v = cfg.values, r = cfg.resolved;
  $("#setup-groups").innerHTML = cfg.groups.map((g) => {
    const fields = cfg.fields.filter((f) => f.group === g.id);
    if (!fields.length && g.id !== "youtube") return "";
    let extra = "";
    if (g.id === "channel" && r.channel_title) extra = `<span class="ok">✓ ${esc(r.channel_title)}</span>`;
    const test = TESTS[g.id];
    return `<div class="card" data-group="${g.id}"><h3>${esc(g.label)}</h3>
      ${GROUP_HINT[g.id] ? `<div class="hint" style="margin:-6px 0 14px">${esc(GROUP_HINT[g.id])}</div>` : ""}
      <div class="fields">${fields.map((f) => `<div class="fld" data-key="${f.key}"><label for="cfg-${f.key}">${esc(f.label)}${f.required ? ' <span class="req">*</span>' : ""}</label>
        ${fieldInput(f, v[f.key])}${f.help ? `<div class="help">${esc(f.help)}</div>` : ""}</div>`).join("")}</div>
      ${g.id === "youtube" ? `<div id="yt-connect"></div>` : ""}
      ${test || extra ? `<div class="actions">${test ? `<button class="btn small" data-test="${test[0]}" type="button">${test[1]}</button>` : ""}<span id="test-${test ? test[0] : g.id}">${extra}</span></div>` : ""}
    </div>`;
  }).join("");
  if (state.status) renderYouTubeConnect(state.status);
  $("#setup-status").textContent = "";
}

function readField(f) {
  const el = document.getElementById(`cfg-${f.key}`);
  if (!el) return undefined;
  if (f.type === "bool") return el.checked;
  if (f.type === "int") return el.value === "" ? null : Number(el.value);
  if (f.type === "secret") return el.value.trim() || undefined;
  return el.value;
}

function bindSetup() {
  const groups = $("#setup-groups");
  groups.addEventListener("input", (e) => {
    const wrap = e.target.closest(".fld"); if (!wrap) return;
    const f = setup.schema.fields.find((x) => x.key === wrap.dataset.key);
    const val = readField(f);
    if (val === undefined) delete setup.dirty[f.key]; else setup.dirty[f.key] = val;
    wrap.classList.add("dirty");
    const n = Object.keys(setup.dirty).length;
    $("#setup-status").textContent = n ? `${n} unsaved change${n > 1 ? "s" : ""}` : "";
  });
  groups.addEventListener("click", async (e) => {
    const clear = e.target.closest("[data-clear]");
    if (clear) {
      if (!confirm("Remove this saved key?")) return;
      try { await api("/api/config", { method: "PUT", body: JSON.stringify({ values: { [clear.dataset.clear]: "" } }) }); toast("Removed"); await loadSetup(); loadStatus(); }
      catch (err) { toast(err.message, true); }
      return;
    }
    const test = e.target.closest("[data-test]");
    if (test) {
      if (Object.keys(setup.dirty).length && !(await saveSetup(true))) return;
      const out = $(`#test-${test.dataset.test}`);
      out.className = "hint"; out.textContent = "Checking…"; test.disabled = true;
      try { const res = await api(`/api/config/test/${test.dataset.test}`, { method: "POST" }); await loadSetup(); loadStatus();
        const o = $(`#test-${test.dataset.test}`); if (o) { o.className = "ok"; o.textContent = "✓ " + res.message; } }
      catch (err) { out.className = "bad"; out.textContent = err.message; }
      finally { test.disabled = false; }
      return;
    }
    const act = e.target.closest("[data-yt]");
    if (act) youtubeAction(act.dataset.yt);
  });
  groups.addEventListener("change", async (e) => {
    if (e.target.id !== "yt-client-file" || !e.target.files.length) return;
    const content = await e.target.files[0].text();
    try { await api("/api/youtube/client-secret", { method: "POST", body: JSON.stringify({ content }) }); toast("OAuth client saved"); loadStatus(); }
    catch (err) { toast(err.message, true); }
    e.target.value = "";
  });
  $("#btn-save-setup").addEventListener("click", () => saveSetup(false));
}

async function saveSetup(quiet) {
  const changes = { ...setup.dirty };
  if (changes.youtube_privacy === "public" && !confirm("Publish Shorts publicly? Each Short goes live on your channel immediately after upload, before you can review it.")) return false;
  if (!Object.keys(changes).length) { if (!quiet) toast("Nothing to save"); return true; }
  try {
    const res = await api("/api/config", { method: "PUT", body: JSON.stringify({ values: changes }) });
    toast(`Saved ${res.changed.length} setting${res.changed.length === 1 ? "" : "s"}`);
    await loadSetup(); await loadStatus();
    return true;
  } catch (err) { $("#setup-status").textContent = err.message; toast(err.message, true); return false; }
}

function renderYouTubeConnect(s) {
  const box = document.getElementById("yt-connect"); if (!box) return;
  const a = s.youtube_auth || {};
  box.innerHTML = `<div class="actions">
      <label class="btn small" style="cursor:pointer">${a.client_secret_present ? "Replace" : "Upload"} OAuth client JSON<input type="file" id="yt-client-file" accept=".json,application/json" hidden></label>
      ${a.connected
        ? `<button class="btn small" data-test="youtube" type="button">Test</button><button class="btn small" data-yt="disconnect" type="button">Disconnect</button>`
        : `<button class="btn small primary" data-yt="connect" type="button" ${a.client_secret_present && a.state !== "waiting" ? "" : "disabled"}>Connect YouTube</button>`}
      <span id="test-youtube" class="${a.connected ? "ok" : a.state === "error" ? "bad" : "hint"}">${a.connected ? "✓ Connected" : esc(a.message || (a.client_secret_present ? "Not connected" : "No client file yet"))}</span>
    </div>`;
}

async function youtubeAction(kind) {
  try {
    if (kind === "disconnect" && !confirm("Disconnect YouTube? Uploading stops until you reconnect.")) return;
    const res = await api(`/api/youtube/${kind}`, { method: "POST" });
    toast(res.message || "Done"); loadStatus();
  } catch (err) { toast(err.message, true); }
}

$("#warnings").addEventListener("click", (e) => { const b = e.target.closest("[data-yt]"); if (b) youtubeAction(b.dataset.yt); });

/* ------------------------------------------------------------------- boot */
showView();
bindControls();
bindSetup();
refreshAll().then(() => { if (state.status && !state.status.config.configured && location.pathname === "/") go("/settings", true); });
loadSetup().catch((e) => toast("Could not load settings: " + e.message, true));
connect();
setInterval(() => loadStatus().catch(() => {}), 30000);
