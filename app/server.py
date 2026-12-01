"""FastAPI backend: REST API, SSE live stream, static dashboard, media files."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from typing import Any

from .config import BASE_DIR, settings
from .db import Database
from .events import EventBus, bus as default_bus
from .logging_setup import setup_logging
from .pipeline.runner import STAGES, Deps, PipelineRunner, _public_run, _today_start_utc
from .scheduler import Manager
from .watchdog import TabWatch
from .settings_store import SettingsError, SettingsStore
from .system import reveal_in_finder, tool_status

log = logging.getLogger("server")
STATIC = BASE_DIR / "app" / "static"


class Toggle(BaseModel):
    enabled: bool


class ConfigUpdate(BaseModel):
    values: dict[str, Any]


class ClientSecret(BaseModel):
    content: str


async def _json_body(request: Request) -> dict:
    try:  # sendBeacon posts text/plain, so don't rely on the content type
        d = json.loads((await request.body()) or b"{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _can_manage_playlists() -> bool:
    from .pipeline.youtube_api import can_manage_playlists
    return can_manage_playlists()


def create_app(db: Database | None = None, bus: EventBus | None = None, deps: Deps | None = None,
               start_scheduler: bool = True, configure_logging: bool = True) -> FastAPI:
    settings.ensure_dirs()
    db = db or Database(settings.db_path)
    bus = bus or default_bus
    db.init()
    store = SettingsStore(db)
    store.load()  # saved Setup values override .env for this and every future session
    if configure_logging:
        setup_logging(db, bus)
    runner = PipelineRunner(db, bus, deps)
    runner.store = store
    manager = Manager(db, bus, runner)
    yt_auth: dict[str, Any] = {"state": "idle", "message": ""}

    watch = TabWatch()
    loop_ref: dict[str, Any] = {}

    async def _auth_watch() -> None:
        """Check the YouTube sign-in at start-up and every 6 h, so an expired sign-in is noticed (and
        reported) long before a scheduled upload needs it."""
        from .pipeline.youtube_api import check_credentials
        last = None
        while True:
            state = await asyncio.to_thread(check_credentials)
            if state == "expired" and last != "expired":
                runner.deps.notify("YouTube sign-in expired",
                                   "Open the Shorts dashboard and click Reconnect YouTube.")
            if state != last:
                manager.publish_status()
            last = state
            await asyncio.sleep(6 * 3600)

    def _retry_after_reconnect() -> None:
        """A live run that failed only because the sign-in expired is retried as soon as YouTube is reconnected."""
        last = next((r for r in db.list_runs(10) if r["status"] in ("succeeded", "failed")), None)
        if last and last["status"] == "failed" and not last["dry_run"] and \
                (last.get("error") or "").startswith("YouTubeAuthError") and loop_ref.get("loop"):
            log.info("YouTube reconnected — retrying run #%d", last["id"])
            asyncio.run_coroutine_threadsafe(manager.start_run("retry", retry_of=last["id"]), loop_ref["loop"])

    async def _tab_watchdog() -> None:
        while True:
            await asyncio.sleep(2)
            if settings.stop_on_tab_close and watch.should_stop():
                log.warning("Dashboard tab closed — stopping the app%s",
                            " and the run in progress" if manager.busy else "")
                os.kill(os.getpid(), signal.SIGINT)  # uvicorn shuts down gracefully; the run is cancelled
                return

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bus.bind_loop(asyncio.get_running_loop())
        loop_ref["loop"] = asyncio.get_running_loop()
        n = db.mark_interrupted_runs()
        if n:
            log.warning("Marked %d interrupted run(s) from a previous session as failed", n)
        try:  # new session: delete every stored video/Short and working file; the database (history) stays
            from .pipeline.runner import cleanup_storage
            cleanup_storage(None)
        except Exception as e:  # never block startup
            log.warning("Storage cleanup skipped: %s", e)
        if start_scheduler:
            manager.start()
        log.info("Dashboard ready at http://%s:%d (dry_run=%s, scheduler %s, secrets in %s)", settings.host,
                 settings.port, manager.dry_run, "paused" if manager.paused else "active", store.secrets.backend)
        if not settings.is_configured:
            log.warning("Setup required: open the dashboard → Setup to add your channel and Groq API key")
        watchdog_task = asyncio.create_task(_tab_watchdog()) if start_scheduler else None
        auth_task = asyncio.create_task(_auth_watch()) if start_scheduler else None
        yield
        for t in (watchdog_task, auth_task):
            if t:
                t.cancel()
        log.info("Shutting down gracefully…")
        await manager.shutdown()

    app = FastAPI(title="Music Shorts Automation", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
    app.state.db, app.state.manager, app.state.bus, app.state.store = db, manager, bus, store

    @app.middleware("http")
    async def localhost_only(request: Request, call_next):
        client = request.client.host if request.client else ""
        if client not in ("127.0.0.1", "::1", "localhost", "testclient"):
            return JSONResponse({"detail": "Dashboard is restricted to localhost"}, status_code=403)
        return await call_next(request)

    # ------------------------------------------------------------- status
    def app_status() -> str:
        if manager.busy or db.active_run():
            return "Running"
        if not settings.is_configured:
            return "Setup required"
        if manager.paused:
            return "Paused"
        last = next((r for r in db.list_runs(10) if r["status"] in ("succeeded", "failed")), None)
        if last and last["status"] == "failed":
            return "Error"
        return "Idle"

    @app.get("/api/status")
    def status():
        counts = db.counts(_today_start_utc())
        active = db.active_run()
        latest_track = next((r for r in db.list_runs(50) if r.get("track_title")), None)
        warnings = []
        if not settings.channel_url:
            warnings.append("Setup: add your YouTube channel URL (Setup → YouTube channel).")
        if not settings.groq_api_key:
            warnings.append("Setup: add your Groq API key — the model makes every decision (Setup → AI model).")
        yt_expired = (not settings.google_token_file.exists()
                      and settings.google_token_file.with_name("token.expired.json").exists())
        if yt_expired:
            pass  # shown as its own banner with a Reconnect button
        elif settings.is_configured and not settings.google_token_file.exists():
            warnings.append("YouTube not connected — analytics unavailable and uploads impossible "
                            "(Setup → YouTube API access → Connect YouTube).")
        tools = tool_status()
        for t, v in tools.items():
            if not v["available"]:
                warnings.append(f"{t} not found — install with: brew install ffmpeg")
        return {
            "status": app_status(),
            "scheduler_paused": manager.paused,
            "dry_run": manager.dry_run,
            "next_run": manager.next_run(),
            "now": datetime.now(ZoneInfo(settings.timezone)).isoformat(),
            "counts": counts,
            "latest_track": {"title": latest_track["track_title"], "video_id": latest_track["source_video_id"],
                             "thumbnail": latest_track["source_thumbnail"], "run_id": latest_track["id"]} if latest_track else None,
            "active_run": _public_run(active),
            "stages": [{"name": n, "label": l} for n, l in STAGES],
            "config": settings.public_summary(),
            "youtube_auth": dict(yt_auth, connected=settings.google_token_file.exists(), expired=yt_expired,
                                 needs_playlist_access=bool(settings.youtube_playlist) and settings.google_token_file.exists()
                                 and not _can_manage_playlists(),
                                 client_secret_present=settings.google_client_secrets.exists()),
            "secret_backend": store.secrets.backend,
            "tools": tools,
            "warnings": warnings,
        }

    # --------------------------------------------------------------- runs
    @app.get("/api/runs")
    def runs(limit: int = Query(50, le=500)):
        return [_public_run(r) for r in db.list_runs(limit)]

    @app.get("/api/history")
    def history():
        """Every source video that became Shorts, with each saved segment (kept across sessions)."""
        items = db.history()
        for g in items:
            g["thumbnail"] = f"https://i.ytimg.com/vi/{g['source_video_id']}/hqdefault.jpg"
            g["covered_seconds"] = round(sum(s["clip_end"] - s["clip_start"] for s in g["segments"]), 1)
        return items

    @app.get("/api/history/runs")
    def history_runs(limit: int = Query(30, le=200)):
        """Recent runs with their stage outcomes, so the UI can show what was published vs only processed."""
        runs = [r for r in db.list_runs(limit * 2) if r["status"] != "skipped" or r["trigger"] == "manual"][:limit]
        stages = db.stage_summary([r["id"] for r in runs])
        return [{"id": r["id"], "created_at": r["created_at"], "status": r["status"], "dry_run": bool(r["dry_run"]),
                 "track_title": r["track_title"], "clip_start": r["clip_start"], "clip_end": r["clip_end"],
                 "youtube_video_id": r["youtube_video_id"], "error": r["error"], "skip_reason": r["skip_reason"],
                 "privacy_status": (db.upload_for_run(r["id"]) or {}).get("privacy_status"),
                 "stages": stages.get(r["id"], [])} for r in runs]

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: int):
        run = db.get_run(run_id)
        if not run:
            raise HTTPException(404, "Run not found")
        return {"run": run, "stages": db.list_stages(run_id), "candidates": db.list_candidates(run_id),
                "decisions": db.list_decisions(run_id), "upload": db.upload_for_run(run_id)}

    @app.post("/api/runs")
    async def run_now():
        if not settings.is_configured:
            raise HTTPException(400, "Complete Setup first: add your YouTube channel URL and Groq API key")
        rid, msg = await manager.start_run("manual")
        if rid is None:
            raise HTTPException(409, msg)
        return {"run_id": rid, "message": msg}

    @app.post("/api/runs/{run_id}/retry")
    async def retry(run_id: int):
        rid, msg = await manager.retry(run_id)
        if rid is None:
            raise HTTPException(409, msg)
        return {"run_id": rid, "message": msg}

    # ---------------------------------------------------------- controls
    @app.post("/api/scheduler/pause")
    def pause():
        manager.set_paused(True)
        return {"paused": True}

    @app.post("/api/scheduler/resume")
    def resume():
        manager.set_paused(False)
        return {"paused": False}

    # ---------------------------------------------------------------- setup
    @app.get("/api/config")
    def get_config():
        return {**store.schema(), "values": store.values(),
                "resolved": {"channel_id": settings.channel_id, "channel_title": settings.channel_title,
                             "artist": settings.effective_artist, "handle": settings.effective_handle}}

    @app.put("/api/config")
    def put_config(body: ConfigUpdate):
        try:
            changed = store.update(body.values)
        except SettingsError as e:
            raise HTTPException(400, str(e))
        manager.publish_status()
        return {"changed": changed, "values": store.values()}

    @app.post("/api/config/test/{target}")
    async def test_connection(target: str):
        def run_test() -> dict:
            if target == "channel":
                from .pipeline.sources import list_channel_videos
                if not settings.channel_url:
                    raise ValueError("Enter a channel URL first")
                info = list_channel_videos(settings.channel_url, scan_limit=3)
                if not info.get("channel_id"):
                    raise ValueError("Could not resolve that channel")
                store.set_internal("channel_id", info["channel_id"])
                store.set_internal("channel_title", info.get("channel") or "")
                return {"message": f"Found “{info.get('channel')}” ({info['channel_id']})"}
            if target == "groq":
                if not settings.groq_api_key:
                    raise ValueError("Save a Groq API key first")
                import httpx
                r = httpx.get(settings.groq_base_url.rstrip("/") + "/models", timeout=30,
                              headers={"Authorization": f"Bearer {settings.groq_api_key}"})
                if r.status_code == 401:
                    raise ValueError("Groq rejected this key (401). Check it at console.groq.com")
                r.raise_for_status()
                ids = {m.get("id") for m in r.json().get("data", [])}
                if settings.groq_model not in ids:
                    raise ValueError(f"Key works, but model {settings.groq_model!r} is not available to it")
                return {"message": f"Key works · model {settings.groq_model}"}
            if target == "youtube":
                from .pipeline.youtube_api import YouTubeService
                ch = YouTubeService().my_channel()
                warn = ""
                if settings.channel_id and ch["id"] != settings.channel_id:
                    warn = f" — WARNING: this is not your configured channel ({settings.channel_title}); uploads will be refused"
                return {"message": f"Connected as “{ch['title']}” ({ch.get('custom_url') or ch['id']}){warn}"}
            raise ValueError("Unknown test")

        try:
            res = await asyncio.to_thread(run_test)
        except Exception as e:
            raise HTTPException(400, f"{type(e).__name__}: {str(e)[:300]}")
        manager.publish_status()
        return res

    @app.post("/api/youtube/client-secret")
    def upload_client_secret(body: ClientSecret):
        from .pipeline.youtube_api import save_client_secrets
        try:
            info = save_client_secrets(body.content)
        except ValueError as e:
            raise HTTPException(400, str(e))
        log.info("Google OAuth client saved (project %s)", info.get("project_id"))
        manager.publish_status()
        return info

    @app.post("/api/youtube/connect")
    def youtube_connect():
        if not settings.google_client_secrets.exists():
            raise HTTPException(400, "Upload your Google OAuth client JSON first")
        if yt_auth["state"] == "waiting":
            return {"message": "Already waiting for Google authorization in your browser"}

        def worker():
            from .pipeline.youtube_api import YouTubeService, load_credentials
            try:
                creds = load_credentials(interactive=True, timeout_seconds=600,
                                         on_url=lambda u: (yt_auth.update(url=u), manager.publish_status()))
                ch = YouTubeService(creds=creds).my_channel()
                yt_auth.update(state="connected", message=f"Connected as “{ch['title']}”", url=None)
                log.info("YouTube connected: %s (%s)", ch["title"], ch["id"])
                settings.google_token_file.with_name("token.expired.json").unlink(missing_ok=True)
                _retry_after_reconnect()
            except Exception as e:
                yt_auth.update(state="error", message=str(e)[:300], url=None)
                log.error("YouTube connection failed: %s", e)
            finally:
                manager.publish_status()

        yt_auth.update(state="waiting", message="Complete the Google sign-in in the browser window that just opened")
        threading.Thread(target=worker, daemon=True, name="youtube-oauth").start()
        manager.publish_status()
        return {"message": yt_auth["message"]}

    @app.get("/api/youtube/playlists")
    def youtube_playlists():
        """Live list of the channel's playlists for the Settings dropdown."""
        from .pipeline.youtube_api import YouTubeService, can_manage_playlists
        if not settings.google_token_file.exists():
            return {"playlists": [], "connected": False, "can_manage": False}
        try:
            lists = YouTubeService().my_playlists()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"Could not read playlists from YouTube: {str(e)[:200]}")
        return {"playlists": sorted(lists, key=lambda p: p["title"].lower()), "connected": True,
                "can_manage": can_manage_playlists()}

    @app.post("/api/youtube/disconnect")
    def youtube_disconnect():
        from .pipeline.youtube_api import disconnect
        disconnect()
        yt_auth.update(state="idle", message="")
        if not manager.dry_run:
            manager.set_dry_run(True)
        log.info("YouTube disconnected (token removed)")
        manager.publish_status()
        return {"ok": True}

    @app.post("/api/settings/dry-run")
    def dry_run(t: Toggle):
        if not t.enabled and not settings.google_token_file.exists():
            raise HTTPException(400, "Cannot disable dry-run: connect YouTube first (Setup → YouTube API access)")
        manager.set_dry_run(t.enabled)
        return {"dry_run": manager.dry_run}

    # ----------------------------------------------------------- history
    @app.get("/api/uploads")
    def uploads(q: str = "", include_dry_runs: bool = True):
        rows = db.search_uploads(q)
        out = [dict(r, kind="upload") for r in rows]
        if include_dry_runs:
            for r in db.list_runs(200):
                if r["dry_run"] and r["status"] == "succeeded" and r.get("track_title"):
                    blob = " ".join(str(x) for x in (r["track_title"], r["source_video_id"],
                                                    (r.get("metadata") or {}).get("recommended_title")))
                    if q.lower() in blob.lower():
                        out.append({"kind": "dry_run", "run_id": r["id"], "track_title": r["track_title"],
                                    "source_video_id": r["source_video_id"], "youtube_video_id": None,
                                    "title": (r.get("metadata") or {}).get("recommended_title"),
                                    "uploaded_at": r["finished_at"], "created_at": r["created_at"],
                                    "privacy_status": "— (dry-run)", "status": "dry-run"})
        out.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        return out

    @app.get("/api/logs")
    def logs(date: str | None = None, run_id: int | None = None, level: str | None = None, q: str | None = None,
             limit: int = Query(500, le=5000)):
        return db.query_logs(date=date, run_id=run_id, level=level, q=q, limit=limit)

    @app.get("/api/files")
    def files():
        out = []
        for p in sorted(settings.output_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True):
            out.append({"name": p.name, "url": f"/media/output/{p.name}", "size_mb": round(p.stat().st_size / 1e6, 2),
                        "modified": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")})
        return {"directory": str(settings.output_dir), "files": out}

    @app.post("/api/files/reveal")
    def reveal(name: str | None = None):
        target = settings.output_dir / name if name else settings.output_dir
        if name and (Path(name).name != name or not target.exists()):
            raise HTTPException(404, "File not found")
        reveal_in_finder(target)
        return {"ok": True}

    # ------------------------------------------------ dashboard open/closed
    @app.post("/api/ping")
    async def ping(request: Request):
        d = await _json_body(request)
        watch.beat(str(d.get("id", ""))[:64], bool(d.get("hidden")))
        return {"ok": True}

    @app.post("/api/bye")
    async def bye(request: Request):
        d = await _json_body(request)
        watch.bye(str(d.get("id", ""))[:64])
        return {"ok": True}

    # ---------------------------------------------------------------- SSE
    @app.get("/api/events")
    async def events(request: Request):
        q = bus.subscribe()

        async def gen():
            try:
                yield "retry: 3000\n\n"
                yield f"data: {json.dumps({'type': 'hello'})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        payload = await asyncio.wait_for(q.get(), timeout=3)
                        yield f"data: {payload}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                bus.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # -------------------------------------------------------------- static
    app.mount("/media/output", StaticFiles(directory=settings.output_dir), name="output")
    app.mount("/media/work", StaticFiles(directory=settings.work_dir), name="work")
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    @app.get("/history")
    @app.get("/settings")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    return app
