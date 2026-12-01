"""Shared fixtures. Every external API (Groq, YouTube, yt-dlp) is mocked;
FFmpeg and librosa run for real on a small synthetic video."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.db import Database
from app.events import EventBus
from app.pipeline.runner import Deps, PipelineRunner

CHANNEL_ID = "UCtestchannel000000000000"


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_STORE", "file")  # never touch the real macOS Keychain in tests
    monkeypatch.setattr(settings, "channel_url", "https://www.youtube.com/@testmusic")
    monkeypatch.setattr(settings, "channel_title", "")
    monkeypatch.setattr(settings, "artist_name", "")
    monkeypatch.setattr(settings, "brand_handle", "")
    monkeypatch.setattr(settings, "exclude_video_ids", set())
    monkeypatch.setattr(settings, "timezone", "Asia/Kolkata")
    monkeypatch.setattr(settings, "slots", ["11:00", "19:00"])
    monkeypatch.setattr(settings, "max_daily_uploads", 2)
    monkeypatch.setattr(settings, "min_source_seconds", 30)
    monkeypatch.setattr(settings, "max_source_seconds", 3600)
    monkeypatch.setattr(settings, "recent_days", 14)
    monkeypatch.setattr(settings, "max_candidates", 25)
    monkeypatch.setattr(settings, "dry_run_default", True)
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "log_dir", tmp_path / "logs")
    monkeypatch.setattr(settings, "google_token_file", tmp_path / "creds" / "token.json")
    monkeypatch.setattr(settings, "google_client_secrets", tmp_path / "creds" / "client_secret.json")
    monkeypatch.setattr(settings, "groq_api_key", "gsk_test-key-000000000000")
    monkeypatch.setattr(settings, "youtube_api_key", "")
    monkeypatch.setattr(settings, "channel_id", "")
    monkeypatch.setattr(settings, "notifications_enabled", False)
    monkeypatch.setattr(settings, "llm_max_frames", 3)
    monkeypatch.setattr(settings, "render_preset", "ultrafast")
    settings.ensure_dirs()
    yield


@pytest.fixture
def db(tmp_path):
    d = Database(settings.db_path)
    d.init()
    return d


@pytest.fixture(scope="session")
def synthetic_video(tmp_path_factory) -> Path:
    """70 s 640x360 test video with a beeping (onset-rich) audio track."""
    out = tmp_path_factory.mktemp("media") / "src.mp4"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=70",
        "-f", "lavfi", "-i", "sine=f=330:beep_factor=6:d=70",
        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(out)], check=True)
    return out


VTT = """WEBVTT

00:00:20.000 --> 00:00:23.000
First lyric line

