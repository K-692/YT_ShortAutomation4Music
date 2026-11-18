"""Pipeline orchestration: every stage is persisted and streamed live.

Order of operations (Claude decides, Python gathers evidence and executes):
discovery → analytics → trends → Claude source selection → yt-dlp download
(→ ask Claude for the next pick on failure) → audio/video analysis →
Claude clip selection → FFmpeg render + ffprobe validation → Claude metadata →
private upload → privacy verification.
"""
from __future__ import annotations

import logging
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from ..config import settings
from ..db import Database
from ..events import EventBus
from ..logging_setup import current_run, current_stage
from ..system import notify
from . import analysis, decisions, instagram, render, sources
from .claude_client import ClaudeClient, ClaudeError
from .youtube_api import YouTubeAuthError, YouTubeService

log = logging.getLogger("pipeline")

STAGES: list[tuple[str, str]] = [
    ("discovery", "Candidate discovery"),
    ("analytics", "Analytics collection"),
    ("trends", "Trend collection"),
    ("source_selection", "Claude source selection"),
    ("download", "yt-dlp download"),
    ("analysis", "Audio/video analysis"),
    ("clip_selection", "Claude clip selection"),
    ("render", "FFmpeg rendering & validation"),
    ("metadata", "Claude metadata generation"),
    ("upload", "YouTube upload"),
    ("privacy", "Privacy verification"),
    ("instagram", "Instagram Reel publish"),
]
STAGE_INDEX = {name: i for i, (name, _) in enumerate(STAGES)}
LABELS = dict(STAGES)


class SkipRun(Exception):
    """The slot is skipped for a recorded reason (e.g. no eligible track)."""

    def __init__(self, reason: str, needs_attention: bool = False):
        super().__init__(reason)
        self.needs_attention = needs_attention


class InstagramSkip(Exception):
    """Instagram is skipped for this run, without affecting the YouTube result."""


class Cancelled(Exception):
    pass


class StageFailed(Exception):
    pass


