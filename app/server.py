"""FastAPI backend: REST API, SSE live stream, static dashboard, media files."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import BASE_DIR, settings
from .db import Database
from .events import EventBus, bus as default_bus
from .logging_setup import setup_logging
from .pipeline.runner import STAGES, Deps, PipelineRunner, _public_run, _today_start_utc
from .scheduler import Manager
from .system import reveal_in_finder, tool_status

log = logging.getLogger("server")
STATIC = BASE_DIR / "app" / "static"


class Toggle(BaseModel):
    enabled: bool


def create_app(db: Database | None = None, bus: EventBus | None = None, deps: Deps | None = None,
               start_scheduler: bool = True, configure_logging: bool = True) -> FastAPI:
    settings.ensure_dirs()
    db = db or Database(settings.db_path)
    bus = bus or default_bus
    db.init()
    if configure_logging:
        setup_logging(db, bus)
    runner = PipelineRunner(db, bus, deps)
    manager = Manager(db, bus, runner)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bus.bind_loop(asyncio.get_running_loop())
        n = db.mark_interrupted_runs()
        if n:
            log.warning("Marked %d interrupted run(s) from a previous session as failed", n)
        if start_scheduler:
            manager.start()
        log.info("Dashboard ready at http://%s:%d (dry_run=%s, scheduler %s)", settings.host, settings.port,
                 manager.dry_run, "paused" if manager.paused else "active")
        yield
        log.info("Shutting down gracefully…")
        await manager.shutdown()

    app = FastAPI(title="IamKrish Shorts Automation", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
    app.state.db, app.state.manager, app.state.bus = db, manager, bus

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
        if manager.paused:
            return "Paused"
        last = next((r for r in db.list_runs(10) if r["status"] in ("succeeded", "failed")), None)
        if last and last["status"] == "failed":
            return "Error"
        if not settings.anthropic_api_key:
            return "Error"
        return "Idle"

    @app.get("/api/status")
    def status():
        counts = db.counts(_today_start_utc())
        active = db.active_run()
        latest_track = next((r for r in db.list_runs(50) if r.get("track_title")), None)
        warnings = []
        if not settings.anthropic_api_key:
            warnings.append("ANTHROPIC_API_KEY missing — Claude decisions cannot run.")
        if not settings.google_token_file.exists():
            warnings.append("YouTube OAuth not authorized — analytics unavailable and real uploads impossible "
                            "(run scripts/authorize_youtube.py).")
        if not settings.youtube_api_key and not settings.google_token_file.exists():
            warnings.append("No YouTube API key/OAuth — trend data unavailable.")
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
            "tools": tools,
            "warnings": warnings,
        }

    # --------------------------------------------------------------- runs
    @app.get("/api/runs")
    def runs(limit: int = Query(50, le=500)):
        return [_public_run(r) for r in db.list_runs(limit)]

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: int):
        run = db.get_run(run_id)
        if not run:
            raise HTTPException(404, "Run not found")
        return {"run": run, "stages": db.list_stages(run_id), "candidates": db.list_candidates(run_id),
                "decisions": db.list_decisions(run_id), "upload": db.upload_for_run(run_id)}

    @app.post("/api/runs")
    async def run_now():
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

    @app.post("/api/settings/dry-run")
    def dry_run(t: Toggle):
        if not t.enabled and not settings.google_token_file.exists():
            raise HTTPException(400, "Cannot disable dry-run: YouTube OAuth is not authorized yet "
                                     "(run .venv/bin/python scripts/authorize_youtube.py)")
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
                        payload = await asyncio.wait_for(q.get(), timeout=15)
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
    def index():
        return FileResponse(STATIC / "index.html")

    return app
