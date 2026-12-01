"""Pipeline orchestration: every stage is persisted and streamed live.

Order of operations (The model decides, Python gathers evidence and executes):
discovery → analytics → trends → Source selection → yt-dlp download
(→ ask the model for the next pick on failure) → audio/video analysis →
Clip selection → FFmpeg render + ffprobe validation → the model metadata →
private upload → privacy verification.
"""
from __future__ import annotations

import logging
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from ..config import settings
from ..db import Database
from ..events import EventBus
from ..logging_setup import current_run, current_stage
from ..system import notify
from ..segments import free_gaps, overlaps_used
from . import analysis, decisions, render, sources
from .llm_client import LLMClient, LLMError
from .schemas import RankedCandidate, SourceSelection
from .youtube_api import YouTubeAuthError, YouTubeService

log = logging.getLogger("pipeline")

STAGES: list[tuple[str, str]] = [
    ("discovery", "Candidate discovery"),
    ("analytics", "Analytics collection"),
    ("trends", "Trend collection"),
    ("source_selection", "Source selection"),
    ("download", "yt-dlp download"),
    ("analysis", "Audio/video analysis"),
    ("clip_selection", "Clip selection"),
    ("render", "FFmpeg rendering & validation"),
    ("metadata", "Metadata generation"),
    ("upload", "YouTube upload"),
    ("privacy", "Privacy verification"),
    ("playlist", "Add to playlist"),
]
STAGE_INDEX = {name: i for i, (name, _) in enumerate(STAGES)}
LABELS = dict(STAGES)


class SkipRun(Exception):
    """The slot is skipped for a recorded reason (e.g. no eligible track)."""

    def __init__(self, reason: str, needs_attention: bool = False):
        super().__init__(reason)
        self.needs_attention = needs_attention


class Cancelled(Exception):
    pass


class StageFailed(Exception):
    pass


@dataclass
class Deps:
    """Injectable integrations (replaced with mocks in tests)."""
    llm: LLMClient = field(default_factory=LLMClient)
    youtube_factory: Callable[[], YouTubeService] = YouTubeService
    list_channel_videos: Callable = sources.list_channel_videos
    video_metadata: Callable = sources.video_metadata
    download_video: Callable = sources.download_video
    notify: Callable = notify


