"""Entry point: one process running the FastAPI dashboard and the scheduler."""
from __future__ import annotations

import sys

import uvicorn

from app.config import settings
from app.system import ProcessLock, tool_status


def main() -> int:
    settings.ensure_dirs()
    missing = [t for t, v in tool_status().items() if not v["available"]]
    if missing:
        print(f"ERROR: {', '.join(missing)} not found. Install with:  brew install ffmpeg", file=sys.stderr)
        return 1
    lock = ProcessLock(settings.lock_file)
    if not lock.acquire():
        print("ERROR: another instance is already running (lock held on "
              f"{settings.lock_file}). Open http://{settings.host}:{settings.port}", file=sys.stderr)
        return 1
    try:
        from app.server import create_app

        app = create_app()
        print(f"\n  Dashboard:  http://{settings.host}:{settings.port}\n  Press Ctrl+C to stop.\n", flush=True)
        uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning",
                    timeout_graceful_shutdown=30, access_log=False)
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
