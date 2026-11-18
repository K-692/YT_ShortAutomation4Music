"""Scheduler + run manager.

* Two daily slots (default 11:00 and 19:00 Asia/Kolkata).
* A slot fires only within SLOT_GRACE_MINUTES after its time; slots missed
  because the Mac was asleep/off are recorded as `skipped` (no catch-up burst).
* Each slot has a UNIQUE `slot_key` row in SQLite → no duplicate executions,
  even across restarts. Only one pipeline runs at a time (no overlap).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from .config import settings
from .db import Database
from .events import EventBus
from .pipeline.runner import PipelineRunner

log = logging.getLogger("scheduler")


def slot_times(day: date, tz: ZoneInfo) -> list[tuple[str, datetime]]:
    out = []
    for s in settings.slots:
        hh, mm = (int(x) for x in s.split(":"))
        dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
        out.append((f"{day.isoformat()}@{hh:02d}:{mm:02d}", dt))
    return sorted(out, key=lambda x: x[1])


def evaluate_slots(now: datetime, tz: ZoneInfo, grace: timedelta, exists: Callable[[str], bool],
                   since: datetime | None = None) -> tuple[list[str], list[str]]:
    """Return (due_slot_keys, missed_slot_keys) for today (in `tz`).

    `since` (scheduler start) prevents marking slots before the app ever ran
    today as missed more than once — they're still recorded once as missed.
    """
    due, missed = [], []
    local_now = now.astimezone(tz)
    for key, t in slot_times(local_now.date(), tz):
        if exists(key) or local_now < t:
            continue
        if local_now <= t + grace:
            due.append(key)
        else:
            missed.append(key)
    return due, missed


def next_slot(now: datetime, tz: ZoneInfo) -> datetime:
    local_now = now.astimezone(tz)
    for d in (local_now.date(), local_now.date() + timedelta(days=1)):
        for _, t in slot_times(d, tz):
            if t > local_now:
                return t
    raise RuntimeError("no slots configured")


class Manager:
    def __init__(self, db: Database, bus: EventBus, runner: PipelineRunner):
        self.db = db
        self.bus = bus
        self.runner = runner
        self._run_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._loop_task: asyncio.Task | None = None
        self._stopping = False
        self.started_at = datetime.now(self.tz)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(settings.timezone)  # read live so Setup changes apply without restart

    # ---------------------------------------------------------------- state
    @property
    def paused(self) -> bool:
        return bool(self.db.get_setting("scheduler_paused", not settings.scheduler_autostart))

    def set_paused(self, paused: bool) -> None:
        self.db.set_setting("scheduler_paused", paused)
        log.info("Scheduler %s", "paused" if paused else "resumed")
        self.publish_status()

    @property
    def dry_run(self) -> bool:
        return bool(self.db.get_setting("dry_run", settings.dry_run_default))

    def set_dry_run(self, enabled: bool) -> None:
        self.db.set_setting("dry_run", enabled)
        log.warning("Dry-run mode %s", "ENABLED (no uploads)" if enabled else "DISABLED — runs will upload PRIVATE videos")
        self.publish_status()

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def publish_status(self) -> None:
        self.bus.publish("status")

    # ----------------------------------------------------------------- runs
    async def start_run(self, trigger: str, slot_key: str | None = None, retry_of: int | None = None) -> tuple[int | None, str]:
        async with self._run_lock:
            if self._stopping:
                return None, "Application is shutting down"
            if self.busy or self.db.active_run():
                if slot_key:
                    rid = self.db.create_run(trigger, self.dry_run, slot_key=slot_key, status="skipped",
                                             skip_reason="Another run was still in progress (overlap prevented)")
                    self.bus.publish("run", run=self.db.get_run(rid) if rid else None)
                return None, "A pipeline run is already in progress"
            run_id = self.db.create_run(trigger, self.dry_run, slot_key=slot_key, retry_of=retry_of)
            if run_id is None:
                return None, f"Slot {slot_key} already has a run (duplicate prevented)"
            self.bus.publish("run", run=self.db.get_run(run_id))
            self._task = asyncio.create_task(self._execute(run_id), name=f"run-{run_id}")
            return run_id, "started"

    async def _execute(self, run_id: int) -> None:
        try:
            await asyncio.to_thread(self.runner.execute, run_id)
        finally:
            self.publish_status()

    async def retry(self, run_id: int) -> tuple[int | None, str]:
        run = self.db.get_run(run_id)
        if not run:
            return None, "Run not found"
        if run["status"] != "failed":
            return None, "Only failed runs can be retried"
        return await self.start_run("retry", retry_of=run_id)

    # ------------------------------------------------------------- scheduler
    async def tick(self, now: datetime | None = None) -> None:
        if not settings.is_configured:
            return  # nothing to schedule until Setup has a channel and a Claude key
        now = now or datetime.now(self.tz)
        grace = timedelta(minutes=settings.slot_grace_minutes)
        due, missed = evaluate_slots(now, self.tz, grace, self.db.run_exists_for_slot)
        for key in missed:
            rid = self.db.create_run("scheduled", self.dry_run, slot_key=key, status="skipped",
                                     skip_reason="Slot missed (application not running or Mac asleep); no catch-up")
            if rid:
                log.warning("Slot %s missed — skipped without catch-up", key)
                self.bus.publish("run", run=self.db.get_run(rid))
        for key in due:
            if self.paused:
                rid = self.db.create_run("scheduled", self.dry_run, slot_key=key, status="skipped",
                                         skip_reason="Scheduler paused at slot time")
                if rid:
                    log.info("Slot %s skipped: scheduler paused", key)
                    self.bus.publish("run", run=self.db.get_run(rid))
                continue
            log.info("Slot %s due — starting scheduled run", key)
            await self.start_run("scheduled", slot_key=key)

    async def loop(self) -> None:
        log.info("Scheduler loop started (%s, slots %s, grace %d min)", settings.timezone,
                 ", ".join(settings.slots), settings.slot_grace_minutes)
        while not self._stopping:
            try:
                await self.tick()
            except Exception:
                log.exception("Scheduler tick failed")
            await asyncio.sleep(20)

    def start(self) -> None:
        self._loop_task = asyncio.create_task(self.loop(), name="scheduler")

    async def shutdown(self, timeout: float = 30) -> None:
        self._stopping = True
        self.runner.stop_event.set()
        if self._loop_task:
            self._loop_task.cancel()
        if self._task and not self._task.done():
            log.warning("Waiting up to %ds for the active run to stop", int(timeout))
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                log.error("Active run did not stop in time")

    async def approve_instagram(self, run_id: int) -> tuple[bool, str]:
        if self.busy:
            return False, "Wait for the current pipeline run to finish"
        upload = self.db.upload_for_run(run_id, "instagram")
        if upload and upload["status"] in ("success", "uploading"):
            return False, f"Instagram upload already {upload['status']}"
        async with self._run_lock:
            self._task = asyncio.create_task(asyncio.to_thread(self.runner.approve_instagram, run_id),
                                             name=f"instagram-{run_id}")
        return True, "Publishing to Instagram…"

    def next_run(self) -> str | None:
        if self.paused or not settings.is_configured:
            return None
        return next_slot(datetime.now(self.tz), self.tz).isoformat()
