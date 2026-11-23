"""Setup persistence (any channel, no hardcoded keys)."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.events import EventBus
from app.logging_setup import redact
from app.settings_store import SettingsError, SettingsStore


# ------------------------------------------------------------ persistence
def test_settings_survive_restart(db, monkeypatch):
    store = SettingsStore(db)
    assert store.secrets.backend == "file"
    store.update({"channel_url": "@someartist", "groq_api_key": "gsk_abcdefghijklmnop1234",
                  "slots": "20:30, 08:15", "timezone": "America/New_York", "trend_regions": "us,gb",
                  "artist_name": "Some Artist"})
    # Simulate a fresh process: wipe in-memory values, then load from SQLite + secret store.
    for k, v in {"channel_url": "", "groq_api_key": "", "slots": ["11:00"], "timezone": "UTC",
                 "trend_regions": [], "artist_name": ""}.items():
        monkeypatch.setattr(settings, k, v)
    SettingsStore(db).load()
    assert settings.channel_url == "https://www.youtube.com/@someartist"
    assert settings.groq_api_key == "gsk_abcdefghijklmnop1234"
    assert settings.slots == ["08:15", "20:30"]
    assert settings.timezone == "America/New_York"
    assert settings.trend_regions == ["US", "GB"]
    assert settings.effective_artist == "Some Artist"
    assert settings.effective_handle == "@someartist"
    # Secret is not in SQLite and the file fallback is private
    assert "gsk_abcdefghijklmnop1234" not in json.dumps(db.list_runs()) + str(db.get_setting("cfg.groq_api_key"))
    secret_file = settings.data_dir / "secrets.json"
    assert oct(secret_file.stat().st_mode)[-3:] == "600"


def test_values_never_expose_secrets(db):
    store = SettingsStore(db)
    store.update({"groq_api_key": "gsk_zzzzzzzzzzzzzzzz9876"})
    vals = store.values()
    assert vals["groq_api_key"] == {"set": True, "hint": "…9876"}
    assert "zzzz" not in json.dumps(vals)
    store.update({"groq_api_key": ""})  # remove
    assert store.values()["groq_api_key"]["set"] is False


@pytest.mark.parametrize("change,msg", [
    ({"channel_url": "https://example.com/me"}, "Channel URL"),
    ({"slots": "25:00"}, "Invalid slot"),
    ({"timezone": "Mars/Base"}, "Unknown time zone"),
    ({"groq_api_key": "not-a-key"}, "gsk_"),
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


# --------------------------------------------------------------------- API
@pytest.fixture
def client(db):
    from app.server import create_app
    app = create_app(db=db, bus=EventBus(), start_scheduler=False, configure_logging=False)
    with TestClient(app) as c:
        yield c


def test_config_api_roundtrip(client, monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    cfg = client.get("/api/config").json()
    assert {g["id"] for g in cfg["groups"]} >= {"channel", "ai"}
    r = client.put("/api/config", json={"values": {"groq_api_key": "gsk_qqqqqqqqqqqqqqqq4321",
                                                   "channel_url": "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv"}})
    assert r.status_code == 200, r.text
    assert "qqqq" not in r.text
    assert client.get("/api/status").json()["config"]["configured"] is True
    bad = client.put("/api/config", json={"values": {"slots": "noon"}})
    assert bad.status_code == 400 and "slot" in bad.json()["detail"].lower()
    assert client.put("/api/config", json={"values": {"nope": 1}}).status_code == 400


def test_run_now_requires_setup(client, monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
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