@dataclass
class Deps:
    """Injectable integrations (replaced with mocks in tests)."""
    claude: ClaudeClient = field(default_factory=ClaudeClient)
    youtube_factory: Callable[[], YouTubeService] = YouTubeService
    list_channel_videos: Callable = sources.list_channel_videos
    video_metadata: Callable = sources.video_metadata
    download_video: Callable = sources.download_video
    instagram_factory: Callable[[], "instagram.InstagramClient"] = instagram.client_from_settings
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
            if not settings.anthropic_api_key:
                raise SkipRun("Setup required: add your Anthropic API key in the dashboard's Setup section",
                              needs_attention=True)
            resume = self._resume_state(run)
            if resume:
                self._from_upload(run_id, resume, dry_run)
            else:
                self._full(run_id, work, dry_run)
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
            if isinstance(e, (ClaudeError, YouTubeAuthError, StageFailed)):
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
        log.info("Resuming from run #%d: reusing its validated render and Claude decisions", prev["id"])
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
    def _full(self, run_id: int, work: Path, dry_run: bool) -> None:
        work.mkdir(parents=True, exist_ok=True)
        limitations: list[str] = []

        # 1. Candidate discovery (metadata only — nothing is downloaded here).
        with self.stage(run_id, "discovery") as st:
            listing = self.deps.list_channel_videos(settings.channel_url, scan_limit=150)
            channel_id = listing.get("channel_id") or settings.channel_id
            self._channel_id = channel_id
            if self.store and channel_id and (channel_id != settings.channel_id or
                                              listing.get("channel") != settings.channel_title):
                self.store.set_internal("channel_id", channel_id)
                self.store.set_internal("channel_title", listing.get("channel") or "")
                log.info("Channel resolved: %s (%s)", listing.get("channel"), channel_id)
            used = self.db.used_source_ids()
            st.details.update({"channel": listing.get("channel"), "channel_id": channel_id,
                               "videos_found": len(listing["entries"]), "previously_uploaded_sources": len(used)})
            excluded: dict[str, int] = {"already_used": 0, "duration_out_of_range": 0, "live_or_upcoming": 0,
                                        "excluded_by_config": 0}
            eligible = []
            for e in listing["entries"]:
                if e["video_id"] in settings.exclude_video_ids:
                    excluded["excluded_by_config"] += 1
                    continue
                if e["video_id"] in used:
                    excluded["already_used"] += 1
                    continue
                if e.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                    excluded["live_or_upcoming"] += 1
                    continue
                dur = e.get("duration")
                if dur is not None and not (settings.min_source_seconds <= dur <= settings.max_source_seconds):
                    excluded["duration_out_of_range"] += 1
                    continue
                eligible.append(dict(e))
            eligible = eligible[: settings.max_candidates]
            st.details["excluded"] = excluded
            if not eligible:
                raise SkipRun("No eligible unused source track remains on the channel", needs_attention=True)

            yt_public = self._public_yt()
            if yt_public:
                try:
                    details = yt_public.video_details([c["video_id"] for c in eligible])
                    sources.enrich_from_data_api(eligible, details)
                    st.details["metadata_source"] = "YouTube Data API v3"
                except Exception as e:
                    log.warning("Data API enrichment failed, falling back to yt-dlp metadata: %s", e)
                    yt_public = None
            if not yt_public:
                st.details["metadata_source"] = "yt-dlp (metadata only)"
                for c in eligible:
                    self._check_cancel()
                    try:
                        c.update(self.deps.video_metadata(c["video_id"]))
                        c["metadata_source"] = "yt-dlp"
                    except Exception as e:
                        log.warning("Metadata fetch failed for %s: %s", c["video_id"], e)
            eligible = [c for c in eligible if not c.get("channel_id") or not channel_id or c["channel_id"] == channel_id]
            eligible = [c for c in eligible if c.get("duration") is None or
                        settings.min_source_seconds <= float(c["duration"]) <= settings.max_source_seconds]
            if not eligible:
                raise SkipRun("No eligible candidates after metadata validation", needs_attention=True)
            self.db.save_candidates(run_id, eligible)
            st.details["eligible_candidates"] = len(eligible)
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

        # 4. Claude source selection
        candidates = self.db.list_candidates(run_id)
        evidence = self._source_evidence(candidates, analytics, trends, limitations)
        with self.stage(run_id, "source_selection") as st:
            sel, raw, usage = decisions.select_source(self.deps.claude, evidence)
            self.db.rank_candidates(run_id, [r.model_dump() for r in sel.ranking])
            self.db.save_decision(run_id, "source_selection", settings.claude_model, evidence, raw, usage)
            st.details.update({"selected_video_id": sel.selected_video_id, "selection_score": sel.selection_score,
                               "candidates_ranked": len(sel.ranking), "tokens": usage})
            self.bus.publish("decision", run_id=run_id, kind="source_selection")

        # 5. Download (only the selected video); ask Claude for the next pick on failure.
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
                    nxt, nraw, nusage = decisions.select_next_source(self.deps.claude, evidence, raw, failures)
                    self.db.save_decision(run_id, "source_reselection", settings.claude_model,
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
        if self.db.used_source_ids() & {selected_id}:
            raise SkipRun(f"Source {selected_id} was uploaded by another run meanwhile; not reusing it")

        # 6. Analysis
        source_path = Path(dl["path"])
        with self.stage(run_id, "analysis") as st:
            wav = analysis.extract_audio(source_path, work / "audio.wav")
            audio = analysis.analyze_audio(wav)
            audio.pop("_series", None)
            cues, cap_meta = analysis.pick_captions(dl.get("captions") or [])
            frames = analysis.extract_frames(source_path, analysis.frame_times(audio["duration"], settings.claude_max_frames,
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
        limitations.insert(0, "Claude did not listen to the audio or watch the full video. It received numeric audio "
                              f"features, {len(frames)} still frames, metadata"
                              + (", and captions." if cues else " (no captions)."))
        self.db.update_run(run_id, evidence_limitations=limitations)

        # 7. Claude clip selection
        clip_evidence = {
            "track": {"title": dl.get("title"), "artist": dl.get("artist") or settings.effective_artist,
                      "description": (dl.get("description") or "")[:1500], "chapters": dl.get("chapters")},
            "audio": audio,
            "captions": {"available": bool(cues), "kind": cap_meta["kind"] if cap_meta else None,
                         "cues": cues[:250]},
            "frames": [{"time": f["time"]} for f in frames],
            "constraints": {"min_seconds": settings.clip_min_seconds, "max_seconds": settings.clip_max_seconds},
            "limitations": limitations,
        }
        with self.stage(run_id, "clip_selection") as st:
            clip, craw, cusage = decisions.select_clip(self.deps.claude, clip_evidence, frames)
            stored_evidence = {**clip_evidence, "frames": [{"time": f["time"], "file": _media_rel(f["path"])} for f in frames]}
            self.db.save_decision(run_id, "clip_selection", settings.claude_model, stored_evidence, craw, cusage)
            start, end = round(clip.start_seconds, 3), round(clip.end_seconds, 3)
            self.db.update_run(run_id, clip_start=start, clip_end=end)
            st.details.update({"start": start, "end": end, "length": round(end - start, 2),
                               "section": clip.section_label, "confidence": clip.confidence, "tokens": cusage})
            self.bus.publish("decision", run_id=run_id, kind="clip_selection")

        # 8. Render + validate
        out_path = settings.output_dir / f"run_{run_id}_{selected_id}.mp4"
        with self.stage(run_id, "render") as st:
            info = render.render_short(source=source_path, start=start, end=end, title=_display_title(dl, cand),
                                       artist=dl.get("artist") or settings.effective_artist, cues=cues, out_path=out_path,
                                       work_dir=work / "render", cancel_check=self.stop_event.is_set)
            check = render.validate_output(out_path, end - start)
            check["poster"] = _media_rel(info["poster"]) if info.get("poster") else None
            check["file"] = _media_rel(str(out_path))
            check["lyric_cues_rendered"] = info["lyric_cues_rendered"]
            self.db.update_run(run_id, output_path=str(out_path), video_info=check)
            st.details.update({k: check[k] for k in ("valid", "width", "height", "duration", "video_codec", "audio_codec")})
            st.details["checks"] = check["checks"]
            st.details["lyric_cues_rendered"] = info["lyric_cues_rendered"]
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
                "instagram": {"enabled": settings.instagram_enabled, "username": settings.instagram_username},
                "limitations": limitations,
            }
            meta, mraw, musage = decisions.generate_metadata(self.deps.claude, meta_evidence)
            hashtags = meta.hashtags if any(h.lower() == "#shorts" for h in meta.hashtags) else meta.hashtags + ["#Shorts"]
            metadata = meta.model_dump() | {"hashtags": hashtags}
            self.db.save_decision(run_id, "metadata", settings.claude_model, meta_evidence, mraw, musage)
            self.db.update_run(run_id, metadata=metadata)
            st.details.update({"recommended_title": meta.recommended_title, "hashtags": hashtags, "tokens": musage})
            self.bus.publish("decision", run_id=run_id, kind="metadata")

        self._upload_and_verify(run_id, dry_run, selected_id, dl.get("title") or track_title, out_path, metadata)

    # --------------------------------------------------------- upload/verify
    def _upload_and_verify(self, run_id: int, dry_run: bool, source_id: str, track_title: str,
                           out_path: Path, metadata: dict, prior_youtube_id: str | None = None) -> None:
        if dry_run:
            with self.stage(run_id, "upload") as st:
                st.skip("Dry-run mode: nothing uploaded")
            with self.stage(run_id, "privacy") as st:
                st.skip("Dry-run mode: no upload to verify")
            with self.stage(run_id, "instagram") as st:
                st.skip("Dry-run mode: nothing published")
            return

        if prior_youtube_id:
            # A retry after a later stage failed: the YouTube upload already succeeded.
            with self.stage(run_id, "upload") as st:
                st.skip(f"Already uploaded to YouTube as {prior_youtube_id} by the original run")
            with self.stage(run_id, "privacy") as st:
                st.skip("Verified by the original run")
            self.db.update_run(run_id, youtube_video_id=prior_youtube_id)
            self._instagram_stage(run_id, source_id, track_title, out_path, metadata)
            return

        with self.stage(run_id, "upload") as st:
            if source_id in self.db.used_source_ids():
                raise SkipRun(f"Source {source_id} already has an upload record; refusing duplicate upload")
            today_start = _today_start_utc()
            if self.db.counts(today_start)["uploads_today"] >= settings.max_daily_uploads:
                raise SkipRun(f"Daily upload limit ({settings.max_daily_uploads}) already reached")
            me = self.yt.my_channel()
            expected = settings.channel_id or self._expected_channel(run_id)
            if expected and me["id"] != expected:
                raise YouTubeAuthError(f"Authorized channel {me['id']} ({me['title']}) is not the target channel {expected}")
            existing = self.yt.find_existing_upload(source_id, me["uploads_playlist"])
            body = YouTubeService.build_upload_body(metadata["recommended_title"],
                                                    metadata["description"] + "\n\n" + " ".join(metadata["hashtags"]),
                                                    [h.lstrip("#") for h in metadata["hashtags"]], source_id)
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
                    video_id = self.yt.upload_private(out_path, body, progress)
                except Exception as e:
                    self.db.update_upload(upload_id, status="unknown" if "timeout" in str(e).lower() else "failed",
                                          error=str(e)[:1000])
                    raise
            self.db.update_upload(upload_id, youtube_video_id=video_id, status="success", uploaded_at=_now(),
                                  privacy_status="private")
            self.db.update_run(run_id, youtube_video_id=video_id)
            st.details.update({"youtube_video_id": video_id, "privacyStatus_requested": "private", "publishAt": None,
                               "title": metadata["recommended_title"]})

        with self.stage(run_id, "privacy") as st:
            res = self.yt.verify_private(video_id)
            st.details.update(res)
            if not res.get("found"):
                raise StageFailed(f"Uploaded video {video_id} not found during verification")
            if res.get("privacyStatus") != "private" or res.get("publishAt"):
                self.yt.force_private(video_id)
                self.deps.notify("Shorts automation: privacy issue", f"Video {video_id} was not private; forced to private.")
                res2 = self.yt.verify_private(video_id)
                st.details["after_fix"] = res2
                if res2.get("privacyStatus") != "private":
                    raise StageFailed(f"Video {video_id} is {res2.get('privacyStatus')}, could not force private")
            self.db.update_upload(self.db.upload_for_run(run_id)["id"], privacy_status=res.get("privacyStatus", "private"))

        self._instagram_stage(run_id, source_id, track_title, out_path, metadata)

    # ------------------------------------------------------------- instagram
    def _instagram_stage(self, run_id: int, source_id: str, track_title: str, out_path: Path, metadata: dict,
                         approved: bool = False) -> None:
        with self.stage(run_id, "instagram") as st:
            if not settings.instagram_enabled:
                st.skip("Instagram publishing is turned off (Setup → Instagram Reels)")
                return
            if not settings.instagram_access_token:
                st.skip("No Instagram access token configured")
                return
            existing = self.db.instagram_upload_for_source(source_id)
            if existing and existing["status"] == "success":
                st.skip(f"Already published to Instagram: {existing.get('permalink') or existing.get('media_id')}")
                return
            if settings.instagram_mode == "approval" and not approved:
                if not existing or existing["status"] != "pending_approval":
                    self.db.create_upload(run_id, source_id, track_title, metadata.get("recommended_title", ""),
                                          platform="instagram", status="pending_approval")
                st.skip("Awaiting your approval — use “Publish to Instagram” in Video Preview")
                self.bus.publish("status")
                return
            try:
                st.details.update(self._publish_instagram(run_id, source_id, track_title, out_path, metadata, existing))
            except InstagramSkip as e:
                st.skip(str(e))

    def _publish_instagram(self, run_id: int, source_id: str, track_title: str, out_path: Path, metadata: dict,
                           existing: dict | None) -> dict:
        ig = self.deps.instagram_factory()
        self._maybe_refresh_instagram_token(ig)
        acct = ig.account()
        if self.store and (acct.get("username") != settings.instagram_username):
            self.store.set_internal("instagram_username", acct.get("username") or "")
        try:
            quota = ig.publishing_quota()
            if quota.get("limit") and quota.get("used") is not None and quota["used"] >= quota["limit"]:
                raise InstagramSkip(f"Instagram publishing limit reached ({quota['used']}/{quota['limit']} in 24h)")
        except instagram.InstagramError as e:
            quota = {"error": str(e)[:200]}

        reuse = existing if existing and existing["status"] in ("uploading", "pending_approval", "failed") else None
        if reuse:
            row_id = reuse["id"]
            if reuse["run_id"] != run_id:
                row_id = self.db.create_upload(run_id, source_id, track_title, metadata.get("recommended_title", ""),
                                               platform="instagram")
                if reuse.get("container_id"):
                    self.db.update_upload(row_id, container_id=reuse["container_id"])
                if reuse["status"] == "pending_approval":
                    self.db.update_upload(reuse["id"], status="superseded")
            container = reuse.get("container_id")
        else:
            row_id = self.db.create_upload(run_id, source_id, track_title, metadata.get("recommended_title", ""),
                                           platform="instagram")
            container = None
        self.db.update_upload(row_id, status="uploading", error=None)

        caption = instagram.build_caption(metadata)
        try:
            if container:
                code = ig.container_status(container).get("status_code")
                if code in ("FINISHED", "IN_PROGRESS"):
                    log.info("Reusing Instagram container %s (%s) from an earlier attempt", container, code)
                else:
                    container = None
            if not container:
                container = ig.create_container(caption, settings.instagram_share_to_feed)
                self.db.update_upload(row_id, container_id=container)
                log.info("Uploading Reel to Instagram (container %s)", container)
                ig.upload_file(container, out_path)
            ig.wait_until_ready(container, cancel_check=self.stop_event.is_set)
            media_id = ig.publish(container)
        except Exception as e:
            self.db.update_upload(row_id, status="failed", error=str(e)[:1000])
            raise
        permalink = ig.permalink(media_id)
        self.db.update_upload(row_id, status="success", media_id=media_id, permalink=permalink, uploaded_at=_now())
        log.info("Published Instagram Reel %s %s", media_id, permalink or "")
        return {"instagram_media_id": media_id, "permalink": permalink, "account": acct.get("username"),
                "share_to_feed": settings.instagram_share_to_feed, "quota": quota}

    def _maybe_refresh_instagram_token(self, ig) -> None:
        if settings.instagram_api_host != "graph.instagram.com" or not self.store:
            return
        last = self.db.get_setting("instagram_token_refreshed_at")
        if last and (datetime.utcnow() - datetime.fromisoformat(last)).days < 7:
            return
        try:
            data = ig.refresh_token()
        except instagram.InstagramError as e:
            log.warning("Instagram token refresh failed: %s", e)
            return
        if data and data.get("access_token"):
            self.store.secrets.set("instagram_access_token", data["access_token"])
            settings.instagram_access_token = data["access_token"]
            self.db.set_setting("instagram_token_refreshed_at", datetime.utcnow().isoformat())
            log.info("Instagram access token refreshed (valid ~%d days)", int(data.get("expires_in", 0)) // 86400)

    def approve_instagram(self, run_id: int) -> str:
        """Publish a finished run's Short to Instagram after the user approves it."""
        current_run.set(run_id)
        try:
            run = self.db.get_run(run_id)
            if not run or run["dry_run"] or run["status"] != "succeeded":
                raise StageFailed("Only successful non-dry-run runs can be published to Instagram")
            if not run.get("output_path") or not Path(run["output_path"]).exists() or not run.get("metadata"):
                raise StageFailed("The rendered Short or its metadata is missing")
            self._instagram_stage(run_id, run["source_video_id"], run["track_title"], Path(run["output_path"]),
                                  run["metadata"], approved=True)
            return "published"
        except (SkipRun, InstagramSkip) as e:
            log.warning("Instagram publish skipped: %s", e)
            return f"skipped: {e}"
        except Exception as e:
            log.error("Instagram publish failed for run #%d: %s", run_id, e)
            self.deps.notify("Instagram publish failed", f"Run #{run_id}: {str(e)[:180]}")
            return f"failed: {e}"
        finally:
            self.db.update_run(run_id, current_stage=None, progress=1.0)
            self._emit_run(run_id)
            current_run.set(None)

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
                "comments": m.get("comment_count"), "tags": m.get("tags"),
                "description_excerpt": (m.get("description") or "")[:500],
                "chapters": m.get("chapters"),
                "analytics_last_365d": per_video.get(c["video_id"]),
            })
        return {
            "channel": {"url": settings.channel_url, "channel_id": settings.channel_id or stage_ch,
                        "previously_used_sources": len(self.db.used_source_ids())},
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


def _display_title(dl: dict, cand: dict) -> str:
    title = dl.get("track") or dl.get("title") or cand.get("title") or ""
    for sep in (" | ", " || "):
        if sep in title:
            title = title.split(sep)[0]
    return title.strip()


def _trend_digest(trends: dict | None) -> dict | None:
    if not trends:
        return None
    out = {"source": trends.get("source"), "regions": {}}
    for region, data in trends.get("regions", {}).items():
        out["regions"][region] = [{"title": i["title"], "channel": i["channel"], "views": i["view_count"],
                                   "tags": i["tags"][:6]} for i in data.get("items", [])[:15]]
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


def cleanup_old_work(keep_last: int = 20) -> None:
    dirs = sorted(settings.work_dir.glob("run_*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for d in dirs[keep_last:]:
        shutil.rmtree(d, ignore_errors=True)
