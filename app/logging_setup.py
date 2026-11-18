"""Logging: rotating file log + SQLite log table + live dashboard stream.

A redaction filter scrubs secrets (configured keys, OAuth tokens, Anthropic
keys, client secrets) from every record before it reaches any handler.
The current run id and pipeline stage are carried in context variables, which
`asyncio.to_thread` propagates into worker threads.
"""
from __future__ import annotations

import contextvars
import logging
import re
from logging.handlers import RotatingFileHandler

from .config import settings

current_run: contextvars.ContextVar[int | None] = contextvars.ContextVar("current_run", default=None)
current_stage: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_stage", default=None)

_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"ya29\.[A-Za-z0-9_\-\.]{10,}"),
    re.compile(r"1//[A-Za-z0-9_\-]{20,}"),  # Google refresh tokens
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),  # Google API keys
    re.compile(r"GOCSPX-[A-Za-z0-9_\-]{10,}"),  # Google client secrets
    re.compile(r"(?i)(\"?(?:access_token|refresh_token|client_secret|api_key|authorization)\"?\s*[:=]\s*\"?)[^\s\",}]+"),
]


def redact(text: str) -> str:
    if not text:
        return text
    for secret in settings.secret_values():
        text = text.replace(secret, "***")
    for p in _PATTERNS:
        if p.groups:
            text = p.sub(lambda m: m.group(1) + "***", text)
        else:
            text = p.sub("***", text)
    return text


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        if record.exc_info:
            msg += "\n" + logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
            record.exc_text = None
        record.msg = redact(msg)
        record.args = ()
        record.run_id = current_run.get()
        record.stage = current_stage.get()
        return True


class DatabaseHandler(logging.Handler):
    """Persists INFO+ records to SQLite and pushes them to the dashboard."""

    def __init__(self, db, bus):
        super().__init__(level=logging.INFO)
        self.db = db
        self.bus = bus

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(("uvicorn.access", "httpx", "httpcore", "googleapiclient.discovery_cache")):
            return
        try:
            msg = record.getMessage()
            run_id = getattr(record, "run_id", None)
            stage = getattr(record, "stage", None)
            log_id = self.db.insert_log(record.levelname, record.name, msg, run_id, stage)
            self.bus.publish("log", id=log_id, level=record.levelname, logger=record.name,
                             run_id=run_id, stage=stage, message=msg)
        except Exception:  # never let logging break the app
            pass


def setup_logging(db, bus) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s [run=%(run_id)s stage=%(stage)s] %(name)s: %(message)s")
    redactor = RedactionFilter()

    file_h = RotatingFileHandler(settings.log_dir / "app.log", maxBytes=5 * 1024 * 1024, backupCount=7, encoding="utf-8")
    file_h.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    console.setLevel(logging.INFO)
    db_h = DatabaseHandler(db, bus)
    for h in (file_h, console, db_h):
        h.addFilter(redactor)
        root.addHandler(h)
    for noisy in ("httpx", "httpcore", "googleapiclient.discovery_cache", "urllib3", "numba", "matplotlib"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