00:00:23.000 --> 00:00:27.500
Second lyric line
"""


# ---------------------------------------------------------------- fake model
class FakeGroq:
    """Stands in for the Groq transport: receives the chat body and returns canned decisions."""

    def __init__(self, clip=(18.0, 42.0), source_pick=None, bad_first_clip=False):
        self.calls: list[dict] = []
        self.clip = clip
        self.source_pick = source_pick
        self.bad_first_clip = bad_first_clip

    def _reply(self, obj):
        return {"choices": [{"message": {"content": json.dumps(obj)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50}}

    def create(self, body):
        self.calls.append(body)
        system = body["messages"][0]["content"]
        first_text = body["messages"][1]["content"]
        if "music programming director" in system:
            if "could not be downloaded" in first_text:
                failed = json.loads(first_text.split("could not be downloaded:\n")[1].split("\n\nRemaining")[0])
                remaining = json.loads(first_text.split("Remaining eligible candidate IDs: ")[1].split("\n")[0])
                pick = [r for r in remaining if r not in {f["video_id"] for f in failed}][0]
                return self._reply({"selected_video_id": pick, "explanation": "Next best after download failure."})
            ev = json.loads(first_text.split("Evidence (JSON):\n")[1].split("\n\nRank")[0])
            ids = [c["video_id"] for c in ev["candidates"]]
            pick = self.source_pick or ids[0]
            order = [pick] + [i for i in ids if i != pick]
            return self._reply({
                "ranking": [{"video_id": v, "rank": i + 1, "score": 90 - i * 10, "reasoning": f"Reason {v}"}
                            for i, v in enumerate(order)],
                "selected_video_id": pick, "selection_score": 90, "explanation": "Strongest engagement.",
                "evidence_used": ["public view counts"], "caveats": ["analytics unavailable"]})
        if "expert music editor" in system:
            n_clip_calls = sum(1 for c in self.calls if "expert music editor" in c["messages"][0]["content"])
            start, end = self.clip
            if self.bad_first_clip and n_clip_calls == 1:
                start, end = 0.0, 55.0  # 55 s: invalid, must be repaired
            return self._reply({
                "start_seconds": start, "end_seconds": end, "section_label": "hook",
                "reasoning": "High onset density and loudness.", "why_better_than_alternatives": "Others are quieter.",
                "alternatives_considered": [{"start_seconds": 0, "end_seconds": 20, "why_not_chosen": "Intro"}],
                "confidence": 0.7, "evidence_limitations": ["Did not hear the audio."]})
        if "YouTube Shorts copywriter" in system:
            return self._reply({
                "title_options": ["Title A", "Title B", "Title C"], "recommended_title": "Title B",
                "description": "Full track on the channel.", "hashtags": ["music", "#testartist", "#remix"],
                "strategy_explanation": "Keyword-led titles."})
        raise AssertionError(f"Unexpected prompt: {system[:80]} / {first_text[:80]}")


# ---------------------------------------------------------- fake YouTube API
class FakeYouTube:
    def __init__(self, privacy_after_upload="private"):
        self.uploads: list[dict] = []
        self.privacy_after_upload = privacy_after_upload
        self.forced = []

    def public_available(self):
        return False

    def my_channel(self):
        return {"id": CHANNEL_ID, "title": "Test", "custom_url": "@test", "uploads_playlist": "UUtest", "statistics": {}}

    def find_existing_upload(self, source_id, playlist=None, scan=100, clip_start=None, clip_end=None, title=None):
        return None

    def upload_video(self, path, body, progress_cb=None):
        assert body["status"]["privacyStatus"] in ("private", "public")
        assert "publishAt" not in body["status"]
        self.uploads.append({"path": str(path), "body": body})
        if progress_cb:
            progress_cb(1.0)
        return f"yt{len(self.uploads):09d}"

    real = False
    playlist_adds: list = []

    def resolve_playlist(self, wanted):
        return {"id": "PLglimpses", "title": "Glimpses!"} if wanted.lower() in ("glimpses!", "plglimpses") else None

    def add_to_playlist(self, pid, vid):
        self.playlist_adds.append((pid, vid))
        return True

    def verify_privacy(self, vid):
        return {"found": True, "privacyStatus": self.privacy_after_upload, "publishAt": None, "uploadStatus": "uploaded"}

    def set_privacy(self, vid, privacy="private"):
        self.forced.append(vid)
        self.privacy_after_upload = privacy

    def channel_analytics(self):
        raise AssertionError("analytics should not be called without OAuth")


def make_listing(n=3, durations=None):
    durations = durations or [70] * n
    return {"channel_id": CHANNEL_ID, "channel": "Test", "uploader_id": "@test", "entries": [
        {"video_id": f"vid{i:08d}", "title": f"Song {i} | Test Artist", "duration": durations[i], "view_count": 100 * (i + 1),
         "live_status": None, "thumbnail": f"https://i.ytimg.com/vi/vid{i:08d}/hqdefault.jpg", "url": "x"}
        for i in range(n)]}


@pytest.fixture
def make_runner(db, synthetic_video):
    def factory(llm=None, youtube=None, listing=None, fail_downloads=(), with_captions=True):
        from app.pipeline.llm_client import LLMClient

        fake_llm = llm or FakeGroq()
        fake_yt = youtube or FakeYouTube()
        downloads: list[str] = []
        notifications: list[tuple] = []

        def download(video_id, dest: Path, expected_channel):
            downloads.append(video_id)
            if video_id in fail_downloads:
                raise RuntimeError("HTTP Error 403: Forbidden")
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy(synthetic_video, dest / "source.mp4")
            caps = []
            if with_captions:
                (dest / "source.en.vtt").write_text(VTT)
                caps = [{"path": str(dest / "source.en.vtt"), "lang": "en", "kind": "uploaded"}]
            return {"path": str(dest / "source.mp4"), "size_bytes": (dest / "source.mp4").stat().st_size,
                    "title": f"Song for {video_id}", "duration": 70, "channel_id": CHANNEL_ID, "description": "desc",
                    "track": None, "artist": None, "captions": caps, "chapters": [], "downloaded_at": "now"}

        deps = Deps(llm=LLMClient(client=fake_llm), youtube_factory=lambda: fake_yt,
                    list_channel_videos=lambda url, scan_limit=150: listing or make_listing(),
                    video_metadata=lambda vid: {"description": "d", "upload_date": "2025-01-01", "channel_id": CHANNEL_ID,
                                                "tags": ["music"], "view_count": 5},
                    download_video=download,
                    notify=lambda t, m: notifications.append((t, m)))
        runner = PipelineRunner(db, EventBus(), deps)
        from app.settings_store import SettingsStore
        runner.store = SettingsStore(db)
        return SimpleNamespace(runner=runner, llm=fake_llm, yt=fake_yt, downloads=downloads,
                               notifications=notifications)
    return factory
