"""Setup persistence (any channel, no hardcoded keys) and Instagram publishing."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.events import EventBus
from app.logging_setup import redact
from app.pipeline.instagram import InstagramClient, InstagramError
from app.settings_store import SettingsError, SettingsStore
from tests.conftest import FakeInstagram


# ------------------------------------------------------------ persistence
def test_settings_survive_restart(db, monkeypatch):
    store = SettingsStore(db)
    assert store.secrets.backend == "file"
    store.update({"channel_url": "@someartist", "anthropic_api_key": "sk-ant-abcdefghijklmnop1234",
                  "slots": "20:30, 08:15", "timezone": "America/New_York", "trend_regions": "us,gb",
                  "artist_name": "Some Artist"})
    # Simulate a fresh process: wipe in-memory values, then load from SQLite + secret store.
    for k, v in {"channel_url": "", "anthropic_api_key": "", "slots": ["11:00"], "timezone": "UTC",
                 "trend_regions": [], "artist_name": ""}.items():
        monkeypatch.setattr(settings, k, v)
    SettingsStore(db).load()
    assert settings.channel_url == "https://www.youtube.com/@someartist"
    assert settings.anthropic_api_key == "sk-ant-abcdefghijklmnop1234"
    assert settings.slots == ["08:15", "20:30"]
    assert settings.timezone == "America/New_York"
    assert settings.trend_regions == ["US", "GB"]
    assert settings.effective_artist == "Some Artist"
    assert settings.effective_handle == "@someartist"
    # Secret is not in SQLite and the file fallback is private
    assert "sk-ant-abcdefghijklmnop1234" not in json.dumps(db.list_runs()) + str(db.get_setting("cfg.anthropic_api_key"))
    secret_file = settings.data_dir / "secrets.json"
    assert oct(secret_file.stat().st_mode)[-3:] == "600"


def test_values_never_expose_secrets(db):
    store = SettingsStore(db)
    store.update({"anthropic_api_key": "sk-ant-zzzzzzzzzzzzzzzz9876"})
    vals = store.values()
    assert vals["anthropic_api_key"] == {"set": True, "hint": "…9876"}
    assert "zzzz" not in json.dumps(vals)
    store.update({"anthropic_api_key": ""})  # remove
    assert store.values()["anthropic_api_key"]["set"] is False


@pytest.mark.parametrize("change,msg", [
    ({"channel_url": "https://example.com/me"}, "Channel URL"),
    ({"slots": "25:00"}, "Invalid slot"),
    ({"timezone": "Mars/Base"}, "Unknown time zone"),
    ({"brand_accent": "purple"}, "#RRGGBB"),
    ({"instagram_enabled": True}, "Instagram access token"),
    ({"anthropic_api_key": "not-a-key"}, "sk-ant-"),
    ({"min_source_seconds": 900, "max_source_seconds": 600}, "shorter"),
])
def test_settings_validation(db, change, msg):
    with pytest.raises(SettingsError, match=msg):
        SettingsStore(db).update(change)


def test_channel_change_resets_resolved_identity(db):
    store = SettingsStore(db)
    store.set_internal("channel_id", "UCold")
    store.set_internal("channel_title", "Old")
    store.update({"channel_url": "https://www.youtube.com/@newartist"})
    assert settings.channel_id == "" and settings.channel_title == ""


def test_redacts_instagram_token(monkeypatch):
    monkeypatch.setattr(settings, "instagram_access_token", "IGQWRPabcdefghijklmnop123456")
    assert "IGQWRP" not in redact("calling with IGQWRPabcdefghijklmnop123456")


def test_unconfigured_run_is_skipped(db, make_runner, monkeypatch):
    monkeypatch.setattr(settings, "channel_url", "")
    ctx = make_runner()
    rid = db.create_run("manual", True)
    assert ctx.runner.execute(rid) == "skipped"
    assert "Setup required" in db.get_run(rid)["skip_reason"]
    assert ctx.claude.calls == [] and ctx.downloads == []


def test_discovery_resolves_channel_identity(db, make_runner):
    ctx = make_runner()
    rid = db.create_run("manual", True)
    assert ctx.runner.execute(rid) == "succeeded"
    assert settings.channel_title == "Test" and settings.channel_id.startswith("UC")
    assert db.get_setting("cfg.channel_title") == "Test"
    assert settings.effective_artist == "Test"  # falls back to channel name


# --------------------------------------------------------------- Instagram
def _enable_ig(monkeypatch, mode="automatic"):
    monkeypatch.setattr(settings, "instagram_enabled", True)
    monkeypatch.setattr(settings, "instagram_mode", mode)
    monkeypatch.setattr(settings, "instagram_access_token", "IGQWRPtesttoken000000000000")


def test_instagram_automatic_publish(db, make_runner, monkeypatch):
    _enable_ig(monkeypatch)
    ctx = make_runner()
    rid = db.create_run("scheduled", dry_run=False)
    assert ctx.runner.execute(rid) == "succeeded"
    assert len(ctx.yt.uploads) == 1 and ctx.ig.published == ["c1"]
    assert ctx.ig.containers[0]["uploaded"] and "Test Artist" in ctx.ig.containers[0]["caption"]
    ig = db.upload_for_run(rid, "instagram")
    assert ig["status"] == "success" and ig["permalink"].startswith("https://www.instagram.com/reel/")
    assert settings.instagram_username == "test_ig"
    # YouTube track-reuse rules are unaffected by the Instagram row
    assert db.used_source_ids() == {"vid00000000"}
    assert db.counts("2000-01-01")["instagram_published"] == 1


def test_instagram_skipped_in_dry_run(db, make_runner, monkeypatch):
    _enable_ig(monkeypatch)
    ctx = make_runner()
    rid = db.create_run("manual", dry_run=True)
    assert ctx.runner.execute(rid) == "succeeded"
    assert ctx.ig.containers == [] and db.upload_for_run(rid, "instagram") is None


def test_instagram_approval_flow(db, make_runner, monkeypatch):
    _enable_ig(monkeypatch, mode="approval")
    ctx = make_runner()
    rid = db.create_run("scheduled", dry_run=False)
    assert ctx.runner.execute(rid) == "succeeded"
    assert ctx.ig.containers == []
    assert db.upload_for_run(rid, "instagram")["status"] == "pending_approval"
    assert ctx.runner.approve_instagram(rid) == "published"
    assert ctx.ig.published == ["c1"]
    assert db.instagram_upload_for_source("vid00000000")["status"] == "success"
    # A second approval cannot double-publish
    ctx.runner.approve_instagram(rid)
    assert ctx.ig.published == ["c1"]


def test_instagram_failure_retry_reuses_youtube_upload_and_container(db, make_runner, monkeypatch):
    _enable_ig(monkeypatch)
    ctx = make_runner(ig=FakeInstagram(fail_publish_times=1))
    r1 = db.create_run("manual", dry_run=False)
    assert ctx.runner.execute(r1) == "failed"
    assert len(ctx.yt.uploads) == 1  # YouTube succeeded before Instagram failed
    assert db.upload_for_run(r1, "instagram")["status"] == "failed"

    r2 = db.create_run("retry", dry_run=False, retry_of=r1)
    assert ctx.runner.execute(r2) == "succeeded"
    assert len(ctx.yt.uploads) == 1           # no duplicate YouTube upload
    assert len(ctx.ig.containers) == 1        # finished container reused, no re-upload
    assert ctx.ig.published == ["c1"]
    st = {s["name"]: s["status"] for s in db.list_stages(r2)}
    assert st["upload"] == "skipped" and st["instagram"] == "succeeded"


def test_instagram_client_graph_flow(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 2048)
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        url = str(req.url)
        if req.url.host == "rupload.facebook.com":
            assert "access_token" not in url
            assert req.headers["authorization"] == "OAuth TOKEN123456789"
            assert req.headers["file_size"] == "2048" and req.headers["offset"] == "0"
            return httpx.Response(200, json={"success": True})
        if url.startswith("https://graph.instagram.com/v23.0/me"):
            return httpx.Response(200, json={"user_id": "1784", "username": "artist"})
        if req.method == "POST" and url.split("?")[0].endswith("/1784/media"):
            body = dict(httpx.QueryParams(req.content.decode()))
            assert body["media_type"] == "REELS" and body["upload_type"] == "resumable"
            return httpx.Response(200, json={"id": "C1"})
        if "/C1" in url:
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if url.split("?")[0].endswith("/1784/media_publish"):
            return httpx.Response(200, json={"id": "M1"})
        if "/M1" in url:
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/reel/abc/"})
        return httpx.Response(404, json={"error": {"message": "unexpected " + url, "code": 100}})

    ig = InstagramClient("TOKEN123456789", http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    assert ig.account() == {"user_id": "1784", "username": "artist"}
    c = ig.create_container("caption", True)
    ig.upload_file(c, video)
    ig.wait_until_ready(c)
    assert ig.publish(c) == "M1"
    assert ig.permalink("M1").endswith("/abc/")


def test_instagram_client_errors(tmp_path):
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, json={"error": {"message": "boom", "code": 2, "is_transient": True}})
        return httpx.Response(400, json={"error": {"message": "Invalid OAuth access token", "code": 190}})

    ig = InstagramClient("T" * 20, user_id="1", http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    with pytest.raises(InstagramError, match="invalid or expired"):
        ig.account()
    assert calls["n"] == 2  # transient error retried once


# --------------------------------------------------------------------- API
@pytest.fixture
def client(db):
    from app.server import create_app
    app = create_app(db=db, bus=EventBus(), start_scheduler=False, configure_logging=False)
    with TestClient(app) as c:
        yield c


def test_config_api_roundtrip(client, monkeypatch):
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    cfg = client.get("/api/config").json()
    assert {g["id"] for g in cfg["groups"]} >= {"channel", "ai", "instagram"}
    r = client.put("/api/config", json={"values": {"anthropic_api_key": "sk-ant-qqqqqqqqqqqqqqqq4321",
                                                   "channel_url": "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv"}})
    assert r.status_code == 200, r.text
    assert "qqqq" not in r.text
    assert client.get("/api/status").json()["config"]["configured"] is True
    bad = client.put("/api/config", json={"values": {"slots": "noon"}})
    assert bad.status_code == 400 and "slot" in bad.json()["detail"].lower()
    assert client.put("/api/config", json={"values": {"nope": 1}}).status_code == 400


def test_run_now_requires_setup(client, monkeypatch):
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    r = client.post("/api/runs")
    assert r.status_code == 400 and "Setup" in r.json()["detail"]
    assert client.get("/api/status").json()["status"] == "Setup required"


def test_client_secret_upload_validation(client):
    assert client.post("/api/youtube/client-secret", json={"content": "{}"}).status_code == 400
    web = json.dumps({"web": {"client_id": "x.apps.googleusercontent.com", "client_secret": "s"}})
    assert client.post("/api/youtube/client-secret", json={"content": web}).status_code == 400
    ok = json.dumps({"installed": {"client_id": "123-abc.apps.googleusercontent.com", "client_secret": "GOCSPX-x",
                                   "project_id": "p"}})
    assert client.post("/api/youtube/client-secret", json={"content": ok}).status_code == 200
    assert oct(settings.google_client_secrets.stat().st_mode)[-3:] == "600"
    assert client.get("/api/status").json()["youtube_auth"]["client_secret_present"] is True


def test_instagram_publish_endpoint_requires_setup(client):
    assert client.post("/api/runs/1/instagram").status_code == 400
