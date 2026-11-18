"use strict";
/* Shorts Automation dashboard — vanilla JS, live via Server-Sent Events. */

const $ = (s) => document.querySelector(s);
const state = { status: null, runs: [], runId: null, followActive: true, detail: null, tz: "Asia/Kolkata", stages: [] };

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTime = (iso, opts = {}) => {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d)) return esc(iso);
  return d.toLocaleString("en-IN", { timeZone: state.tz, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: opts.seconds ? "2-digit" : undefined, hour12: false });
};
const fmtDur = (ms) => (ms == null ? "" : ms < 1000 ? `${ms} ms` : ms < 60000 ? `${(ms / 1000).toFixed(1)} s` : `${Math.floor(ms / 60000)}m ${Math.round((ms % 60000) / 1000)}s`);
const fmtSec = (s) => { if (s == null) return "—"; const m = Math.floor(s / 60); return `${m}:${(s - m * 60).toFixed(1).padStart(4, "0")}`; };
const num = (n) => (n == null ? "—" : Number(n).toLocaleString("en-IN"));
const ytLink = (id, label) => (id ? `<a href="https://www.youtube.com/watch?v=${encodeURIComponent(id)}" target="_blank" rel="noopener">${esc(label || id)}</a>` : "—");
const stClass = (s) => (s === "Setup required" ? "Paused" : String(s).replace(/[^\w-]/g, ""));
const statusBadge = (s) => `<span class="badge st-${stClass(s)}">${esc(s)}</span>`;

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
  setTimeout(() => el.remove(), 5000);
}
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

