"""The one process every installation runs: the schedule, plus the parts in parts/."""

import asyncio
import importlib
import logging
import pkgutil
import signal
import time
from datetime import datetime, timedelta
from datetime import time as day_time
from zoneinfo import ZoneInfo

from . import collect, maintain, parts, redact
from . import db as dbm
from .db import tx

log = logging.getLogger(__name__)

CHANGES = ("collected", "kept", "corrected", "maintained", "settings")
MAINTAIN_AT = day_time(2, 30)
MAINTAIN_JOB = "maintain"
POLL = 30  # longest wait between looks at the schedule, in seconds
STOP_TIMEOUT = 10
BACKOFF = (1, 2, 5, 15, 30, 60, 300)  # seconds before a failed part restarts
HEALTHY_AFTER = 60  # a part that ran this long starts its backoff over
QUEUE_SIZE = 100


# --- the schedule, worked out from the database so it survives a restart ---------------


def last_start(db, job):
    row = db.execute(
        "SELECT started FROM run WHERE job = ? ORDER BY id DESC LIMIT 1", (job,)
    ).fetchone()
    return row[0] if row else None


def next_collection(db, interval_minutes) -> int:
    """One interval after the last start, never inside the 15 minutes after the last end.
    A Keep request that began waiting since the last start brings it forward to the end of
    that window (a time already past means now)."""
    allowed = collect.next_allowed(db)
    start = last_start(db, collect.JOB)
    if start is None:
        return allowed
    due = start + interval_minutes * 60
    if db.execute(
        "SELECT 1 FROM keep_request WHERE status = 'waiting' AND requested_at >= ? LIMIT 1",
        (start,),
    ).fetchone():
        due = 0
    return max(due, allowed)


def maintenance_slot(now, tz) -> int:
    """The latest 02:30 local time that is not after `now`. On a day the clock skips 02:30
    that is the same instant as 03:30; on a day it repeats, the first one."""
    today = datetime.fromtimestamp(now, tz).date()

    def at(day):
        return int(datetime.combine(day, MAINTAIN_AT, tzinfo=tz).timestamp())

    slot = at(today)
    return slot if slot <= now else at(today - timedelta(days=1))


def maintenance_due(db, now, tz) -> bool:
    last = last_start(db, MAINTAIN_JOB)
    return last is None or last < maintenance_slot(now, tz)


def discover_parts() -> list:
    found = []
    for info in pkgutil.iter_modules(parts.__path__):
        try:
            mod = importlib.import_module(f"{parts.__name__}.{info.name}")
        except Exception:
            log.exception("part %s could not be loaded", info.name)
            continue
        if callable(getattr(mod, "run", None)):
            found.append(mod)
    return found


class Service:
    def __init__(self, settings, db, clock=time.time, api=None, parts=None, backoff=BACKOFF):
        self.settings, self.db, self.clock, self.api = settings, db, clock, api
        self.tz = ZoneInfo(settings.time_zone)
        self._parts, self._backoff = parts, backoff
        self._subscribers: set[asyncio.Queue] = set()
        self._stop, self._wake, self.started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.exit_code = 0

    # --- changes ---

    def subscribe(self) -> asyncio.Queue:
        """A queue of change names: collected, kept, corrected, maintained, settings."""
        queue = asyncio.Queue(QUEUE_SIZE)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue) -> None:
        self._subscribers.discard(queue)

    def publish(self, change: str) -> None:
        for queue in self._subscribers:
            try:
                queue.put_nowait(change)
            except asyncio.QueueFull:
                log.warning("a subscriber is not keeping up; dropped %r", change)

    def wake(self) -> None:
        self._wake.set()

    def request_keep(self, feeder_public_id, event_id=None):
        from . import keep_requests

        return keep_requests.request_keep(self, feeder_public_id, event_id)

    # --- the schedule ---

    async def maybe_collect(self):
        """Collect if one is due. Returns the result, or None when nothing ran."""
        if self.api is None:
            return None
        now = self.clock()  # not rounded: a request in the same second must still order
        if now < next_collection(self.db, self.settings.collection_interval):
            return None
        result = await collect.run_collection(self.settings, self.db, self.api, self.clock)
        if result.status == "busy":
            return result
        self.publish("collected")
        try:
            from . import keep_requests

            keep_requests.settle(self, result, now)
        except Exception:
            log.exception("waiting keep requests could not be settled")
        return result

    async def maybe_maintain(self) -> bool:
        now = int(self.clock())
        if not maintenance_due(self.db, now, self.tz):
            return False
        with tx(self.db):
            run_id = self.db.execute(
                "INSERT INTO run (job, started) VALUES (?, ?)", (MAINTAIN_JOB, now)
            ).lastrowid
        try:
            errors = (await asyncio.to_thread(self._maintain_blocking, now)).errors
        except Exception as err:
            log.exception("maintenance crashed")
            errors = [f"internal error: {type(err).__name__}"]
        error = redact.redact("; ".join(errors)) if errors else None
        with tx(self.db):
            self.db.execute(
                "UPDATE run SET finished = ?, error = ? WHERE id = ?",
                (int(self.clock()), error, run_id),
            )
        self.publish("maintained")
        return True

    def _maintain_blocking(self, now):
        conn = dbm.connect(self.settings.data_dir)  # a connection belongs to one thread
        try:
            return maintain.run_maintenance(
                conn, self.settings.data_dir, self.settings.keep_unmarked_days, now=now
            )
        finally:
            conn.close()

    async def tick(self) -> None:
        """One look at the schedule. A failed run never stops the loop."""
        for step in (self.maybe_collect, self.maybe_maintain):
            try:
                await step()
            except Exception:
                log.exception("scheduled work failed: %s", step.__name__)

    async def _schedule_loop(self) -> None:
        while not self._stop.is_set():
            await self.tick()
            wait = POLL
            if self.api is not None:
                due = next_collection(self.db, self.settings.collection_interval)
                wait = min(POLL, max(0.5, due - self.clock()))
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), wait)
            except TimeoutError:
                pass

    # --- parts ---

    async def _supervise(self, mod) -> None:
        name = mod.__name__.rsplit(".", 1)[-1]
        critical = getattr(mod, "CRITICAL", False)
        failures = 0
        while not self._stop.is_set():
            began = time.monotonic()
            try:
                await mod.run(self)
                if not critical:
                    log.info("part %s finished", name)
                    return
                if not self._stop.is_set():
                    log.error("critical part %s stopped", name)
            except Exception:
                log.exception("part %s failed", name)
            if critical:
                self.exit_code = 1
                self.stop()
                return
            failures = 1 if time.monotonic() - began > HEALTHY_AFTER else failures + 1
            await asyncio.sleep(self._backoff[min(failures, len(self._backoff)) - 1])

    # --- running ---

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.stop)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        mods = discover_parts() if self._parts is None else self._parts
        tasks = [asyncio.create_task(self._schedule_loop())]
        tasks += [asyncio.create_task(self._supervise(m)) for m in mods]
        self.started.set()
        try:
            await self._stop.wait()
        finally:
            for task in tasks:
                task.cancel()
            _, pending = await asyncio.wait(tasks, timeout=STOP_TIMEOUT)
            if pending:
                log.error("%d task(s) did not stop within %d seconds", len(pending), STOP_TIMEOUT)
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass
        return self.exit_code