class PipelineRunner:
    def __init__(self, db: Database, bus: EventBus, deps: Deps | None = None):
        self.db = db
        self.bus = bus
        self.deps = deps or Deps()
        self.stop_event = threading.Event()
        self._yt: YouTubeService | None = None
        self.store = None  # SettingsStore, set by the server to persist resolved identities

    # ------------------------------------------------------------- utilities
    @property
    def yt(self) -> YouTubeService:
        if self._yt is None:
            self._yt = self.deps.youtube_factory()
        return self._yt

    def _check_cancel(self) -> None:
        if self.stop_event.is_set():
            raise Cancelled("Application shutting down")

    def _emit_run(self, run_id: int) -> None:
        run = self.db.get_run(run_id)
        self.bus.publish("run", run=_public_run(run))

    def stage(self, run_id: int, name: str):
        runner = self

        class _Stage:
            def __init__(self):
                self.details: dict[str, Any] = {}
                self.status = "succeeded"
                self.id = None

            def __enter__(self):
                runner._check_cancel()
                current_stage.set(name)
                self.id = runner.db.start_stage(run_id, name, LABELS[name])
                progress = round(STAGE_INDEX[name] / len(STAGES), 3)
                runner.db.update_run(run_id, current_stage=name, progress=progress)
                runner.bus.publish("stage", stage=runner.db.get_stage(self.id))
                runner._emit_run(run_id)
                log.info("▶ %s", LABELS[name])
                return self

            def skip(self, reason: str):
                self.status = "skipped"
                self.details["skip_reason"] = reason

            def __exit__(self, exc_type, exc, tb):
                if exc is None:
                    st = runner.db.finish_stage(self.id, self.status, self.details)
                    log.info("✔ %s (%s, %.1fs)", LABELS[name], self.status, (st["duration_ms"] or 0) / 1000)
                elif isinstance(exc, SkipRun):
                    st = runner.db.finish_stage(self.id, "skipped", {**self.details, "skip_reason": str(exc)})
                else:
                    st = runner.db.finish_stage(self.id, "failed", self.details, error=str(exc)[:4000])
                    log.error("✖ %s failed: %s", LABELS[name], exc)
                runner.bus.publish("stage", stage=st)
                progress = round((STAGE_INDEX[name] + 1) / len(STAGES), 3)
                runner.db.update_run(run_id, progress=progress)
                runner._emit_run(run_id)
                current_stage.set(None)
                return False

        return _Stage()

    # ------------------------------------------------------------------ main
    def execute(self, run_id: int) -> str:
        """Run the pipeline for an existing run row. Returns the final status."""
        current_run.set(run_id)
        run = self.db.get_run(run_id)
        dry_run = bool(run["dry_run"])
        self.db.update_run(run_id, status="running", started_at=datetime.utcnow().isoformat(timespec="milliseconds") + "+00:00")
        self._emit_run(run_id)
        log.info("Run #%d started (trigger=%s, dry_run=%s)", run_id, run["trigger"], dry_run)
        work = settings.work_dir / f"run_{run_id}"
        status = "failed"
        self._yt = None  # pick up credentials connected/changed since the last run
        try:
            if not settings.channel_url:
                raise SkipRun("Setup required: add your YouTube channel URL in the dashboard's Setup section",
                              needs_attention=True)
            if not settings.groq_api_key:
                raise SkipRun("Setup required: add your Groq API key in the dashboard's Setup section",
                              needs_attention=True)
            if not dry_run and not settings.google_token_file.exists() and \
                    settings.google_token_file.with_name("token.expired.json").exists():
                raise YouTubeAuthError("YouTube sign-in expired — open the dashboard and click Reconnect YouTube. "
                                       "This Short is retried automatically after you reconnect.")
            resume = self._resume_state(run)
            if resume:
                self._from_upload(run_id, resume, dry_run)
            else:
                prev = self.db.get_run(run["retry_of"]) if run.get("retry_of") else None
                self._full(run_id, work, dry_run, prefer_source=(prev or {}).get("source_video_id"))
            status = "succeeded"
            self.db.update_run(run_id, status=status, progress=1.0, current_stage=None, finished_at=_now())
            log.info("Run #%d completed successfully%s", run_id, " (dry-run: nothing uploaded)" if dry_run else "")
        except SkipRun as e:
            status = "skipped"
            self.db.update_run(run_id, status=status, skip_reason=str(e), current_stage=None, finished_at=_now())
            log.warning("Run #%d skipped: %s", run_id, e)
            if e.needs_attention:
                self.deps.notify("Shorts automation needs attention", f"Run #{run_id} skipped: {e}")
        except Cancelled as e:
            self.db.update_run(run_id, status="failed", error=f"Cancelled: {e}", current_stage=None, finished_at=_now())
            log.warning("Run #%d cancelled: %s", run_id, e)
        except Exception as e:  # noqa: BLE001 - every failure is recorded
            msg = f"{type(e).__name__}: {e}"
            self.db.update_run(run_id, status="failed", error=msg[:4000], finished_at=_now())
            if isinstance(e, (LLMError, YouTubeAuthError, StageFailed)):
                log.error("Run #%d failed: %s", run_id, msg)
            else:
                log.exception("Run #%d failed", run_id)
            hint = " — re-authorize YouTube" if isinstance(e, YouTubeAuthError) else ""
            self.deps.notify("Shorts automation failed", f"Run #{run_id}: {msg[:180]}{hint}")
        finally:
            self._emit_run(run_id)
            current_run.set(None)
            if status == "succeeded":
                for name in ("source.mp4", "source.mkv", "source.webm", "audio.wav"):
                    try:
                        (work / name).unlink(missing_ok=True)
                    except OSError:
                        pass
                if not dry_run:
                    # Uploaded: drop all older videos and edits; keep only this run's Short for the dashboard.
                    cleanup_storage(run_id)
        return status

    # --------------------------------------------------------------- resume
    def _resume_state(self, run: dict) -> dict | None:
        """A retry of a run that failed at upload/privacy reuses its validated render."""
        if not run.get("retry_of"):
            return None
        prev = self.db.get_run(run["retry_of"])
        if not prev or not prev.get("output_path") or not prev.get("metadata") or not prev.get("video_info"):
            return None
        if not Path(prev["output_path"]).exists() or not (prev["video_info"] or {}).get("valid"):
            return None
        return prev

    def _from_upload(self, run_id: int, prev: dict, dry_run: bool) -> None:
        log.info("Resuming from run #%d: reusing its validated render and the model decisions", prev["id"])
        self.db.update_run(run_id, source_video_id=prev["source_video_id"], track_title=prev["track_title"],
                           source_thumbnail=prev["source_thumbnail"], clip_start=prev["clip_start"],
                           clip_end=prev["clip_end"], output_path=prev["output_path"], video_info=prev["video_info"],
                           metadata=prev["metadata"], evidence_limitations=prev["evidence_limitations"])
        for d in self.db.list_decisions(prev["id"]):
            self.db.save_decision(run_id, d["kind"], d["model"], d["evidence"],
                                  {**(d["response"] or {}), "_reused_from_run": prev["id"]}, d["usage"])
        cands = self.db.list_candidates(prev["id"])
        self.db.save_candidates(run_id, [c["metadata"] | {"video_id": c["video_id"]} for c in cands if c.get("metadata")])
        for c in cands:
            if c.get("rank") is not None:
                self.db.set_candidate(run_id, c["video_id"], rank=c["rank"], score=c["score"], reasoning=c["reasoning"],
                                      selected=c["selected"], download_status=c["download_status"])
        for name, _ in STAGES[: STAGE_INDEX["upload"]]:
            with self.stage(run_id, name) as st:
                st.skip(f"Reused from run #{prev['id']}")
        prev_upload = self.db.upload_for_run(prev["id"])
        prior_yt = prev_upload["youtube_video_id"] if prev_upload and prev_upload["status"] == "success" else None
        self._upload_and_verify(run_id, dry_run, prev["source_video_id"], prev["track_title"],
                                Path(prev["output_path"]), prev["metadata"], prior_youtube_id=prior_yt)

    # ----------------------------------------------------------------- full
    def _full(self, run_id: int, work: Path, dry_run: bool, prefer_source: str | None = None) -> None:
        work.mkdir(parents=True, exist_ok=True)
        limitations: list[str] = []

        # 1. Candidate discovery (metadata only — nothing is downloaded here).
        with self.stage(run_id, "discovery") as st:
            listing = self.deps.list_channel_videos(settings.channel_url, scan_limit=settings.scan_limit)
            channel_id = listing.get("channel_id") or settings.channel_id
            self._channel_id = channel_id
            if self.store and channel_id and (channel_id != settings.channel_id or
                                              listing.get("channel") != settings.channel_title):
                self.store.set_internal("channel_id", channel_id)
                self.store.set_internal("channel_title", listing.get("channel") or "")
                log.info("Channel resolved: %s (%s)", listing.get("channel"), channel_id)
            ranges = self.db.all_segment_ranges()
            st.details.update({"channel": listing.get("channel"), "channel_id": channel_id,
                               "videos_found": len(listing["entries"]), "videos_with_earlier_shorts": len(ranges)})
            excluded: dict[str, int] = {"no_unused_section": 0, "duration_out_of_range": 0, "live_or_upcoming": 0,
                                        "excluded_by_config": 0, "not_public": 0}
            pool = []
            for order, e in enumerate(listing["entries"]):  # the channel lists newest first
                if e["video_id"] in settings.exclude_video_ids:
                    excluded["excluded_by_config"] += 1
                    continue
                if e.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                    excluded["live_or_upcoming"] += 1
                    continue
                dur = e.get("duration")
                if dur is not None and not (settings.min_source_seconds <= dur <= settings.max_source_seconds):
                    excluded["duration_out_of_range"] += 1
                    continue
                pool.append(dict(e) | {"order": order})

            # Exact dates, durations and visibility for every remaining long video (cheap: 50 per API call).
            yt_public = self._public_yt()
            if yt_public and pool:
                try:
                    sources.enrich_from_data_api(pool, yt_public.video_details([c["video_id"] for c in pool]))
                    st.details["metadata_source"] = "YouTube Data API v3"
                except Exception as e:
                    log.warning("Data API enrichment failed, falling back to yt-dlp metadata: %s", e)
                    yt_public = None
            if not yt_public:
                st.details["metadata_source"] = "yt-dlp (metadata only)"
            before = len(pool)
            pool = [c for c in pool if c.get("privacy_status") in (None, "public")]
            excluded["not_public"] = before - len(pool)
            pool = [c for c in pool if not c.get("channel_id") or not channel_id or c["channel_id"] == channel_id]
            pool = [c for c in pool if c.get("duration") is None or
                    settings.min_source_seconds <= float(c["duration"]) <= settings.max_source_seconds]

            # Keep only videos that still have an unused stretch long enough for a Short.
            usable = []
            for c in pool:
                used = ranges.get(c["video_id"], [])
                gaps = free_gaps(float(c["duration"]), used, settings.clip_min_seconds) if c.get("duration") else [(0.0, 0.0)]
                if c.get("duration") and not gaps:
                    excluded["no_unused_section"] += 1
                    continue
                c["shorts_made"] = len(used)
                c["free_seconds"] = round(sum(e - s for s, e in gaps)) if c.get("duration") else None
                usable.append(c)

            recent, tier = _tier_candidates(usable, settings.recent_days, settings.max_candidates)
            eligible = recent
            st.details.update({"excluded": excluded, "long_public_videos_with_unused_sections": len(usable),
                               "tier": tier})
            if not eligible:
                raise SkipRun("No long public video with an unused section remains on the channel", needs_attention=True)

            if not yt_public:
                for c in eligible:
                    self._check_cancel()
                    try:
                        c.update(self.deps.video_metadata(c["video_id"]))
                        c["metadata_source"] = "yt-dlp"
                    except Exception as e:
                        log.warning("Metadata fetch failed for %s: %s", c["video_id"], e)
                eligible = [c for c in eligible if c.get("duration") is None or
                            settings.min_source_seconds <= float(c["duration"]) <= settings.max_source_seconds]
                eligible, tier = _tier_candidates(eligible, settings.recent_days, settings.max_candidates)
                st.details["tier"] = tier
            if not eligible:
                raise SkipRun("No eligible candidates after metadata validation", needs_attention=True)
            if prefer_source:  # a retry stays on the same video as the failed run
                same = next((c for c in usable if c["video_id"] == prefer_source), None)
                if same:
                    eligible = [same] + [c for c in eligible if c["video_id"] != prefer_source]
                    st.details["retry_same_video"] = prefer_source
                else:
                    prefer_source = None
                    log.warning("The failed run's video has no unused section left; choosing a video normally")
            self.db.save_candidates(run_id, eligible)
            st.details["eligible_candidates"] = len(eligible)
            st.details["candidate_order"] = [c["video_id"] for c in eligible]
            self.bus.publish("candidates", run_id=run_id)

        # 2. Analytics
        analytics: dict | None = None
        with self.stage(run_id, "analytics") as st:
            if not YouTubeService.oauth_available():
                st.skip("YouTube OAuth not authorized; analytics unavailable")
                limitations.append("Channel analytics unavailable (YouTube OAuth not authorized) — source choice used public metadata only.")
            else:
                try:
                    analytics = self.yt.channel_analytics()
                    st.details.update({"videos_with_analytics": len(analytics["per_video"]), "totals": analytics["totals"],
                                       "period": analytics["period"]})
                except Exception as e:
                    st.skip(f"Analytics request failed: {str(e)[:300]}")
                    limitations.append("Channel analytics request failed — not used as evidence.")

        # 3. Trends
        trends: dict | None = None
        with self.stage(run_id, "trends") as st:
            yt_public = self._public_yt()
            if not yt_public:
                st.skip("No YouTube API key or OAuth token; trend data unavailable")
                limitations.append("External music-trend data unavailable — no trend claims were allowed.")
            else:
                try:
                    trends = yt_public.music_trends(settings.trend_regions)
                    st.details["regions"] = {r: len(v.get("items", [])) for r, v in trends["regions"].items()}
                    st.details["source"] = trends["source"]
                except Exception as e:
                    st.skip(f"Trend request failed: {str(e)[:300]}")
                    limitations.append("Trend request failed — not used as evidence.")

        # 4. Source selection
        candidates = self.db.list_candidates(run_id)
        evidence = self._source_evidence(candidates, analytics, trends, limitations)
        with self.stage(run_id, "source_selection") as st:
            if prefer_source and prefer_source in {c["video_id"] for c in candidates}:
                sel = SourceSelection(
                    ranking=[RankedCandidate(video_id=prefer_source, rank=1, score=100,
                                             reasoning="Retry: same video as the failed run")],
                    selected_video_id=prefer_source, selection_score=100,
                    explanation="Retrying the same video as the previous attempt.", evidence_used=[], caveats=[])
                raw, usage = sel.model_dump(), {"input_tokens": 0, "output_tokens": 0, "calls": 0}
            else:
                sel, raw, usage = decisions.select_source(self.deps.llm, evidence)
            self.db.rank_candidates(run_id, [r.model_dump() for r in sel.ranking])
            self.db.save_decision(run_id, "source_selection", settings.groq_model, evidence, raw, usage)
            st.details.update({"selected_video_id": sel.selected_video_id, "selection_score": sel.selection_score,
                               "candidates_ranked": len(sel.ranking), "tokens": usage})
            self.bus.publish("decision", run_id=run_id, kind="source_selection")

        # 5. Download (only the selected video); ask the model for the next pick on failure.
        failures: list[dict] = []
        selected_id = sel.selected_video_id
        dl: dict | None = None
        with self.stage(run_id, "download") as st:
            for attempt in range(1, settings.max_download_attempts + 1):
                self._check_cancel()
                self.db.set_candidate(run_id, selected_id, selected=1, download_status="downloading")
                self.bus.publish("candidates", run_id=run_id)
                log.info("Downloading %s (attempt %d)", selected_id, attempt)
                try:
                    dl = self.deps.download_video(selected_id, work, evidence["channel"]["channel_id"])
                    self.db.set_candidate(run_id, selected_id, download_status="downloaded")
                    break
                except Exception as e:
                    log.warning("Download of %s failed: %s", selected_id, e)
                    self.db.set_candidate(run_id, selected_id, selected=0, download_status=f"failed: {str(e)[:200]}")
                    failures.append({"video_id": selected_id, "error": str(e)[:300]})
                    if attempt == settings.max_download_attempts:
                        break
                    nxt, nraw, nusage = decisions.select_next_source(self.deps.llm, evidence, raw, failures)
                    self.db.save_decision(run_id, "source_reselection", settings.groq_model,
                                          {"failures": failures}, nraw, nusage)
                    self.bus.publish("decision", run_id=run_id, kind="source_reselection")
                    selected_id = nxt.selected_video_id
            st.details.update({"attempts": len(failures) + (1 if dl else 0), "failures": failures})
            if not dl:
                raise StageFailed(f"All {len(failures)} download attempts failed")
            st.details.update({"video_id": selected_id, "size_mb": round(dl["size_bytes"] / 1e6, 1),
                               "captions": [{k: c[k] for k in ("lang", "kind")} for c in dl["captions"]]})
        cand = next(c for c in self.db.list_candidates(run_id) if c["video_id"] == selected_id)
        track_title = dl.get("track") or dl.get("title") or cand.get("title") or selected_id
        self.db.update_run(run_id, source_video_id=selected_id, track_title=dl.get("title") or track_title,
                           source_thumbnail=cand.get("thumbnail"))

        # 6. Analysis
        source_path = Path(dl["path"])
        with self.stage(run_id, "analysis") as st:
            wav = analysis.extract_audio(source_path, work / "audio.wav")
            audio = analysis.analyze_audio(wav)
            audio.pop("_series", None)
            cues, cap_meta = analysis.pick_captions(dl.get("captions") or [])
            frames = analysis.extract_frames(source_path, analysis.frame_times(audio["duration"], settings.llm_max_frames,
                                                                               audio["transitions"]), work / "frames")
            probe = analysis.ffprobe(source_path)
            v = next((s for s in probe["streams"] if s.get("codec_type") == "video"), {})
            st.details.update({"duration": audio["duration"], "tempo_bpm": audio["tempo_bpm"], "beats": audio["beat_count"],
                               "transitions": len(audio["transitions"]), "frames": len(frames),
                               "captions": f"{len(cues)} cues ({cap_meta['kind']}, {cap_meta['lang']})" if cap_meta else "none available",
                               "source_resolution": f"{v.get('width')}x{v.get('height')}"})
            if not cues:
                limitations.append("No captions/lyrics were available for this video; none were invented and no lyrics are shown.")
            elif cap_meta and cap_meta["kind"] == "auto-generated":
                limitations.append("Captions are YouTube auto-generated and may contain transcription errors.")
        limitations.insert(0, "The model did not listen to the audio or watch the full video. It received numeric audio "
                              f"features, {len(frames)} still frames, metadata"
                              + (", and captions." if cues else " (no captions)."))
        self.db.update_run(run_id, evidence_limitations=limitations)

        # 7. Clip selection
        used_ranges = [(s["clip_start"], s["clip_end"]) for s in self.db.segments_for_source(selected_id)]
        free = free_gaps(float(audio["duration"]), used_ranges, settings.clip_min_seconds)
        clip_evidence = {
            "track": {"title": dl.get("title"), "artist": dl.get("artist") or settings.effective_artist,
                      "description": (dl.get("description") or "")[:1500], "chapters": dl.get("chapters")},
            "audio": audio,
            "captions": {"available": bool(cues), "kind": cap_meta["kind"] if cap_meta else None,
                         "cues": cues[:250]},
            "frames": [{"time": f["time"]} for f in frames],
            "constraints": {"min_seconds": settings.clip_min_seconds, "max_seconds": settings.clip_max_seconds},
            "already_used_segments": [{"start": round(s, 1), "end": round(e, 1)} for s, e in used_ranges],
            "free_ranges": [{"start": round(s, 1), "end": round(e, 1)} for s, e in free],
            "limitations": limitations,
        }
        with self.stage(run_id, "clip_selection") as st:
            clip, craw, cusage = decisions.select_clip(self.deps.llm, clip_evidence, frames)
            stored_evidence = {**clip_evidence, "frames": [{"time": f["time"], "file": _media_rel(f["path"])} for f in frames]}
            self.db.save_decision(run_id, "clip_selection", settings.groq_model, stored_evidence, craw, cusage)
            start, end = round(clip.start_seconds, 3), round(clip.end_seconds, 3)
            self.db.update_run(run_id, clip_start=start, clip_end=end)
            st.details.update({"start": start, "end": end, "length": round(end - start, 2),
                               "section": clip.section_label, "confidence": clip.confidence, "tokens": cusage})
            self.bus.publish("decision", run_id=run_id, kind="clip_selection")

        # 8. Render + validate
        out_path = settings.output_dir / f"run_{run_id}_{selected_id}.mp4"
        with self.stage(run_id, "render") as st:
            info = render.render_short(source=source_path, start=start, end=end, out_path=out_path,
                                       work_dir=work / "render", cancel_check=self.stop_event.is_set)
            check = render.validate_output(out_path, end - start)
            check["poster"] = _media_rel(info["poster"]) if info.get("poster") else None
            check["file"] = _media_rel(str(out_path))
            self.db.update_run(run_id, output_path=str(out_path), video_info=check)
            st.details.update({k: check[k] for k in ("valid", "width", "height", "duration", "video_codec", "audio_codec")})
            st.details["checks"] = check["checks"]
            if not check["valid"]:
                raise StageFailed(f"ffprobe validation failed: {[k for k, v in check['checks'].items() if not v]}")

        # 9. Metadata
        with self.stage(run_id, "metadata") as st:
            clip_cues = [c for c in cues if c["end"] > start and c["start"] < end]
            meta_evidence = {
                "track": {"title": dl.get("title"), "artist": dl.get("artist") or settings.effective_artist,
                          "source_url": f"https://www.youtube.com/watch?v={selected_id}",
                          "original_description": (dl.get("description") or "")[:1200], "tags": cand["metadata"].get("tags")},
                "clip": {"start": start, "end": end, "section": clip.section_label, "why": clip.reasoning},
                "captions_in_clip": [c["text"] for c in clip_cues][:40],
                "source_selection_reasoning": sel.explanation,
                "trend_evidence": _trend_digest(trends),
                "channel_top_titles": _top_titles(candidates, analytics),
                "channel": {"handle": settings.effective_handle, "url": settings.channel_url,
                            "name": settings.channel_title},
                "limitations": limitations,
            }
            meta, mraw, musage = decisions.generate_metadata(self.deps.llm, meta_evidence)
            hashtags = meta.hashtags if any(h.lower() == "#shorts" for h in meta.hashtags) else meta.hashtags + ["#Shorts"]
            metadata = meta.model_dump() | {"hashtags": hashtags}
            self.db.save_decision(run_id, "metadata", settings.groq_model, meta_evidence, mraw, musage)
            self.db.update_run(run_id, metadata=metadata)
            st.details.update({"recommended_title": meta.recommended_title, "hashtags": hashtags, "tokens": musage})
            self.bus.publish("decision", run_id=run_id, kind="metadata")

        self._upload_and_verify(run_id, dry_run, selected_id, dl.get("title") or track_title, out_path, metadata)

    # --------------------------------------------------------- upload/verify
    def _upload_and_verify(self, run_id: int, dry_run: bool, source_id: str, track_title: str,
                           out_path: Path, metadata: dict, prior_youtube_id: str | None = None) -> None:
        want = "public" if settings.youtube_privacy == "public" else "private"
        if dry_run:
            with self.stage(run_id, "upload") as st:
                st.skip("Dry-run mode: nothing uploaded")
            with self.stage(run_id, "privacy") as st:
                st.skip("Dry-run mode: no upload to verify")
            with self.stage(run_id, "playlist") as st:
                st.skip("Dry-run mode: nothing uploaded")
            return

        if prior_youtube_id:
            # A retry after a later stage failed: the YouTube upload already succeeded.
            with self.stage(run_id, "upload") as st:
                st.skip(f"Already uploaded to YouTube as {prior_youtube_id} by the original run")
            with self.stage(run_id, "privacy") as st:
                st.skip("Verified by the original run")
            self.db.update_run(run_id, youtube_video_id=prior_youtube_id)
            self._playlist_stage(run_id, prior_youtube_id)
            return

        with self.stage(run_id, "upload") as st:
            run_row = self.db.get_run(run_id)
            c_start, c_end = run_row["clip_start"], run_row["clip_end"]
            used = [(s["clip_start"], s["clip_end"]) for s in self.db.segments_for_source(source_id)]
            if overlaps_used(c_start, c_end, used):
                raise SkipRun(f"Segment {c_start:.0f}–{c_end:.0f}s of {source_id} overlaps a Short already made; "
                              "refusing to repeat the same part of the video")
            today_start = _today_start_utc()
            if self.db.counts(today_start)["uploads_today"] >= settings.max_daily_uploads:
                raise SkipRun(f"Daily upload limit ({settings.max_daily_uploads}) already reached")
            me = self.yt.my_channel()
            expected = settings.channel_id or self._expected_channel(run_id)
            if expected and me["id"] != expected:
                raise YouTubeAuthError(f"Authorized channel {me['id']} ({me['title']}) is not the target channel {expected}")
            existing = self.yt.find_existing_upload(source_id, me["uploads_playlist"],
                                                    clip_start=c_start, clip_end=c_end,
                                                    title=metadata["recommended_title"])
            body = YouTubeService.build_upload_body(metadata["recommended_title"],
                                                    _compose_description(metadata, source_id),
                                                    [h.lstrip("#") for h in metadata["hashtags"]], source_id,
                                                    c_start, c_end)
            upload_id = self.db.create_upload(run_id, source_id, track_title, metadata["recommended_title"])
            if existing:
                log.warning("Found existing upload %s for source %s — recording it instead of re-uploading", existing, source_id)
                video_id = existing
                st.details["recovered_existing_upload"] = True
            else:
                last = {"p": -1}

                def progress(p: float) -> None:
                    pct = int(p * 100)
                    if pct >= last["p"] + 10:
                        last["p"] = pct
                        log.info("Upload progress %d%%", pct)
                        self.bus.publish("upload_progress", run_id=run_id, percent=pct)
                try:
                    video_id = self.yt.upload_video(out_path, body, progress)
                except Exception as e:
                    self.db.update_upload(upload_id, status="unknown" if "timeout" in str(e).lower() else "failed",
                                          error=str(e)[:1000])
                    raise
            self.db.update_upload(upload_id, youtube_video_id=video_id, status="success", uploaded_at=_now(),
                                  privacy_status=want)
            self.db.update_run(run_id, youtube_video_id=video_id)
            cand = next((c for c in self.db.list_candidates(run_id) if c["video_id"] == source_id), {})
            self.db.add_segment(source_id, track_title, cand.get("duration"), c_start, c_end, run_id, video_id,
                                metadata["recommended_title"], want)
            st.details.update({"youtube_video_id": video_id, "privacyStatus_requested": want, "publishAt": None,
                               "title": metadata["recommended_title"]})

        with self.stage(run_id, "privacy") as st:
            res = self.yt.verify_privacy(video_id)
            st.details.update(res)
            if not res.get("found"):
                raise StageFailed(f"Uploaded video {video_id} not found during verification")
            if res.get("privacyStatus") != want or res.get("publishAt"):
                self.yt.set_privacy(video_id, want)
                self.deps.notify("Shorts automation: privacy issue", f"Video {video_id} was not {want}; corrected to {want}.")
                res2 = self.yt.verify_privacy(video_id)
                st.details["after_fix"] = res2
                if res2.get("privacyStatus") != want:
                    raise StageFailed(f"Video {video_id} is {res2.get('privacyStatus')}, could not set it to {want}")
            self.db.update_upload(self.db.upload_for_run(run_id)["id"], privacy_status=res.get("privacyStatus", want))
        self._playlist_stage(run_id, video_id)

    def _playlist_stage(self, run_id: int, video_id: str) -> None:
        """Put the Short in the chosen playlist. Never fails the run: the upload itself already succeeded."""
        from .youtube_api import can_manage_playlists
        with self.stage(run_id, "playlist") as st:
            wanted = (settings.youtube_playlist or "").strip()
            if not wanted:
                st.skip("No playlist chosen in Settings")
                return
            if getattr(self.yt, "real", True) and not can_manage_playlists():
                st.skip("YouTube permission for playlists not granted yet — click Reconnect YouTube once")
                log.warning("Not added to playlist: reconnect YouTube to grant playlist access")
                return
            try:
                pl = self.yt.resolve_playlist(wanted)
                if not pl:
                    st.skip(f"Playlist “{wanted}” not found on the channel")
                    log.warning("Playlist %r not found on the channel; Short not added to a playlist", wanted)
                    return
                added = self.yt.add_to_playlist(pl["id"], video_id)
                st.details.update({"playlist": pl["title"], "playlist_id": pl["id"], "added": added})
                log.info("Added to playlist “%s”", pl["title"]) if added else log.info("Already in playlist “%s”", pl["title"])
            except Exception as e:  # noqa: BLE001
                st.skip(f"Could not add to playlist: {str(e)[:300]}")
                log.warning("Could not add the Short to playlist %r: %s", wanted, e)

    # --------------------------------------------------------------- helpers
    def _public_yt(self) -> YouTubeService | None:
        try:
            yt = self.yt
            return yt if yt.public_available() else None
        except Exception:
            return None

    def _expected_channel(self, run_id: int) -> str | None:
        for s in self.db.list_stages(run_id):
            if s["name"] == "discovery":
                return (s.get("details") or {}).get("channel_id")
        return None

    def _source_evidence(self, candidates: list[dict], analytics: dict | None, trends: dict | None,
                         limitations: list[str]) -> dict:
        per_video = (analytics or {}).get("per_video", {})
        stage_ch = getattr(self, "_channel_id", None)
        cands = []
        for c in candidates:
            m = c.get("metadata") or {}
            cands.append({
                "video_id": c["video_id"], "title": c["title"], "duration_seconds": c["duration"],
                "upload_date": m.get("upload_date"), "views": m.get("view_count"), "likes": m.get("like_count"),
                "comments": m.get("comment_count"),
                "description_excerpt": (m.get("description") or "")[:200],
                "is_recent": m.get("is_recent"), "shorts_made": m.get("shorts_made"), "free_seconds": m.get("free_seconds"),
                "analytics_last_365d": per_video.get(c["video_id"]),
            })
        return {
            "channel": {"url": settings.channel_url, "channel_id": settings.channel_id or stage_ch,
                        "videos_with_earlier_shorts": len(self.db.all_segment_ranges())},
            "candidates": cands,
            "channel_analytics": {"totals": analytics["totals"], "period": analytics["period"],
                                  "by_content_type": analytics.get("by_content_type")} if analytics else "unavailable",
            "music_trends": _trend_digest(trends) or "unavailable",
            "limitations": list(limitations),
            "constraints": {"clip_seconds": [settings.clip_min_seconds, settings.clip_max_seconds],
                            "note": "All candidates are the channel's own uploads and have not been used for a Short yet."},
        }


