"""SQLite persistence: schema migrations and small typed helpers.

Each operation opens its own short-lived connection (WAL mode) so the database
is safe to use from the asyncio loop and from pipeline worker threads at once.
Writes run inside explicit transactions (`with conn:`), which commit on success
and roll back on any exception.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

MIGRATIONS: list[str] = [
    # v1 — initial schema
    """
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        slot_key TEXT UNIQUE,
        trigger TEXT NOT NULL,
        retry_of INTEGER REFERENCES runs(id),
        status TEXT NOT NULL DEFAULT 'queued',
        dry_run INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        current_stage TEXT,
        progress REAL NOT NULL DEFAULT 0,
        error TEXT,
        skip_reason TEXT,
        source_video_id TEXT,
        track_title TEXT,
        source_thumbnail TEXT,
        clip_start REAL,
        clip_end REAL,
        output_path TEXT,
        video_info TEXT,
        metadata TEXT,
        youtube_video_id TEXT,
        evidence_limitations TEXT
    );
    CREATE INDEX idx_runs_created ON runs(created_at);
    CREATE TABLE stages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        name TEXT NOT NULL,
        label TEXT NOT NULL,
        status TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        duration_ms INTEGER,
        details TEXT,
        error TEXT
    );
    CREATE INDEX idx_stages_run ON stages(run_id);
    CREATE TABLE candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        video_id TEXT NOT NULL,
        title TEXT,
        duration REAL,
        upload_date TEXT,
        thumbnail TEXT,
        view_count INTEGER,
        metadata TEXT,
        rank INTEGER,
        score REAL,
        reasoning TEXT,
        selected INTEGER NOT NULL DEFAULT 0,
        download_status TEXT,
        UNIQUE(run_id, video_id)
    );
    CREATE TABLE decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        kind TEXT NOT NULL,
        model TEXT,
        created_at TEXT NOT NULL,
        evidence TEXT,
        response TEXT,
        usage TEXT
    );
    CREATE INDEX idx_decisions_run ON decisions(run_id);
    CREATE TABLE uploads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        source_video_id TEXT NOT NULL,
        track_title TEXT,
        youtube_video_id TEXT,
        title TEXT,
        privacy_status TEXT,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        uploaded_at TEXT,
        error TEXT
    );
    CREATE INDEX idx_uploads_source ON uploads(source_video_id);
    CREATE TABLE logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        level TEXT NOT NULL,
        logger TEXT,
        run_id INTEGER,
        stage TEXT,
        message TEXT NOT NULL
    );
    CREATE INDEX idx_logs_ts ON logs(ts);
    CREATE INDEX idx_logs_run ON logs(run_id);
    CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # v2 — upload platform column (kept for existing databases)
    """
    ALTER TABLE uploads ADD COLUMN platform TEXT NOT NULL DEFAULT 'youtube';
    ALTER TABLE uploads ADD COLUMN container_id TEXT;
    ALTER TABLE uploads ADD COLUMN permalink TEXT;
    ALTER TABLE uploads ADD COLUMN media_id TEXT;
    CREATE INDEX idx_uploads_platform ON uploads(platform, source_video_id);
    """,
    # v3 — permanent record of every source segment that became a Short (the History tab + overlap guard)
    """
    CREATE TABLE segments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_video_id TEXT NOT NULL,
        source_title TEXT,
        source_duration REAL,
        clip_start REAL NOT NULL,
        clip_end REAL NOT NULL,
        run_id INTEGER,
        youtube_video_id TEXT,
        title TEXT,
        privacy_status TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_segments_source ON segments(source_video_id);
    INSERT INTO segments(source_video_id, source_title, clip_start, clip_end, run_id, youtube_video_id, title,
                         privacy_status, created_at)
        SELECT u.source_video_id, u.track_title, r.clip_start, r.clip_end, u.run_id, u.youtube_video_id, u.title,
               u.privacy_status, COALESCE(u.uploaded_at, u.created_at)
        FROM uploads u JOIN runs r ON r.id = u.run_id
        WHERE u.platform = 'youtube' AND u.status = 'success' AND r.clip_start IS NOT NULL;
    """,
]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _dumps(v: Any) -> str | None:
    return None if v is None else json.dumps(v, default=str, ensure_ascii=False)


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in ("details", "metadata", "evidence", "response", "usage", "video_info", "evidence_limitations"):
        if k in d and isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except (ValueError, TypeError):
                pass
    return d


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Serialized write transaction; commits on success, rolls back on error."""
        with self._write_lock, self.connect() as conn:
            with conn:
                yield conn

    # ------------------------------------------------------------------ schema
    def init(self) -> int:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        for idx, script in enumerate(MIGRATIONS[version:], start=version + 1):
            with self._write_lock, self.connect() as conn:
                conn.executescript("BEGIN;" + script + f"PRAGMA user_version={idx};COMMIT;")
        return len(MIGRATIONS)

    # ---------------------------------------------------------------- settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self.connect() as conn:
            r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_setting(self, key: str, value: Any) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )

    # -------------------------------------------------------------------- runs
    def create_run(self, trigger: str, dry_run: bool, slot_key: str | None = None,
                   retry_of: int | None = None, status: str = "queued",
                   skip_reason: str | None = None) -> int | None:
        """Insert a run. Returns None when the slot already has a run (duplicate)."""
        now = utcnow()
        try:
            with self.tx() as conn:
                cur = conn.execute(
                    "INSERT INTO runs(slot_key,trigger,retry_of,status,dry_run,created_at,skip_reason,finished_at)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (slot_key, trigger, retry_of, status, int(dry_run), now, skip_reason,
                     now if status in ("skipped",) else None),
                )
                return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def update_run(self, run_id: int, **fields: Any) -> None:
        if not fields:
            return
        json_cols = {"video_info", "metadata", "evidence_limitations"}
        cols, vals = [], []
        for k, v in fields.items():
            cols.append(f"{k}=?")
            vals.append(_dumps(v) if k in json_cols else v)
        with self.tx() as conn:
            conn.execute(f"UPDATE runs SET {', '.join(cols)} WHERE id=?", (*vals, run_id))

    def get_run(self, run_id: int) -> dict | None:
        with self.connect() as conn:
            return _row(conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())

    def list_runs(self, limit: int = 50) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_row(r) for r in rows]

    def stage_summary(self, run_ids: list[int]) -> dict[int, list[dict]]:
        """Compact per-run stage list (name, status, error) for the stage viewer."""
        out: dict[int, list[dict]] = {i: [] for i in run_ids}
        if not run_ids:
            return out
        with self.connect() as conn:
            q = ",".join("?" * len(run_ids))
            for r in conn.execute(f"SELECT run_id,name,status,error FROM stages WHERE run_id IN ({q}) ORDER BY id", run_ids):
                out[r["run_id"]].append({"name": r["name"], "status": r["status"], "error": r["error"]})
        return out

    def run_exists_for_slot(self, slot_key: str) -> bool:
        with self.connect() as conn:
            return conn.execute("SELECT 1 FROM runs WHERE slot_key=?", (slot_key,)).fetchone() is not None

    def active_run(self) -> dict | None:
        with self.connect() as conn:
            return _row(conn.execute(
                "SELECT * FROM runs WHERE status IN ('queued','running') ORDER BY id DESC LIMIT 1").fetchone())

    def mark_interrupted_runs(self) -> int:
        """Called at startup: runs left 'running' by a crash/shutdown become failed."""
        now = utcnow()
        with self.tx() as conn:
            conn.execute("UPDATE stages SET status='failed', finished_at=?, error='Interrupted (application stopped)'"
                         " WHERE status='running'", (now,))
            cur = conn.execute(
                "UPDATE runs SET status='failed', finished_at=?, error='Interrupted: application stopped during execution'"
                " WHERE status IN ('queued','running')", (now,))
            return cur.rowcount

    def counts(self, day_start_utc: str) -> dict:
        with self.connect() as conn:
            q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
            return {
                "total_uploads": q("SELECT COUNT(*) FROM uploads WHERE platform='youtube' AND status='success'"),
                "uploads_today": q("SELECT COUNT(*) FROM uploads WHERE platform='youtube' AND status='success'"
                                   " AND uploaded_at>=?", day_start_utc),
                "failed_runs": q("SELECT COUNT(*) FROM runs WHERE status='failed'"),
                "dry_runs_completed": q("SELECT COUNT(*) FROM runs WHERE status='succeeded' AND dry_run=1"),
                "runs_today": q("SELECT COUNT(*) FROM runs WHERE created_at>=? AND status!='skipped'", day_start_utc),
                "skipped_runs": q("SELECT COUNT(*) FROM runs WHERE status='skipped'"),
            }

    # ------------------------------------------------------------------ stages
    def start_stage(self, run_id: int, name: str, label: str, details: dict | None = None) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO stages(run_id,name,label,status,started_at,details) VALUES(?,?,?,?,?,?)",
                (run_id, name, label, "running", utcnow(), _dumps(details or {})),
            )
            return cur.lastrowid

    def finish_stage(self, stage_id: int, status: str, details: dict | None = None, error: str | None = None) -> dict:
        now = utcnow()
        with self.tx() as conn:
            r = conn.execute("SELECT started_at, details FROM stages WHERE id=?", (stage_id,)).fetchone()
            started = datetime.fromisoformat(r["started_at"])
            dur = int((datetime.fromisoformat(now) - started).total_seconds() * 1000)
            merged = json.loads(r["details"] or "{}")
            merged.update(details or {})
            conn.execute(
                "UPDATE stages SET status=?, finished_at=?, duration_ms=?, details=?, error=? WHERE id=?",
                (status, now, dur, _dumps(merged), error, stage_id),
            )
        return self.get_stage(stage_id)

    def get_stage(self, stage_id: int) -> dict | None:
        with self.connect() as conn:
            return _row(conn.execute("SELECT * FROM stages WHERE id=?", (stage_id,)).fetchone())

    def list_stages(self, run_id: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM stages WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        return [_row(r) for r in rows]

    # -------------------------------------------------------------- candidates
    def save_candidates(self, run_id: int, cands: list[dict]) -> None:
        with self.tx() as conn:
            for c in cands:
                conn.execute(
                    "INSERT OR REPLACE INTO candidates(run_id,video_id,title,duration,upload_date,thumbnail,view_count,metadata)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (run_id, c["video_id"], c.get("title"), c.get("duration"), c.get("upload_date"),
                     c.get("thumbnail"), c.get("view_count"), _dumps(c)),
                )

    def rank_candidates(self, run_id: int, ranking: list[dict]) -> None:
        with self.tx() as conn:
            for r in ranking:
                conn.execute("UPDATE candidates SET rank=?, score=?, reasoning=? WHERE run_id=? AND video_id=?",
                             (r["rank"], r["score"], r["reasoning"], run_id, r["video_id"]))

    def set_candidate(self, run_id: int, video_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as conn:
            conn.execute(f"UPDATE candidates SET {cols} WHERE run_id=? AND video_id=?", (*fields.values(), run_id, video_id))

    def list_candidates(self, run_id: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM candidates WHERE run_id=? ORDER BY CASE WHEN rank IS NULL THEN 1 ELSE 0 END, rank, id",
                (run_id,)).fetchall()
        return [_row(r) for r in rows]

    # --------------------------------------------------------------- decisions
    def save_decision(self, run_id: int, kind: str, model: str, evidence: Any, response: Any, usage: Any = None) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO decisions(run_id,kind,model,created_at,evidence,response,usage) VALUES(?,?,?,?,?,?,?)",
                (run_id, kind, model, utcnow(), _dumps(evidence), _dumps(response), _dumps(usage)),
            )
            return cur.lastrowid

    def list_decisions(self, run_id: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM decisions WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        return [_row(r) for r in rows]

    # ----------------------------------------------------------------- uploads
    def used_source_ids(self) -> set[str]:
        """Sources that were uploaded (or may have been: an upload in progress/unknown)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT source_video_id FROM uploads WHERE platform='youtube'"
                " AND status IN ('success','uploading','unknown')").fetchall()
        return {r[0] for r in rows}

    def create_upload(self, run_id: int, source_video_id: str, track_title: str, title: str,
                      platform: str = "youtube", status: str = "uploading") -> int:
        privacy = "private"
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO uploads(run_id,source_video_id,track_title,title,status,created_at,privacy_status,platform)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (run_id, source_video_id, track_title, title, status, utcnow(), privacy, platform),
            )
            return cur.lastrowid

    # ---------------------------------------------------------------- segments
    def add_segment(self, source_video_id: str, source_title: str | None, source_duration: float | None,
                    clip_start: float, clip_end: float, run_id: int, youtube_video_id: str | None,
                    title: str | None, privacy_status: str | None) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO segments(source_video_id,source_title,source_duration,clip_start,clip_end,run_id,"
                "youtube_video_id,title,privacy_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (source_video_id, source_title, source_duration, clip_start, clip_end, run_id, youtube_video_id,
                 title, privacy_status, utcnow()))
            return cur.lastrowid

    def segments_for_source(self, source_video_id: str) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM segments WHERE source_video_id=? ORDER BY clip_start",
                                (source_video_id,)).fetchall()
        return [_row(r) for r in rows]

    def all_segment_ranges(self) -> dict[str, list[tuple[float, float]]]:
        out: dict[str, list[tuple[float, float]]] = {}
        with self.connect() as conn:
            for sid, s, e in conn.execute("SELECT source_video_id, clip_start, clip_end FROM segments"):
                out.setdefault(sid, []).append((s, e))
        return out

    def history(self) -> list[dict]:
        """Every processed source video with its uploaded segments, most recently used first."""
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM segments ORDER BY created_at DESC, id DESC").fetchall()
        grouped: dict[str, dict] = {}
        for r in map(_row, rows):
            g = grouped.setdefault(r["source_video_id"], {
                "source_video_id": r["source_video_id"], "source_title": r["source_title"],
                "source_duration": r["source_duration"], "last_used": r["created_at"], "segments": []})
            if not g["source_duration"] and r["source_duration"]:
                g["source_duration"] = r["source_duration"]
            g["segments"].append(r)
        for g in grouped.values():
            g["segments"].sort(key=lambda x: x["clip_start"])
        return list(grouped.values())

    def update_upload(self, upload_id: int, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as conn:
            conn.execute(f"UPDATE uploads SET {cols} WHERE id=?", (*fields.values(), upload_id))

    def upload_for_run(self, run_id: int, platform: str = "youtube") -> dict | None:
        with self.connect() as conn:
            return _row(conn.execute("SELECT * FROM uploads WHERE run_id=? AND platform=? ORDER BY id DESC LIMIT 1",
                                     (run_id, platform)).fetchone())

    def search_uploads(self, q: str = "", limit: int = 200) -> list[dict]:
        like = f"%{q}%"
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT u.*, r.dry_run, r.trigger FROM uploads u JOIN runs r ON r.id=u.run_id"
                " WHERE u.track_title LIKE ? OR u.title LIKE ? OR u.source_video_id LIKE ? OR IFNULL(u.youtube_video_id,'') LIKE ?"
                " OR u.platform LIKE ? ORDER BY u.id DESC LIMIT ?", (like, like, like, like, like, limit)).fetchall()
        return [_row(r) for r in rows]

    # -------------------------------------------------------------------- logs
    def insert_log(self, level: str, logger: str, message: str, run_id: int | None, stage: str | None) -> int:
        with self.tx() as conn:
            cur = conn.execute("INSERT INTO logs(ts,level,logger,run_id,stage,message) VALUES(?,?,?,?,?,?)",
                               (utcnow(), level, logger, run_id, stage, message))
            return cur.lastrowid

    def query_logs(self, date: str | None = None, run_id: int | None = None, level: str | None = None,
                   q: str | None = None, limit: int = 500) -> list[dict]:
        sql, args = "SELECT * FROM logs WHERE 1=1", []
        if date:
            sql += " AND substr(ts,1,10)=?"
            args.append(date)
        if run_id:
            sql += " AND run_id=?"
            args.append(run_id)
        if level:
            order = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
            allowed = order[order.index(level.upper()):] if level.upper() in order else [level.upper()]
            sql += f" AND level IN ({','.join('?' * len(allowed))})"
            args.extend(allowed)
        if q:
            sql += " AND message LIKE ?"
            args.append(f"%{q}%")
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