/* ------------------------------------------------------------------ status */
async function loadStatus() {
  const s = await api("/api/status");
  state.status = s; state.tz = s.config.timezone; state.stages = s.stages;
  const pill = $("#status-pill");
  pill.textContent = s.status; pill.className = `pill st-${stClass(s.status)}`;
  const dp = $("#dry-pill");
  dp.textContent = s.dry_run ? "DRY-RUN · no uploads" : "LIVE · private uploads";
  dp.className = "pill pill-outline " + (s.dry_run ? "st-Paused" : "st-Running");
  $("#k-status").innerHTML = `<span class="st-${stClass(s.status)}">${esc(s.status)}</span>`;
  $("#k-status-sub").textContent = !s.config.configured ? "Open Setup to get started" : s.scheduler_paused ? "Scheduler paused" : "Scheduler active";
  $("#k-next").textContent = s.next_run ? fmtTime(s.next_run) : (s.config.configured ? "Paused" : "—");
  $("#k-next-sub").textContent = `${s.config.slots.join(" & ")} · ${s.config.timezone}`;
  $("#k-today").textContent = s.counts.uploads_today;
  $("#k-today-sub").textContent = `of ${s.config.max_daily_uploads} · ${s.counts.runs_today} run(s) today`;
  $("#k-total").textContent = s.counts.total_uploads;
  $("#k-total-sub").textContent = `${s.counts.dry_runs_completed} successful dry-run(s)`;
  $("#k-ig").textContent = s.config.instagram_enabled ? s.counts.instagram_published : "Off";
  $("#k-ig-sub").textContent = s.config.instagram_enabled
    ? `${s.config.instagram_username ? "@" + s.config.instagram_username + " · " : ""}${s.config.instagram_mode}${s.counts.instagram_pending ? ` · ${s.counts.instagram_pending} awaiting approval` : ""}`
    : "Enable in Setup";
  $("#k-failed").textContent = s.counts.failed_runs;
  $("#k-failed-sub").textContent = `${s.counts.skipped_runs} skipped slot(s)`;
  const lt = s.latest_track;
  $("#latest-track").innerHTML = lt
    ? `${lt.thumbnail ? `<img src="${esc(lt.thumbnail)}" alt="">` : ""}<div><div class="big">${esc(lt.title)}</div>
       <div class="muted small">Run #${lt.run_id} · ${ytLink(lt.video_id, "source video")}</div></div>`
    : "No track selected yet.";
  $("#warnings").innerHTML = s.warnings.map((w) => `<div class="warn">⚠ ${esc(w)}</div>`).join("");
  $("#dry-toggle").checked = s.dry_run;
  $("#dry-label").textContent = s.dry_run ? "Dry-run enabled (no uploads)" : "Dry-run disabled — uploads are PRIVATE";
  $("#sched-desc").innerHTML = `Two daily slots at <b>${esc(s.config.slots.join(" and "))}</b> (${esc(s.config.timezone)}). Missed slots are skipped, never caught up.<br>Currently: <b>${s.scheduler_paused ? "paused" : "active"}</b>.`;
  $("#btn-pause").disabled = s.scheduler_paused;
  $("#btn-resume").disabled = !s.scheduler_paused;
  const busy = s.status === "Running";
  $("#btn-run").disabled = busy || !s.config.configured; $("#btn-run-top").disabled = busy || !s.config.configured;
  $("#channel-label").textContent = s.config.channel_title || s.config.handle || (s.config.channel_url ? s.config.channel_url.replace(/^https?:\/\/(www\.)?youtube\.com\//, "") : "Not set up yet");
  $("#setup-dot").className = "nav-dot" + (s.config.configured ? "" : " todo");
  renderYouTubeConnect(s);
  renderConfig(s);
  if (state.followActive && s.active_run && s.active_run.id !== state.runId) selectRun(s.active_run.id, true);
}

function renderConfig(s) {
  const c = s.config;
  const rows = [
    ["Channel", c.channel_url ? `${esc(c.channel_title || "")} ${esc(c.channel_url)}` : "— not set (Setup)"],
    ["Artist / handle", `${esc(c.artist)} · ${esc(c.handle || "—")}`], ["Claude model", `${esc(c.claude_model)} · effort ${esc(c.claude_effort)}`],
    ["Anthropic API key", c.anthropic_configured ? "✓ configured" : "✗ missing"],
    ["Google OAuth client", c.google_client_secrets_present ? "✓ present" : "✗ missing"],
    ["YouTube OAuth token", c.youtube_token_present ? "✓ connected" : "✗ not connected"],
    ["Instagram", c.instagram_enabled ? `✓ ${esc(c.instagram_mode)}${c.instagram_username ? " · @" + esc(c.instagram_username) : ""}` : "off"],
    ["Secrets stored in", s.secret_backend === "keychain" ? "macOS Keychain" : "data/secrets.json (chmod 600)"],
    ["YouTube API key (trends)", c.youtube_api_key_configured ? "✓ configured" : "— optional, not set"],
    ["Trend regions", esc(c.trend_regions.join(", "))], ["Clip length", `${c.clip_range[0]}–${c.clip_range[1]} s`],
    ["Schedule", `${esc(c.slots.join(", "))} (${esc(c.timezone)})`], ["YouTube privacy", "private (enforced, no publishAt)"],
    ["FFmpeg", esc(s.tools.ffmpeg.version || "missing")],
  ];
  $("#config").innerHTML = rows.map(([k, v]) => `<div>${k}</div><div>${v}</div>`).join("");
}

/* -------------------------------------------------------------------- runs */
async function loadRuns() {
  state.runs = await api("/api/runs?limit=100");
  const sel = $("#run-select"), logRun = $("#log-run");
  const opts = state.runs.map((r) => `<option value="${r.id}">#${r.id} · ${esc(r.status)} · ${fmtTime(r.created_at)}${r.track_title ? " · " + esc(r.track_title.slice(0, 30)) : ""}</option>`).join("");
  sel.innerHTML = opts || `<option value="">No runs yet</option>`;
  const lr = logRun.value;
  logRun.innerHTML = `<option value="">All executions</option>` + state.runs.map((r) => `<option value="${r.id}">Run #${r.id}</option>`).join("");
  logRun.value = lr;
  if (!state.runId && state.runs.length) {
    const active = state.runs.find((r) => r.status === "running" || r.status === "queued");
    const meaningful = state.runs.find((r) => r.status !== "skipped");
    state.runId = (active || meaningful || state.runs[0]).id;
  }
  if (state.runId) sel.value = String(state.runId);
  $("#recent-runs").innerHTML = `<tr><th>Run</th><th>Trigger</th><th>Status</th><th>Mode</th><th>Created</th><th>Track</th><th>Stage</th><th>Notes</th></tr>` +
    state.runs.slice(0, 12).map((r) => `<tr class="clickable ${r.id === state.runId ? "selected" : ""}" data-run="${r.id}">
      <td>#${r.id}</td><td>${esc(r.trigger)}${r.slot_key ? `<div class="muted small">${esc(r.slot_key)}</div>` : ""}</td>
      <td>${statusBadge(r.status)}</td><td>${r.dry_run ? "dry-run" : "live"}</td><td>${fmtTime(r.created_at)}</td>
      <td>${esc(r.track_title || "—")}</td><td>${esc(r.current_stage || "")}</td>
      <td class="small muted">${esc(r.skip_reason || r.error || (r.youtube_video_id ? "YouTube " + r.youtube_video_id : ""))}</td></tr>`).join("");
  document.querySelectorAll("#recent-runs tr[data-run]").forEach((tr) => tr.addEventListener("click", () => { selectRun(+tr.dataset.run); location.hash = "#activity"; }));
}

async function selectRun(id, fromFollow = false) {
  if (!fromFollow) state.followActive = false;
  state.runId = id;
  $("#run-select").value = String(id);
  await loadDetail();
}

async function loadDetail() {
  if (!state.runId) { renderEmpty(); return; }
  const d = await api(`/api/runs/${state.runId}`);
  state.detail = d;
  renderProgress(d); renderTimeline(d); renderDecisions(d); renderPreview(d);
  const r = d.run;
  $("#btn-retry").disabled = r.status !== "failed";
  $("#btn-retry").textContent = r.status === "failed" ? `Retry failed run #${r.id}` : "Retry selected failed run";
  for (const id of ["#activity-run", "#decisions-run", "#preview-run"]) $(id).textContent = `Run #${r.id} · ${r.status}${r.dry_run ? " · dry-run" : ""}`;
}
function renderEmpty() {
  $("#timeline").innerHTML = `<li class="muted">No runs yet. Use “Run now” to start the pipeline.</li>`;
}

/* --------------------------------------------------------------- progress */
function stageMap(d) { const m = {}; for (const s of d.stages) m[s.name] = s; return m; }
function renderProgress(d) {
  const r = d.run, m = stageMap(d);
  $("#progress-bar").style.width = `${Math.round((r.progress || 0) * 100)}%`;
  $("#progress-run").innerHTML = `Run #${r.id} ${statusBadge(r.status)} ${Math.round((r.progress || 0) * 100)}%`;
  $("#stage-chips").innerHTML = state.stages.map((s) => `<span class="chip ${m[s.name]?.status || ""}">${esc(s.label)}</span>`).join("");
}

/* --------------------------------------------------------------- timeline */
const ICON = { succeeded: "✓", failed: "✕", running: "•", skipped: "–", pending: "" };
function detailChips(details) {
  if (!details) return "";
  return Object.entries(details).filter(([k]) => !["checks", "filtergraph"].includes(k)).map(([k, v]) => {
    let val = v;
    if (v && typeof v === "object") val = JSON.stringify(v);
    if (typeof val === "string" && val.length > 180) val = val.slice(0, 180) + "…";
    return `<span class="kvchip"><b>${esc(k.replace(/_/g, " "))}:</b> ${esc(val)}</span>`;
  }).join("");
}
function renderTimeline(d) {
  const m = stageMap(d), r = d.run;
  const items = state.stages.map((s) => {
    const st = m[s.name];
    const status = st ? st.status : (r.status === "running" || r.status === "queued" ? "pending" : "pending");
    return `<li class="${status}"><span class="node">${ICON[status] || ""}</span>
      <div class="tl-head"><span class="tl-title">${esc(s.label)}</span>${st ? statusBadge(st.status) : `<span class="badge">pending</span>`}
      ${st ? `<span class="tl-meta">${fmtTime(st.started_at, { seconds: true })}${st.finished_at ? " → " + fmtTime(st.finished_at, { seconds: true }) : ""} ${st.duration_ms != null ? "· " + fmtDur(st.duration_ms) : ""}</span>` : ""}</div>
      ${st ? `<div class="tl-details">${detailChips(st.details)}</div>` : ""}
      ${st && st.error ? `<div class="tl-error">${esc(st.error)}</div>` : ""}</li>`;
  });
  let head = `<li class="${r.status === "succeeded" ? "succeeded" : r.status === "failed" ? "failed" : r.status === "skipped" ? "skipped" : "running"}"><span class="node">▶</span>
    <div class="tl-head"><span class="tl-title">Run #${r.id} (${esc(r.trigger)}${r.slot_key ? " · " + esc(r.slot_key) : ""})</span>${statusBadge(r.status)}
    <span class="tl-meta">created ${fmtTime(r.created_at, { seconds: true })}${r.finished_at ? " · finished " + fmtTime(r.finished_at, { seconds: true }) : ""}</span></div>
    ${r.skip_reason ? `<div class="tl-details"><span class="kvchip"><b>skip reason:</b> ${esc(r.skip_reason)}</span></div>` : ""}
    ${r.error ? `<div class="tl-error">${esc(r.error)}</div>` : ""}</li>`;
  $("#timeline").innerHTML = head + (r.status === "skipped" && !d.stages.length ? "" : items.join(""));
}

/* -------------------------------------------------------------- decisions */
function renderDecisions(d) {
  const r = d.run, cands = d.candidates, decs = d.decisions;
  const byKind = {}; for (const x of decs) (byKind[x.kind] = byKind[x.kind] || []).push(x);
  const src = byKind.source_selection?.[0], clip = byKind.clip_selection?.slice(-1)[0], meta = byKind.metadata?.slice(-1)[0];

  const lim = r.evidence_limitations || [];
  $("#limitations").innerHTML = `<div class="card-head"><h3>⚠ Evidence limitations</h3></div>
    <div class="small">Claude uses the Anthropic Messages API, which cannot process raw audio or full video. Decisions are based on the evidence listed below — not on listening or watching.</div>
    ${lim.length ? `<ul class="small">${lim.map((l) => `<li>${esc(l)}</li>`).join("")}</ul>` : `<div class="muted small" style="margin-top:6px">Limitations will be listed once analysis runs.</div>`}`;

  const selected = cands.find((c) => c.selected) || cands.find((c) => c.video_id === r.source_video_id);
  const sresp = src?.response;
  $("#dl-status").textContent = selected?.download_status || "";
  $("#selected-source").innerHTML = selected ? `<div class="selected-source">
      <img src="${esc(selected.thumbnail)}" alt="">
      <div><div class="big">${esc(selected.title)}</div>
      <div class="muted small">${ytLink(selected.video_id)} · ${fmtSec(selected.duration)} · ${num(selected.view_count)} views</div>
      <div style="margin-top:8px">Score <span class="score">${sresp?.selection_score ?? selected.score ?? "—"}</span>/100 · rank ${selected.rank ?? "—"}</div>
      <div class="reason small" style="margin-top:6px">${esc(sresp?.explanation || selected.reasoning || "")}</div>
      ${sresp?.caveats?.length ? `<div class="subhead">Caveats</div><ul class="small">${sresp.caveats.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : ""}
      ${(byKind.source_reselection || []).map((x) => `<div class="subhead">Re-selection after download failure</div><div class="small">${esc(x.response.selected_video_id)} — ${esc(x.response.explanation)}</div>`).join("")}
      </div></div>` : "No selection yet.";

  const c = clip?.response;
  if (c) {
    const dur = clip.evidence?.audio?.duration || 1;
    const bins = clip.evidence?.audio?.bins || [];
    const energy = bins.map((b) => `<i class="energy" style="left:${(b.start / dur) * 100}%;height:${Math.max(6, b.relative_energy * 100)}%;width:${Math.max(0.5, ((b.end - b.start) / dur) * 100 - 0.2)}%"></i>`).join("");
    const alts = (c.alternatives_considered || []).map((a) => `<i class="alt" title="${esc(a.why_not_chosen)}" style="left:${(a.start_seconds / dur) * 100}%;width:${((a.end_seconds - a.start_seconds) / dur) * 100}%"></i>`).join("");
    const frames = (clip.evidence?.frames || []).filter((f) => f.file).map((f) => `<figure><img src="${esc(f.file)}" alt=""><figcaption>${fmtSec(f.time)}</figcaption></figure>`).join("");
    $("#clip-decision").innerHTML = `<div class="big">${fmtSec(c.start_seconds)} → ${fmtSec(c.end_seconds)} <span class="muted small">(${(c.end_seconds - c.start_seconds).toFixed(1)} s · ${esc(c.section_label)} · confidence ${(c.confidence * 100).toFixed(0)}%)</span></div>
      <div class="clip-range" title="Track timeline: bars = relative loudness, highlight = chosen clip, grey = alternatives">${energy}<i class="sel" style="left:${(c.start_seconds / dur) * 100}%;width:${((c.end_seconds - c.start_seconds) / dur) * 100}%"></i>${alts}</div>
      <div class="muted small">Track ${fmtSec(dur)} · tempo ${clip.evidence?.audio?.tempo_bpm ?? "—"} BPM · captions: ${clip.evidence?.captions?.available ? esc(clip.evidence.captions.kind) : "none"}</div>
      <div class="subhead">Why this section</div><div class="reason small">${esc(c.reasoning)}</div>
      <div class="subhead">Why it beats the alternatives</div><div class="reason small">${esc(c.why_better_than_alternatives)}</div>
      ${c.alternatives_considered?.length ? `<div class="subhead">Alternatives considered</div><ul class="small">${c.alternatives_considered.map((a) => `<li>${fmtSec(a.start_seconds)}–${fmtSec(a.end_seconds)}: ${esc(a.why_not_chosen)}</li>`).join("")}</ul>` : ""}
      ${c.evidence_limitations?.length ? `<div class="subhead">Limitations Claude acknowledged</div><ul class="small">${c.evidence_limitations.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}
      ${frames ? `<div class="subhead">Frames Claude saw</div><div class="frames">${frames}</div>` : ""}`;
  } else $("#clip-decision").textContent = "No clip decision yet.";

  $("#cand-count").textContent = cands.length ? `${cands.length} candidate(s)` : "";
  $("#candidates").innerHTML = cands.length ? `<tr><th>Rank</th><th></th><th>Video</th><th>Score</th><th>Claude's reasoning</th><th>Download</th></tr>` +
    cands.map((x) => `<tr class="${x.selected ? "selected" : ""}"><td>${x.rank ?? "—"}</td>
      <td><img class="thumb" loading="lazy" src="${esc(x.thumbnail)}" alt=""></td>
      <td><div>${ytLink(x.video_id, x.title)}</div><div class="muted small">${fmtSec(x.duration)} · ${num(x.view_count)} views${x.upload_date ? " · " + esc(x.upload_date) : ""}</div></td>
      <td>${x.score != null ? `<span class="score">${x.score}</span><div class="scorebar"><i style="width:${x.score}%"></i></div>` : "—"}</td>
      <td class="reason small">${esc(x.reasoning || "")}</td><td class="small">${esc(x.download_status || "")}</td></tr>`).join("") : `<tr><td class="muted">No candidates for this run.</td></tr>`;

  const m = r.metadata || meta?.response;
  $("#metadata").innerHTML = m ? `<div class="subhead" style="margin-top:0">Title options</div>
      <ol class="titles">${m.title_options.map((t) => `<li class="${t === m.recommended_title ? "rec" : ""}">${esc(t)}${t === m.recommended_title ? " ★ recommended" : ""}</li>`).join("")}</ol>
      <div class="subhead">Description</div><div class="desc">${esc(m.description)}</div>
      <div class="subhead">Hashtags</div><div class="tags">${m.hashtags.map((h) => `<span class="tag">${esc(h)}</span>`).join("")}</div>
      <div class="subhead">Strategy</div><div class="reason small">${esc(m.strategy_explanation)}</div>` : "Not generated yet.";

  const ev = src?.evidence;
  if (ev) {
    const an = ev.channel_analytics, tr = ev.music_trends;
    let html = `<div class="subhead" style="margin-top:0">Channel analytics</div>`;
    if (an && typeof an === "object") {
      html += `<div class="small">Period ${esc(an.period?.start)} → ${esc(an.period?.end)}</div><div class="tl-details">${detailChips(an.totals)}</div>`;
    } else html += `<div class="small muted">Unavailable — ${esc(an)}</div>`;
    html += `<div class="subhead">Music trends (YouTube Data API)</div>`;
    if (tr && typeof tr === "object") {
      for (const [region, items] of Object.entries(tr.regions || {})) {
        html += `<div class="small"><b>${esc(region)}</b></div><ol class="trend-list">${(items || []).slice(0, 6).map((i) => `<li>${esc(i.title)} <span class="muted">· ${esc(i.channel)} · ${num(i.views)} views</span></li>`).join("")}</ol>`;
      }
    } else html += `<div class="small muted">Unavailable — no trend claims allowed.</div>`;
    html += `<div class="subhead">Evidence used by Claude</div><ul class="small">${(sresp?.evidence_used || []).map((e) => `<li>${esc(e)}</li>`).join("")}</ul>`;
    $("#evidence").innerHTML = html;
  } else $("#evidence").textContent = "No evidence collected yet.";

  $("#raw-decisions").innerHTML = decs.length ? decs.map((x) => `<details class="raw"><summary>${esc(x.kind)} · ${esc(x.model)} · ${fmtTime(x.created_at, { seconds: true })}${x.usage ? ` · ${num(x.usage.input_tokens)} in / ${num(x.usage.output_tokens)} out tokens` : ""}</summary>
      <pre>${esc(JSON.stringify(x.response, null, 2))}</pre></details>`).join("") : `<div class="muted small">No decisions recorded.</div>`;
}

/* ---------------------------------------------------------------- preview */
function renderPreview(d) {
  const r = d.run, v = r.video_info, m = r.metadata;
  const phone = $("#phone");
  const src = v?.file;
  const cur = phone.querySelector("video");
  if (src) {
    if (!cur || cur.dataset.src !== src) phone.innerHTML = `<video controls playsinline preload="metadata" data-src="${esc(src)}" ${v.poster ? `poster="${esc(v.poster)}"` : ""} src="${esc(src)}"></video>`;
  } else phone.innerHTML = `<div class="muted center">No rendered Short for this run.</div>`;
  const upload = d.upload;
  $("#preview-info").innerHTML = `<div class="card-head"><h3>${esc(r.track_title || "—")}</h3>${v ? (v.valid ? `<span class="badge st-succeeded">validated ✓</span>` : `<span class="badge st-failed">validation failed</span>`) : `<span class="badge">not rendered</span>`}</div>
    <div class="kv">
      <div>Source video</div><div>${ytLink(r.source_video_id)}</div>
      <div>Clip</div><div>${r.clip_start != null ? `${fmtSec(r.clip_start)} → ${fmtSec(r.clip_end)} (${(r.clip_end - r.clip_start).toFixed(2)} s)` : "—"}</div>
      <div>Resolution</div><div>${v ? `${v.width}×${v.height} · ${esc(v.fps)} fps` : "—"}</div>
      <div>Duration</div><div>${v ? `${v.duration} s (video ${v.video_duration} s / audio ${v.audio_duration} s)` : "—"}</div>
      <div>Codecs</div><div>${v ? `${esc(v.video_codec)} / ${esc(v.audio_codec)} · ${(v.size_bytes / 1e6).toFixed(1)} MB` : "—"}</div>
      <div>Lyrics rendered</div><div>${v ? (v.lyric_cues_rendered ? `${v.lyric_cues_rendered} caption cue(s)` : "none (no captions available)") : "—"}</div>
      <div>Upload</div><div>${r.dry_run ? "Dry-run — not uploaded" : upload ? `${esc(upload.status)} · ${upload.youtube_video_id ? `<a target="_blank" rel="noopener" href="https://studio.youtube.com/video/${encodeURIComponent(upload.youtube_video_id)}/edit">${esc(upload.youtube_video_id)}</a>` : "—"} · ${esc(upload.privacy_status)}` : "—"}</div>
      <div>File</div><div class="mono">${src ? `<a href="${esc(src)}" target="_blank">${esc(src.split("/").pop())}</a>` : "—"}</div>
    </div>
    ${v ? `<div class="subhead">ffprobe validation</div><div class="checks">${Object.entries(v.checks).map(([k, ok]) => `<div class="${ok ? "ok" : "bad"}">${ok ? "✓" : "✕"} ${esc(k.replace(/_/g, " "))}</div>`).join("")}</div>` : ""}
    ${m ? `<div class="subhead">Recommended title</div><div><b>${esc(m.recommended_title)}</b></div>
    <div class="subhead">Description</div><div class="desc">${esc(m.description)}</div>
    <div class="tags">${m.hashtags.map((h) => `<span class="tag">${esc(h)}</span>`).join("")}</div>` : ""}`;
  renderInstagramCard(d);
}

function renderInstagramCard(d) {
  const r = d.run, ig = d.instagram, cfg = state.status?.config || {}, m = r.metadata;
  const card = $("#instagram-card");
  let body = "";
  if (!cfg.instagram_enabled) body = `<div class="muted small">Instagram publishing is off. Turn it on in <a href="#setup">Setup → Instagram Reels</a>.</div>`;
  else if (r.dry_run) body = `<div class="muted small">Dry-run: nothing is published to Instagram.</div>`;
  else if (ig && ig.status === "success") body = `<div>Published ✓ ${ig.permalink ? `<a href="${esc(ig.permalink)}" target="_blank" rel="noopener">${esc(ig.permalink)}</a>` : esc(ig.media_id)}</div><div class="muted small">${fmtTime(ig.uploaded_at)}</div>`;
  else if (ig && ig.status === "uploading") body = `<div>Uploading / processing on Instagram…</div>`;
  else {
    const canPublish = r.status === "succeeded" && r.output_path;
    body = `${ig?.status === "failed" ? `<div class="tl-error">${esc(ig.error || "failed")}</div>` : ""}
      ${ig?.status === "pending_approval" ? `<div class="small" style="margin-bottom:8px">Waiting for your approval.</div>` : ""}
      <div class="warnbox">Instagram has no private upload — publishing makes this Reel visible on @${esc(cfg.instagram_username || "your account")} immediately.</div>
      <button class="btn primary" id="btn-ig-publish" ${canPublish ? "" : "disabled"}>Publish to Instagram</button>`;
  }
  card.innerHTML = `<div class="card-head"><h3>Instagram Reel</h3>${ig ? statusBadge(ig.status) : ""}</div>${body}
    ${m?.instagram_caption ? `<div class="subhead">Caption (written by Claude)</div><div class="desc">${esc(m.instagram_caption)}</div>` : ""}`;
  const btn = $("#btn-ig-publish");
  if (btn) btn.addEventListener("click", async () => {
    if (!confirm("Publish this Reel to Instagram now? It will be visible publicly on your account.")) return;
    btn.disabled = true;
    try { const res = await api(`/api/runs/${r.id}/instagram`, { method: "POST" }); toast(res.message); }
    catch (e) { toast(e.message, true); btn.disabled = false; }
  });
}

/* ---------------------------------------------------------------- history */
async function loadHistory() {
  const q = encodeURIComponent($("#history-q").value.trim());
  const rows = await api(`/api/uploads?q=${q}&include_dry_runs=${$("#history-dry").checked}`);
  $("#history-table").innerHTML = `<tr><th>Date</th><th>Platform</th><th>Track</th><th>Source video</th><th>Published ID</th><th>Title</th><th>Privacy</th><th>Result</th></tr>` +
    (rows.length ? rows.map((u) => `<tr><td>${fmtTime(u.uploaded_at || u.created_at)}</td>
      <td><span class="platform ${esc(u.platform || "youtube")}">${u.platform === "instagram" ? "Instagram" : "YouTube"}</span></td>
      <td>${esc(u.track_title)}</td><td>${ytLink(u.source_video_id)}</td>
      <td>${u.platform === "instagram" ? (u.permalink ? `<a target="_blank" rel="noopener" href="${esc(u.permalink)}">${esc(u.media_id || "Reel")}</a>` : esc(u.media_id || "—"))
        : u.youtube_video_id ? `<a target="_blank" rel="noopener" href="https://studio.youtube.com/video/${encodeURIComponent(u.youtube_video_id)}/edit">${esc(u.youtube_video_id)}</a>` : "—"}</td>
      <td>${esc(u.title || "—")}</td><td>${esc(u.privacy_status || "—")}</td>
      <td>${statusBadge(u.status === "success" ? "succeeded" : u.status === "dry-run" || u.status === "pending_approval" ? "skipped" : u.status === "failed" ? "failed" : u.status)} ${u.status === "dry-run" ? '<span class="muted small">dry-run</span>' : ""}${u.error ? `<div class="small bad">${esc(u.error.slice(0, 160))}</div>` : ""}</td></tr>`).join("")
      : `<tr><td colspan="8" class="muted">No uploads yet.</td></tr>`);
}

/* ------------------------------------------------------------------- logs */
function logFilters() {
  return { date: $("#log-date").value, run: $("#log-run").value, level: $("#log-level").value, q: $("#log-q").value.trim() };
}
const LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];
function logLine(l) {
  return `<div class="logline"><span class="muted">${fmtTime(l.ts, { seconds: true })}</span><span class="lvl-${esc(l.level)}">${esc(l.level)}</span>
    <span class="muted">${l.run_id ? "#" + l.run_id : ""}</span><span class="muted">${esc(l.stage || l.logger || "")}</span><span class="msg">${esc(l.message)}</span></div>`;
}
async function loadLogs() {
  const f = logFilters();
  const p = new URLSearchParams({ limit: "800" });
  if (f.date) p.set("date", f.date); if (f.run) p.set("run_id", f.run); if (f.level) p.set("level", f.level); if (f.q) p.set("q", f.q);
  const rows = await api(`/api/logs?${p}`);
  const box = $("#logbox");
  box.innerHTML = rows.reverse().map(logLine).join("") || `<div class="muted" style="padding:8px 12px">No log entries match.</div>`;
  box.scrollTop = box.scrollHeight;
}
function appendLog(l) {
  if (!$("#log-live").checked) return;
  const f = logFilters();
  if (f.run && String(l.run_id) !== f.run) return;
  if (f.level && LEVELS.indexOf(l.level) < LEVELS.indexOf(f.level)) return;
  if (f.q && !l.message.toLowerCase().includes(f.q.toLowerCase())) return;
  if (f.date && f.date !== new Date().toISOString().slice(0, 10)) return;
  const box = $("#logbox");
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.insertAdjacentHTML("beforeend", logLine({ ...l, ts: new Date().toISOString() }));
  while (box.children.length > 1500) box.firstChild.remove();
  if (atBottom) box.scrollTop = box.scrollHeight;
}

/* ------------------------------------------------------------------ files */
async function loadFiles() {
  const f = await api("/api/files");
  $("#files-table").innerHTML = `<tr><th>File</th><th>Size</th><th>Modified</th><th></th></tr>` +
    (f.files.length ? f.files.map((x) => `<tr><td class="mono"><a href="${esc(x.url)}" target="_blank">${esc(x.name)}</a></td><td>${x.size_mb} MB</td>
      <td>${esc(x.modified)}</td><td><button class="btn small-btn" data-reveal="${esc(x.name)}">Show in Finder</button></td></tr>`).join("")
      : `<tr><td colspan="4" class="muted">No generated videos yet. Folder: <span class="mono">${esc(f.directory)}</span></td></tr>`);
  document.querySelectorAll("[data-reveal]").forEach((b) => b.addEventListener("click", () => api(`/api/files/reveal?name=${encodeURIComponent(b.dataset.reveal)}`, { method: "POST" }).catch((e) => toast(e.message, true))));
}

/* --------------------------------------------------------------- controls */
async function runNow() {
  try { const r = await api("/api/runs", { method: "POST" }); toast(`Run #${r.run_id} started`); state.followActive = true; await refreshAll(); selectRun(r.run_id, true); location.hash = "#activity"; }
  catch (e) { toast(e.message, true); }
}
function bindControls() {
  $("#btn-run").addEventListener("click", runNow);
  $("#btn-run-top").addEventListener("click", runNow);
  $("#btn-pause").addEventListener("click", () => api("/api/scheduler/pause", { method: "POST" }).then(() => { toast("Scheduler paused"); loadStatus(); }).catch((e) => toast(e.message, true)));
  $("#btn-resume").addEventListener("click", () => api("/api/scheduler/resume", { method: "POST" }).then(() => { toast("Scheduler active"); loadStatus(); }).catch((e) => toast(e.message, true)));
  $("#btn-retry").addEventListener("click", async () => {
    try { const r = await api(`/api/runs/${state.runId}/retry`, { method: "POST" }); toast(`Retry run #${r.run_id} started`); state.followActive = true; await refreshAll(); selectRun(r.run_id, true); }
    catch (e) { toast(e.message, true); }
  });
  $("#dry-toggle").addEventListener("change", async (ev) => {
    const enabled = ev.target.checked;
    if (!enabled && !confirm("Disable dry-run? Scheduled runs will upload videos to YouTube as PRIVATE.")) { ev.target.checked = true; return; }
    try { await api("/api/settings/dry-run", { method: "POST", body: JSON.stringify({ enabled }) }); toast(enabled ? "Dry-run enabled" : "Dry-run disabled — private uploads active"); }
    catch (e) { toast(e.message, true); ev.target.checked = !enabled; }
    loadStatus();
  });
  $("#btn-reveal").addEventListener("click", () => api("/api/files/reveal", { method: "POST" }).catch((e) => toast(e.message, true)));
  $("#run-select").addEventListener("change", (e) => selectRun(+e.target.value));
  $("#history-q").addEventListener("input", debounce(loadHistory, 250));
  $("#history-dry").addEventListener("change", loadHistory);
  for (const id of ["#log-date", "#log-run", "#log-level"]) $(id).addEventListener("change", loadLogs);
  $("#log-q").addEventListener("input", debounce(loadLogs, 300));
  // highlight active nav item on scroll
  const links = [...document.querySelectorAll("#nav a")];
  const obs = new IntersectionObserver((entries) => {
    for (const en of entries) if (en.isIntersecting) links.forEach((a) => a.classList.toggle("active", a.dataset.section === en.target.id));
  }, { rootMargin: "-40% 0px -55% 0px" });
  document.querySelectorAll(".section").forEach((s) => obs.observe(s));
}

/* -------------------------------------------------------------------- SSE */
const refreshDetail = debounce(() => loadDetail().catch(console.error), 300);
const refreshRuns = debounce(() => loadRuns().catch(console.error), 400);
const refreshStatus = debounce(() => loadStatus().catch(console.error), 400);
const refreshSide = debounce(() => { loadHistory().catch(console.error); loadFiles().catch(console.error); }, 1500);

function connect() {
  const es = new EventSource("/api/events");
  es.onopen = () => { $("#sse-dot").className = "dot on"; $("#sse-label").textContent = "Live"; };
  es.onerror = () => { $("#sse-dot").className = "dot off"; $("#sse-label").textContent = "Reconnecting…"; };
  es.onmessage = (msg) => {
    let ev; try { ev = JSON.parse(msg.data); } catch { return; }
    switch (ev.type) {
      case "hello": refreshAll(); break;
      case "log": appendLog(ev); break;
      case "run":
        refreshRuns(); refreshStatus(); refreshSide();
        if (ev.run && state.followActive && (ev.run.status === "running" || ev.run.status === "queued") && ev.run.id !== state.runId) selectRun(ev.run.id, true);
        if (ev.run && ev.run.id === state.runId) refreshDetail();
        if (ev.run && ev.run.status === "failed" && ev.run.finished_at) toast(`Run #${ev.run.id} failed`, true);
        break;
      case "stage": if (ev.stage?.run_id === state.runId) refreshDetail(); break;
      case "candidates": case "decision": if (ev.run_id === state.runId) refreshDetail(); break;
      case "upload_progress": $("#progress-run").textContent = `Uploading… ${ev.percent}%`; break;
      case "status": refreshStatus(); refreshSetupValues(); break;
    }
  };
}

async function refreshAll() {
  await Promise.allSettled([loadStatus(), loadRuns()]);
  await Promise.allSettled([loadDetail(), loadHistory(), loadLogs(), loadFiles()]);
}

function tickClock() {
  $("#clock").textContent = new Date().toLocaleString("en-IN", { timeZone: state.tz, weekday: "short", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }) + ` · ${state.tz}`;
}

bindControls();
bindSetup();
refreshAll().then(() => { if (state.status && !state.status.config.configured && !location.hash) location.hash = "#setup"; });
loadSetup().catch((e) => toast("Could not load Setup: " + e.message, true));
connect();
tickClock(); setInterval(tickClock, 1000);
setInterval(() => loadStatus().catch(() => {}), 30000);


/* ------------------------------------------------------------------ setup */
const setup = { schema: null, values: {}, dirty: {} };
const GROUP_INTRO = {
  channel: "Any YouTube channel with music videos. Only your own uploads are used as sources.",
  ai: "Claude chooses the source video, the clip and the metadata. Your key is stored in the macOS Keychain.",
  youtube: "Connect YouTube for analytics and private uploads: create a Google Cloud project, enable YouTube Data API v3 and YouTube Analytics API, create an OAuth client of type “Desktop app”, then upload its JSON here and click Connect.",
  instagram: "Publishes each Short as a Reel to an Instagram professional (Business/Creator) account. Requires a token with instagram_business_basic + instagram_business_content_publish.",
  branding: "How the rendered Short looks.",
  schedule: "When the automation runs. Missed slots (Mac asleep/off) are skipped, never caught up.",
  pipeline: "Which channel videos are eligible for Claude to consider.",
};
const TESTS = { channel: ["channel", "Verify channel"], ai: ["anthropic", "Test API key"], instagram: ["instagram", "Test Instagram"] };

async function loadSetup() {
  const cfg = await api("/api/config");
  setup.schema = cfg; setup.values = cfg.values; setup.dirty = {};
  renderSetup(cfg);
}
const refreshSetupValues = debounce(async () => {
  if (!setup.schema || Object.keys(setup.dirty).length) return; // never clobber unsaved edits
  try { await loadSetup(); } catch {}
}, 800);

function fieldInput(f, v) {
  const id = `cfg-${f.key}`;
  if (f.type === "bool") return `<label class="switch" style="margin:0"><input type="checkbox" id="${id}" ${v ? "checked" : ""}><span class="slider"></span><span class="small muted">${v ? "On" : "Off"}</span></label>`;
  if (f.type === "select") return `<select id="${id}">${f.options.map((o) => `<option ${o === v ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
  if (f.type === "secret") return `<div class="secret-row"><input type="password" id="${id}" autocomplete="off" placeholder="${v?.set ? "Saved " + esc(v.hint || "••••") + " — type to replace" : "Not set"}">${v?.set ? `<button class="btn small-btn" data-clear="${f.key}" type="button">Remove</button>` : ""}</div>`;
  if (f.type === "color") return `<div class="color-row"><input type="color" id="${id}" value="${esc(v || "#ffffff")}"><span class="mono small">${esc(v)}</span></div>`;
  if (f.type === "int") return `<input type="number" id="${id}" value="${esc(v)}" ${f.min != null ? `min="${f.min}"` : ""} ${f.max != null ? `max="${f.max}"` : ""}>`;
  const val = Array.isArray(v) ? v.join(", ") : v ?? "";
  return `<input type="text" id="${id}" value="${esc(val)}" placeholder="${esc(f.placeholder || "")}" spellcheck="false">`;
}

function renderSetup(cfg) {
  const s = state.status;
  const v = cfg.values, r = cfg.resolved;
  const steps = [
    [!!v.channel_url, "Add your YouTube channel URL and click Verify channel"],
    [!!v.anthropic_api_key?.set, "Add your Anthropic API key"],
    [!!s?.youtube_auth?.connected, "Connect YouTube (analytics + private uploads) — optional for dry-runs"],
    [!!v.instagram_enabled, "Optionally connect Instagram Reels"],
    [false, "Run a dry-run, review it, then turn off dry-run in Controls"],
  ];
  $("#setup-sub").textContent = `Saved permanently · secrets in ${cfg.secret_backend === "keychain" ? "macOS Keychain" : "data/secrets.json"}`;
  $("#setup-intro").innerHTML = `<div class="card-head"><h3>Getting started</h3>${r.channel_title ? `<span class="badge st-succeeded">${esc(r.channel_title)}</span>` : ""}</div>
    <div class="small muted">Everything you enter here is saved and reused every time the app starts — you only do this once.</div>
    <ol class="small">${steps.map(([done, t]) => `<li class="${done ? "done" : ""}">${done ? "✓ " : ""}${esc(t)}</li>`).join("")}</ol>`;

  const groups = cfg.groups.map((g) => {
    const fields = cfg.fields.filter((f) => f.group === g.id);
    let extra = "";
    if (g.id === "channel" && r.channel_title) extra = `<div class="small ok" style="margin-top:8px">✓ ${esc(r.channel_title)} (${esc(r.channel_id)}) · artist “${esc(r.artist)}” · handle ${esc(r.handle || "—")}</div>`;
    if (g.id === "instagram") extra = `<div class="warnbox" style="margin-top:12px">Instagram has no private or draft uploads. When enabled (and dry-run is off), Reels are published publicly. Choose “approval” to review each one first.</div>${r.instagram_username ? `<div class="small ok">✓ @${esc(r.instagram_username)}</div>` : ""}`;
    if (g.id === "youtube") extra = `<div id="yt-connect"></div>`;
    const test = TESTS[g.id];
    return `<div class="card" data-group="${g.id}"><div class="card-head"><h3>${esc(g.label)}</h3></div>
      <div class="small muted" style="margin:-6px 0 12px">${esc(GROUP_INTRO[g.id] || "")}</div>
      <div class="form-grid">${fields.map((f) => `<div class="fld" data-key="${f.key}"><label for="cfg-${f.key}">${esc(f.label)}${f.required ? ' <span class="req">*</span>' : ""}</label>
        ${fieldInput(f, v[f.key])}${f.help ? `<div class="help">${esc(f.help)}</div>` : ""}</div>`).join("")}</div>
      ${extra}
      ${test ? `<div class="group-actions"><button class="btn small-btn" data-test="${test[0]}" type="button">${test[1]}</button><span class="test-result" id="test-${test[0]}"></span></div>` : ""}
    </div>`;
  });
  $("#setup-groups").innerHTML = groups.join("");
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
    if (f.type === "bool") wrap.querySelector(".switch .small").textContent = val ? "On" : "Off";
    if (f.type === "color") wrap.querySelector(".mono").textContent = val;
    $("#setup-status").textContent = `${Object.keys(setup.dirty).length} unsaved change(s)`;
  });
  groups.addEventListener("click", async (e) => {
    const clear = e.target.closest("[data-clear]");
    if (clear) {
      if (!confirm("Remove this saved secret?")) return;
      try { await api("/api/config", { method: "PUT", body: JSON.stringify({ values: { [clear.dataset.clear]: "" } }) }); toast("Removed"); await loadSetup(); loadStatus(); }
      catch (err) { toast(err.message, true); }
      return;
    }
    const test = e.target.closest("[data-test]");
    if (test) {
      if (Object.keys(setup.dirty).length && !(await saveSetup(true))) return;
      const out = $(`#test-${test.dataset.test}`);
      out.className = "test-result muted"; out.textContent = "Testing…"; test.disabled = true;
      try { const res = await api(`/api/config/test/${test.dataset.test}`, { method: "POST" }); out.className = "test-result ok"; out.textContent = "✓ " + res.message; await loadSetup(); loadStatus(); }
      catch (err) { out.className = "test-result bad"; out.textContent = "✕ " + err.message; }
      finally { test.disabled = false; }
      return;
    }
    const act = e.target.closest("[data-yt]");
    if (act) youtubeAction(act.dataset.yt);
  });
  groups.addEventListener("change", async (e) => {
    if (e.target.id !== "yt-client-file" || !e.target.files.length) return;
    const content = await e.target.files[0].text();
    try { await api("/api/youtube/client-secret", { method: "POST", body: JSON.stringify({ content }) }); toast("Google OAuth client saved"); loadStatus(); }
    catch (err) { toast(err.message, true); }
    e.target.value = "";
  });
  $("#btn-save-setup").addEventListener("click", () => saveSetup(false));
}

