"""Shared fixtures. Every external API (Anthropic, YouTube, yt-dlp) is mocked;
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
    monkeypatch.setattr(settings, "instagram_enabled", False)
    monkeypatch.setattr(settings, "instagram_mode", "automatic")
    monkeypatch.setattr(settings, "instagram_access_token", "")
    monkeypatch.setattr(settings, "instagram_user_id", "")
    monkeypatch.setattr(settings, "instagram_username", "")
    monkeypatch.setattr(settings, "instagram_api_host", "graph.instagram.com")
    monkeypatch.setattr(settings, "exclude_video_ids", set())
    monkeypatch.setattr(settings, "timezone", "Asia/Kolkata")
    monkeypatch.setattr(settings, "slots", ["11:00", "19:00"])
    monkeypatch.setattr(settings, "max_daily_uploads", 2)
    monkeypatch.setattr(settings, "dry_run_default", True)
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "log_dir", tmp_path / "logs")
    monkeypatch.setattr(settings, "google_token_file", tmp_path / "creds" / "token.json")
    monkeypatch.setattr(settings, "google_client_secrets", tmp_path / "creds" / "client_secret.json")
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-ant-test-key-000000000000")
    monkeypatch.setattr(settings, "youtube_api_key", "")
    monkeypatch.setattr(settings, "channel_id", "")
    monkeypatch.setattr(settings, "notifications_enabled", False)
    monkeypatch.setattr(settings, "claude_max_frames", 3)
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


# ---------------------------------------------------------------- fake Claude
class FakeAnthropic:
    """Mimics anthropic.Anthropic().messages.create with canned decisions."""

    def __init__(self, clip=(18.0, 42.0), source_pick=None, bad_first_clip=False):
        self.calls: list[dict] = []
        self.clip = clip
        self.source_pick = source_pick
        self.bad_first_clip = bad_first_clip
        self.messages = SimpleNamespace(create=self.create)

    def _reply(self, obj):
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(obj))],
                               usage=SimpleNamespace(input_tokens=100, output_tokens=50), stop_reason="end_turn")

    def create(self, **kw):
        self.calls.append(kw)
        system = kw["system"]
        user_text = " ".join(b.get("text", "") for m in kw["messages"] if m["role"] == "user"
                             for b in (m["content"] if isinstance(m["content"], list) else [{"text": m["content"]}]))
        if "music programming director" in system:
            first_text = kw["messages"][0]["content"][0]["text"]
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
            n_clip_calls = sum(1 for c in self.calls if "expert music editor" in c["system"])
            start, end = self.clip
            if self.bad_first_clip and n_clip_calls == 1:
                start, end = 0.0, 55.0  # 55 s: invalid, must be repaired
            return self._reply({
                "start_seconds": start, "end_seconds": end, "section_label": "hook",
                "reasoning": "High onset density and loudness.", "why_better_than_alternatives": "Others are quieter.",
                "alternatives_considered": [{"start_seconds": 0, "end_seconds": 20, "why_not_chosen": "Intro"}],
                "confidence": 0.7, "evidence_limitations": ["Did not hear the audio."]})
        if "Reels metadata" in system:
            return self._reply({
                "title_options": ["Title A", "Title B", "Title C"], "recommended_title": "Title B",
                "description": "Full track on the channel.", "hashtags": ["music", "#testartist", "#remix"],
                "instagram_caption": "Hook line 🎧\nTrack by Test Artist — full track on YouTube.\n#music #reels",
                "strategy_explanation": "Keyword-led titles."})
        raise AssertionError(f"Unexpected prompt: {system[:80]} / {user_text[:80]}")


# --------------------------------------------------------- fake Instagram API
class FakeInstagram:
    def __init__(self, fail_publish_times=0):
        self.containers: list[dict] = []
        self.published: list[str] = []
        self.fail_publish_times = fail_publish_times

    def account(self):
        return {"user_id": "17841400000000000", "username": "test_ig"}

    def refresh_token(self):
        return None

    def publishing_quota(self):
        return {"used": 0, "limit": 50}

    def create_container(self, caption, share_to_feed=True):
        self.containers.append({"caption": caption, "share_to_feed": share_to_feed, "uploaded": False})
        return f"c{len(self.containers)}"

    def upload_file(self, container_id, path):
        assert path.exists()
        self.containers[int(container_id[1:]) - 1]["uploaded"] = True

    def container_status(self, container_id):
        return {"status_code": "FINISHED"}

    def wait_until_ready(self, container_id, **kw):
        return None

    def publish(self, container_id):
        if self.fail_publish_times:
            self.fail_publish_times -= 1
            from app.pipeline.instagram import InstagramError
            raise InstagramError("Instagram API error: temporary (code 2)")
        self.published.append(container_id)
        return f"media{len(self.published)}"

    def permalink(self, media_id):
        return f"https://www.instagram.com/reel/{media_id}/"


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

    def find_existing_upload(self, source_id, playlist=None):
        return None

    def upload_private(self, path, body, progress_cb=None):
        assert body["status"]["privacyStatus"] == "private"
        assert "publishAt" not in body["status"]
        self.uploads.append({"path": str(path), "body": body})
        if progress_cb:
            progress_cb(1.0)
        return f"yt{len(self.uploads):09d}"

    def verify_private(self, vid):
        return {"found": True, "privacyStatus": self.privacy_after_upload, "publishAt": None, "uploadStatus": "uploaded"}

    def force_private(self, vid):
        self.forced.append(vid)
        self.privacy_after_upload = "private"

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
    def factory(claude=None, youtube=None, listing=None, fail_downloads=(), with_captions=True, ig=None):
        from app.pipeline.claude_client import ClaudeClient

        fake_claude = claude or FakeAnthropic()
        fake_yt = youtube or FakeYouTube()
        fake_ig = ig or FakeInstagram()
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

        deps = Deps(claude=ClaudeClient(client=fake_claude), youtube_factory=lambda: fake_yt,
                    list_channel_videos=lambda url, scan_limit=150: listing or make_listing(),
                    video_metadata=lambda vid: {"description": "d", "upload_date": "2025-01-01", "channel_id": CHANNEL_ID,
                                                "tags": ["music"], "view_count": 5},
                    download_video=download, instagram_factory=lambda: fake_ig,
                    notify=lambda t, m: notifications.append((t, m)))
        runner = PipelineRunner(db, EventBus(), deps)
        from app.settings_store import SettingsStore
        runner.store = SettingsStore(db)
        return SimpleNamespace(runner=runner, claude=fake_claude, yt=fake_yt, ig=fake_ig, downloads=downloads,
                               notifications=notifications)
    return factory
