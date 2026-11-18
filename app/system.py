"""macOS integration helpers: process lock, failure notifications, tool checks."""
from __future__ import annotations

import fcntl
import logging
import os
import shutil
import subprocess
from pathlib import Path

from .config import settings

log = logging.getLogger("system")


class ProcessLock:
    """Exclusive advisory lock so only one scheduler/backend instance runs."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._fh.close()
            self._fh = None
            return False
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(str(os.getpid()))
        self._fh.flush()
        return True

    def release(self) -> None:
        if self._fh:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


def _osa_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def notify(title: str, message: str) -> None:
    """Show a macOS notification. Used only for failures / needed intervention."""
    if not settings.notifications_enabled or shutil.which("osascript") is None:
        return
    script = f'display notification "{_osa_escape(message[:240])}" with title "{_osa_escape(title[:80])}" sound name "Basso"'
    try:
        subprocess.run(["osascript", "-e", script], timeout=10, check=False, capture_output=True)
    except Exception as e:  # pragma: no cover - best effort
        log.warning("macOS notification failed: %s", e)


def tool_status() -> dict:
    out = {}
    for tool in ("ffmpeg", "ffprobe"):
        path = shutil.which(tool)
        version = None
        if path:
            try:
                version = subprocess.run([tool, "-version"], capture_output=True, text=True, timeout=10).stdout.split("\n")[0]
            except Exception:
                pass
        out[tool] = {"available": bool(path), "version": version}
    return out


def reveal_in_finder(path: Path) -> None:
    subprocess.run(["open", "-R", str(path)], check=False, timeout=10)