async function saveSetup(quiet) {
  const changes = { ...setup.dirty };
  if (!Object.keys(changes).length) { if (!quiet) toast("No changes to save"); return true; }
  if (changes.instagram_enabled === true && !confirm("Enable Instagram publishing? Instagram has no private upload: when dry-run is off, Reels will be published publicly" + ((changes.instagram_mode || setup.values.instagram_mode) === "automatic" ? " automatically after every run." : " after you approve each one."))) return false;
  try {
    const res = await api("/api/config", { method: "PUT", body: JSON.stringify({ values: changes }) });
    toast(`Saved ${res.changed.length} setting(s)`);
    await loadSetup(); await loadStatus();
    return true;
  } catch (err) { $("#setup-status").textContent = err.message; toast(err.message, true); return false; }
}

function renderYouTubeConnect(s) {
  const box = document.getElementById("yt-connect"); if (!box) return;
  const a = s.youtube_auth || {};
  box.innerHTML = `<div class="subhead">YouTube connection</div>
    <div class="group-actions" style="margin-top:4px">
      <label class="btn small-btn" style="cursor:pointer">${a.client_secret_present ? "Replace" : "Upload"} OAuth client JSON<input type="file" id="yt-client-file" accept=".json,application/json" hidden></label>
      <span class="small ${a.client_secret_present ? "ok" : "muted"}">${a.client_secret_present ? "✓ client saved" : "no client file yet"}</span>
      ${a.connected ? `<button class="btn small-btn" data-test="youtube" type="button">Test connection</button><button class="btn small-btn" data-yt="disconnect" type="button">Disconnect</button>`
        : `<button class="btn small-btn primary" data-yt="connect" type="button" ${a.client_secret_present && a.state !== "waiting" ? "" : "disabled"}>Connect YouTube</button>`}
      <span class="test-result ${a.connected ? "ok" : a.state === "error" ? "bad" : "muted"}" id="test-youtube">${a.connected ? "✓ Connected" + (a.message ? " · " + esc(a.message) : "") : esc(a.message || "Not connected")}</span>
    </div>`;
}

async function youtubeAction(kind) {
  try {
    if (kind === "disconnect" && !confirm("Disconnect YouTube? Uploads stop and dry-run is re-enabled until you reconnect.")) return;
    const res = await api(`/api/youtube/${kind}`, { method: "POST" });
    toast(res.message || "Done"); loadStatus();
  } catch (err) { toast(err.message, true); }
}