# ----------------------------------------------------------------- utilities
def _now() -> str:
    return datetime.utcnow().isoformat(timespec="milliseconds") + "+00:00"


def _today_start_utc() -> str:
    tz = ZoneInfo(settings.timezone)
    start_local = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(ZoneInfo("UTC")).isoformat(timespec="milliseconds")


def _media_rel(path: str | None) -> str | None:
    if not path:
        return None
    p = Path(path).resolve()
    for prefix, base in (("output", settings.output_dir), ("work", settings.work_dir)):
        try:
            return f"/media/{prefix}/" + p.relative_to(base.resolve()).as_posix()
        except ValueError:
            continue
    return None


def _trend_digest(trends: dict | None) -> dict | None:
    if not trends:
        return None
    out = {"source": trends.get("source"), "regions": {}}
    for region, data in trends.get("regions", {}).items():
        out["regions"][region] = [{"title": i["title"], "channel": i["channel"], "views": i["view_count"],
                                   } for i in data.get("items", [])[:8]]
    return out


def _top_titles(candidates: list[dict], analytics: dict | None) -> list[dict]:
    per = (analytics or {}).get("per_video", {})
    rows = [{"title": c["title"], "views_365d": (per.get(c["video_id"]) or {}).get("views"),
             "public_views": (c.get("metadata") or {}).get("view_count")} for c in candidates]
    return sorted(rows, key=lambda r: -(r["views_365d"] or r["public_views"] or 0))[:8]


