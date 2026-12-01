"""DB, scheduler, validation, redaction and API tests (no external calls)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.events import EventBus
from app.logging_setup import redact
from app.pipeline.analysis import parse_vtt
from app.pipeline.schemas import MetadataResult, strict_schema, ClipSelection
from app.pipeline.youtube_api import YouTubeService
from app.scheduler import Manager, evaluate_slots, next_slot

IST = ZoneInfo("Asia/Kolkata")


# ----------------------------------------------------------------------- DB
def test_db_migrations_idempotent(db):
    assert db.init() == db.init()


def test_slot_key_prevents_duplicates(db):
    assert db.create_run("scheduled", True, slot_key="2026-01-01@11:00") is not None
    assert db.create_run("scheduled", True, slot_key="2026-01-01@11:00") is None


def test_interrupted_runs_marked_failed(db):
    rid = db.create_run("manual", True)
    db.update_run(rid, status="running")
    db.start_stage(rid, "download", "yt-dlp download")
    assert db.mark_interrupted_runs() == 1
    assert db.get_run(rid)["status"] == "failed"
    assert db.list_stages(rid)[0]["status"] == "failed"


# ---------------------------------------------------------------- scheduler
def test_evaluate_slots_due_missed_future():
    grace = timedelta(minutes=10)
    now = datetime(2026, 3, 1, 11, 5, tzinfo=IST)
    due, missed = evaluate_slots(now, IST, grace, lambda k: False)
    assert due == ["2026-03-01@11:00"] and missed == []
    now = datetime(2026, 3, 1, 19, 30, tzinfo=IST)  # woke from sleep long after both slots
    due, missed = evaluate_slots(now, IST, grace, lambda k: False)
    assert due == [] and missed == ["2026-03-01@11:00", "2026-03-01@19:00"]
    due, missed = evaluate_slots(now, IST, grace, lambda k: True)
    assert due == missed == []
    assert next_slot(datetime(2026, 3, 1, 20, 0, tzinfo=IST), IST) == datetime(2026, 3, 2, 11, 0, tzinfo=IST)


class StubRunner:
    def __init__(self):
        import threading
        self.stop_event = threading.Event()
        self.executed = []

    def execute(self, run_id):
        self.executed.append(run_id)
        return "succeeded"


def _manager(db):
    bus = EventBus()
    return Manager(db, bus, StubRunner())


def test_tick_runs_due_slot_once_and_skips_missed(db):
    async def go():
        m = _manager(db)
        m.set_paused(False)
        await m.tick(datetime(2026, 3, 1, 19, 2, tzinfo=IST))
        await asyncio.sleep(0.05)
        await m.tick(datetime(2026, 3, 1, 19, 3, tzinfo=IST))  # no duplicate
        await asyncio.sleep(0.05)
        return m
    m = asyncio.run(go())
    runs = {r["slot_key"]: r for r in db.list_runs()}
    assert runs["2026-03-01@11:00"]["status"] == "skipped" and "missed" in runs["2026-03-01@11:00"]["skip_reason"].lower()
    assert len(m.runner.executed) == 1
    assert runs["2026-03-01@19:00"]["trigger"] == "scheduled"


def test_paused_scheduler_skips_slot(db):
    async def go():
        m = _manager(db)
        m.set_paused(True)
        await m.tick(datetime(2026, 3, 1, 11, 1, tzinfo=IST))
        return m
    m = asyncio.run(go())
    r = db.list_runs()[0]
    assert r["status"] == "skipped" and "paused" in r["skip_reason"]
    assert m.runner.executed == []


def test_no_overlapping_runs(db):
    async def go():
        m = _manager(db)
        rid = db.create_run("manual", True)
        db.update_run(rid, status="running")
        res = await m.start_run("manual")
        res2 = await m.start_run("scheduled", slot_key="2026-03-01@11:00")
        return res, res2
    (rid, msg), (rid2, _) = asyncio.run(go())
    assert rid is None and "already in progress" in msg
    assert rid2 is None
    assert db.run_exists_for_slot("2026-03-01@11:00")  # recorded as skipped (overlap)


# --------------------------------------------------------------- validation
def test_strict_schema_is_closed():
    s = strict_schema(ClipSelection)
    assert s["additionalProperties"] is False
    assert set(s["required"]) == set(s["properties"])
    alt = s["properties"]["alternatives_considered"]["items"]
    assert alt["additionalProperties"] is False


def test_metadata_hashtags_normalized():
    m = MetadataResult(title_options=["a", "b", "c"], recommended_title="a", description="d",
                       hashtags=["music", "#Music", " #Remix "], strategy_explanation="s")
    assert m.hashtags == ["#music", "#Remix"]


def test_upload_body_always_private():
    body = YouTubeService.build_upload_body("T" * 150, "desc", ["a"], "abc-123")
    assert body["status"]["privacyStatus"] == "private"
    assert "publishAt" not in body["status"]
    assert len(body["snippet"]["title"]) == 100
    assert not any("iksrc" in t or any(ch.isdigit() for ch in t) for t in body["snippet"]["tags"])


def test_tags_and_hashtags_are_plain_words():
    from app.pipeline.schemas import MetadataResult
    from app.pipeline.youtube_api import clean_tags
    assert clean_tags(["#lofi", "chill 2024", "Late Night", "lofi", "123"]) == ["lofi", "chill", "Late Night"]
    m = MetadataResult(title_options=["a"], recommended_title="a", description="d", strategy_explanation="s",
                       hashtags=["#Shorts", "#IamKrish", "#vibes2024", "#abc_123", "#123", "#Lo-Fi"])
    assert m.hashtags == ["#Shorts", "#IamKrish", "#vibes", "#abc", "#LoFi"]


def test_expired_sign_in_is_detected_and_moved_aside(monkeypatch, tmp_path):
    from app.pipeline import youtube_api
    token = tmp_path / "token.json"
    monkeypatch.setattr(settings, "google_token_file", token)
    assert youtube_api.check_credentials() == "missing"
    (tmp_path / "token.expired.json").write_text("{}")
    assert youtube_api.check_credentials() == "expired"


def test_upload_refuses_non_private(tmp_path):
    yt = YouTubeService(creds=object(), data_api=object())
    with pytest.raises(ValueError):
        yt.upload_video(tmp_path / "x.mp4", {"status": {"privacyStatus": "unlisted"}})
    with pytest.raises(ValueError):
        yt.upload_video(tmp_path / "x.mp4", {"status": {"privacyStatus": "private", "publishAt": "2030-01-01T00:00:00Z"}})


def test_parse_vtt_dedupes_rolling_captions(tmp_path):
    p = tmp_path / "a.vtt"
    p.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhello\n\n00:00:02.000 --> 00:00:03.000\nhello\n\n"
                 "00:00:03.000 --> 00:00:04.000\nhello <c>world</c>\n")
    cues = parse_vtt(p)
    assert cues[0]["text"] == "hello" and cues[0]["end"] == 3.0
    assert cues[1]["text"] == "world"


# ---------------------------------------------------------------- security
def test_redaction():
    text = ("key gsk_api03-abcdefghijklmnop token ya29.a0AfH6SMBxxxxxxxxxxxx "
            'refresh_token="1//0gabcdefghijklmnopqrstuv" GOCSPX-abcdefghijkl')
    out = redact(text)
    for secret in ("gsk_api03", "ya29.a0", "1//0gabc", "GOCSPX-abc"):
        assert secret not in out
    assert redact(f"value {settings.groq_api_key}") == "value ***"


# --------------------------------------------------------------------- API
@pytest.fixture
def client(db):
    from app.server import create_app
    app = create_app(db=db, bus=EventBus(), start_scheduler=False, configure_logging=False)
    with TestClient(app) as c:
        yield c


def test_api_status_and_controls(client, db):
    s = client.get("/api/status").json()
    assert s["dry_run"] is True
    assert "groq_api_key" not in str(s).lower().replace("groq_configured", "")
    assert settings.groq_api_key not in str(s)
    assert len(s["stages"]) == 12
    assert client.post("/api/scheduler/pause").json() == {"paused": True}
    assert client.get("/api/status").json()["status"] == "Paused"
    assert client.post("/api/scheduler/resume").json() == {"paused": False}
    # Cannot leave dry-run without YouTube authorization
    r = client.post("/api/settings/dry-run", json={"enabled": False})
    assert r.status_code == 400
    assert client.get("/api/runs").json() == []
    assert client.get("/api/uploads").json() == []
    assert client.get("/").status_code == 200


def test_api_retry_only_failed(client, db):
    rid = db.create_run("manual", True, status="skipped")
    assert client.post(f"/api/runs/{rid}/retry").status_code == 409
    assert client.get(f"/api/runs/{rid}").json()["run"]["id"] == rid
    assert client.get("/api/runs/9999").status_code == 404


def test_api_logs_filter(client, db):
    db.insert_log("ERROR", "x", "boom", 1, "download")
    db.insert_log("INFO", "x", "fine", 2, "render")
    assert [l["message"] for l in client.get("/api/logs?level=ERROR").json()] == ["boom"]
    assert [l["message"] for l in client.get("/api/logs?run_id=2").json()] == ["fine"]


# ----------------------------------------------------------- metadata + cleanup
def test_description_layout_puts_link_and_hashtags_last():
    from app.pipeline.runner import _compose_description
    d = _compose_description({"description": "Hook.\n\nTrack: A | Artist: B", "hashtags": ["#Music", "#shorts", "#B"]}, "abc123")
    assert d == "Hook.\n\nTrack: A | Artist: B\n\n🎧 Full track: https://youtu.be/abc123\n\n#shorts #Music #B"


def test_metadata_rules_reject_caps_and_long_titles():
    from app.pipeline.decisions import generate_metadata
    from app.pipeline.llm_client import LLMError
    import json
    good = {"title_options": ["A fine hook – Track by Artist", "Second option here", "Third option here"],
            "recommended_title": "A fine hook – Track by Artist", "description": "Hook.\n\nTrack: T | Artist: A",
            "hashtags": ["#Shorts", "#A", "#B", "#C", "#D"], "strategy_explanation": "s"}

    class Fake:
        def __init__(self, replies): self.replies, self.n = replies, 0
        def create(self, body):
            r = self.replies[min(self.n, len(self.replies) - 1)]; self.n += 1
            return {"choices": [{"message": {"content": json.dumps(r)}, "finish_reason": "stop"}], "usage": {}}

    from app.pipeline.llm_client import LLMClient
    shouting = good | {"recommended_title": "SHOUTING TITLE HERE", "title_options": ["SHOUTING TITLE HERE", "b", "c"]}
    fake = Fake([shouting, good])
    meta, _, usage = generate_metadata(LLMClient(client=fake), {})
    assert meta.recommended_title == "A fine hook – Track by Artist" and usage["calls"] == 2  # repaired once
    with pytest.raises(LLMError):
        generate_metadata(LLMClient(client=Fake([good | {"description": "see https://x.com"}])), {})


def test_cleanup_storage_keeps_only_the_kept_run(tmp_path, monkeypatch):
    from app.pipeline import runner
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    out, work = settings.output_dir, settings.work_dir
    (work / "run_1").mkdir(parents=True); (work / "run_2").mkdir(parents=True)
    out.mkdir(parents=True, exist_ok=True)
    for n in ("run_1_a.mp4", "run_1_a.jpg", "run_2_b.mp4", "run_2_b.jpg", "run_2_b.partial.mp4"):
        (out / n).write_bytes(b"x" * 10)
    (work / "run_1" / "source.mp4").write_bytes(b"x" * 100)
    res = runner.cleanup_storage(2)
    assert sorted(p.name for p in out.iterdir()) == ["run_2_b.jpg", "run_2_b.mp4"]
    assert not list(work.glob("run_*")) and res["freed_bytes"] > 100


def test_strict_json_failure_falls_back_instead_of_failing_the_run():
    import json
    from app.pipeline.llm_client import GroqAPIError, LLMClient
    from app.pipeline.schemas import NextCandidate

    class Flaky:
        def __init__(self): self.bodies = []
        def create(self, body):
            self.bodies.append(body)
            if "response_format" in body:
                raise GroqAPIError(400, "Failed to validate JSON. Please adjust your prompt. See 'failed_generation' for more details.")
            ok = {"selected_video_id": "v1", "explanation": "e"}
            return {"choices": [{"message": {"content": json.dumps(ok)}, "finish_reason": "stop"}], "usage": {}}

    fake = Flaky()
    res, _, usage = LLMClient(client=fake).ask_json(system="s", content=[{"type": "text", "text": "x"}], model_cls=NextCandidate)
    assert res.selected_video_id == "v1" and len(fake.bodies) == 2 and "response_format" not in fake.bodies[1]
    assert "JSON schema" in fake.bodies[1]["messages"][0]["content"]


def test_tab_watch_heartbeats():
    from app.watchdog import TabWatch
    t = {"now": 0.0}
    w = TabWatch(grace_seconds=8, hidden_seconds=180, clock=lambda: t["now"])
    assert not w.should_stop()                         # nobody ever opened it: never stop
    w.beat("a"); t["now"] = 5
    assert not w.should_stop()                         # heartbeat still fresh
    w.beat("a"); t["now"] = 12
    assert not w.should_stop()                         # kept beating
    t["now"] = 25                                      # beats stopped (browser closed / killed)
    assert w.should_stop()
    t["now"] = 30; w.beat("b"); w.bye("b"); t["now"] = 31
    assert not w.should_stop()                         # reload: bye then new page beats in time
    w.beat("c"); t["now"] = 33
    assert not w.should_stop()
    w.bye("c"); t["now"] = 36                          # closed with a bye
    assert w.should_stop()
    t["now"] = 40; w.beat("h", hidden=True); t["now"] = 120
    assert not w.should_stop()                         # hidden tab gets the long allowance


def test_public_setting_controls_upload_privacy(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "youtube_privacy", "public")
    body = YouTubeService.build_upload_body("T", "d", ["a"], "abc")
    assert body["status"]["privacyStatus"] == "public" and "publishAt" not in body["status"]
    yt = YouTubeService(creds=object(), data_api=object())
    with pytest.raises(ValueError):  # body must match the setting
        yt.upload_video(tmp_path / "x.mp4", {"status": {"privacyStatus": "private"}})
    monkeypatch.setattr(settings, "youtube_privacy", "garbage")  # anything unknown stays private
    assert YouTubeService.build_upload_body("T", "d", [], "abc")["status"]["privacyStatus"] == "private"


# ---------------------------------------------------------------- segments
def test_segment_math():
    from app.segments import free_gaps, overlaps_used, merge
    assert merge([(10, 20), (18, 30), (40, 50)]) == [(10, 30), (40, 50)]
    assert free_gaps(100, [(10, 30), (40, 50)], 15) == [(30, 40)][:0] + [(50, 100)]  # 0-10 and 30-40 are too short
    assert free_gaps(100, [(0, 40), (50, 100)], 15) == []                           # exhausted video
    assert overlaps_used(25, 45, [(10, 30)]) and not overlaps_used(30.5, 55, [(10, 30)])  # 1 s slack, adjacent ok


def test_history_groups_segments_per_video(db):
    db.add_segment("v1", "Song", 200.0, 60, 85, 1, "yt1", "T1", "private")
    db.add_segment("v1", "Song", 200.0, 120, 150, 2, "yt2", "T2", "public")
    db.add_segment("v2", "Other", 180.0, 10, 40, 3, "yt3", "T3", "private")
    h = {g["source_video_id"]: g for g in db.history()}
    assert [(s["clip_start"], s["clip_end"]) for s in h["v1"]["segments"]] == [(60, 85), (120, 150)]
    assert h["v2"]["source_title"] == "Other" and set(h) == {"v1", "v2"}


def test_tiering_prefers_recent_then_older_with_fewest_shorts():
    from app.pipeline.runner import _tier_candidates
    from datetime import datetime, timedelta
    today = datetime.utcnow().date()
    vids = [{"video_id": "old1", "upload_date": str(today - timedelta(days=200)), "order": 5, "shorts_made": 2},
            {"video_id": "new1", "upload_date": str(today - timedelta(days=3)), "order": 0, "shorts_made": 0},
            {"video_id": "old2", "upload_date": str(today - timedelta(days=400)), "order": 9, "shorts_made": 0}]
    pool, tier = _tier_candidates([dict(v) for v in vids], 14, 5)
    assert tier == "recent" and [c["video_id"] for c in pool] == ["new1"]
    pool, tier = _tier_candidates([dict(v) for v in vids if v["video_id"] != "new1"], 14, 5)
    assert tier == "older" and [c["video_id"] for c in pool] == ["old2", "old1"]  # fewest Shorts first


def test_startup_cleanup_removes_all_videos_but_keeps_history(db, tmp_path, monkeypatch):
    from app.pipeline import runner
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    settings.output_dir.mkdir(parents=True, exist_ok=True); (settings.work_dir / "run_1").mkdir(parents=True)
    (settings.output_dir / "run_1_a.mp4").write_bytes(b"x")
    (settings.work_dir / "run_1" / "source.mkv").write_bytes(b"x")
    db.add_segment("v1", "Song", 200.0, 60, 85, 1, "yt1", "T1", "private")
    runner.cleanup_storage(None)
    assert not list(settings.output_dir.iterdir()) and not list(settings.work_dir.iterdir())
    assert db.segments_for_source("v1")  # the saved info is the reference point and stays


def test_stage_summary_per_run(db):
    rid = db.create_run("manual", True)
    sid = db.start_stage(rid, "render", "Render")
    db.finish_stage(sid, "succeeded")
    out = db.stage_summary([rid])
    assert out[rid][0]["name"] == "render" and out[rid][0]["status"] == "succeeded"
    assert db.stage_summary([]) == {}