def _public_run(run: dict | None) -> dict | None:
    if not run:
        return None
    return {k: v for k, v in run.items() if k not in ("metadata",)} | {"has_metadata": bool(run.get("metadata"))}


def _tier_candidates(videos: list[dict], recent_days: int, limit: int) -> tuple[list[dict], str]:
    """Recent long videos first (newest first). Older videos only when no recent video is usable;
    they are ordered by how few Shorts were already made from them, then newest first."""
    cutoff = (datetime.utcnow() - timedelta(days=recent_days)).date().isoformat()
    for c in videos:
        d = c.get("upload_date")
        c["is_recent"] = bool(d and d >= cutoff) if d else c.get("order", 99) < 3
    recent = sorted((c for c in videos if c["is_recent"]), key=lambda c: c.get("order", 0))
    if recent:
        return recent[:limit], "recent"
    older = sorted(videos, key=lambda c: (c.get("shorts_made", 0), c.get("order", 0)))
    return older[:limit], "older"


def _compose_description(metadata: dict, source_id: str) -> str:
    """Model-written text + full-track link + hashtags (#Shorts first), as a tidy block layout."""
    tags = sorted(metadata["hashtags"], key=lambda h: h.lower() != "#shorts")
    body = metadata["description"].strip()
    return f"{body}\n\n🎧 Full track: https://youtu.be/{source_id}\n\n{' '.join(tags)}"


def cleanup_storage(keep_run_id: int | None = None) -> dict:
    """Delete generated videos and edit leftovers; keep only the files of `keep_run_id`.

    Removes every render in the output folder (except the kept run's Short) and every
    per-run working folder. Source downloads and intermediates live in the working folders.
    """
    keep = f"run_{keep_run_id}_" if keep_run_id else None
    freed, files = 0, 0
    for f in settings.output_dir.glob("*"):
        if not f.is_file() or (keep and f.name.startswith(keep) and ".partial" not in f.name):
            continue
        try:
            freed += f.stat().st_size
            f.unlink()
            files += 1
        except OSError:
            pass
    for d in settings.work_dir.glob("run_*"):
        if d.is_dir():
            freed += sum(x.stat().st_size for x in d.rglob("*") if x.is_file())
            shutil.rmtree(d, ignore_errors=True)
            files += 1
    if files:
        log.info("Storage cleanup: removed %d item(s), freed %.1f MB", files, freed / 1e6)
    return {"removed": files, "freed_bytes": freed}
