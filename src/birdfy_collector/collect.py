"""One collection run: pages, photos and feeder status, with an honest success rule."""

import contextlib
import fcntl
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from . import redact, store
from .api import BirdfyError
from .db import tx
from .events import EventError, parse_event

log = logging.getLogger(__name__)

LOCK_NAME = ".collect.lock"
MIN_GAP = 15 * 60  # C2: never collect within 15 minutes of the last collection
JOB = "collect"
OVERLAP = 48 * 3600  # re-read this far before the last success, for late species and photos


@dataclass
class Result:
    status: str  # "ok", "error" or "busy"
    error: str | None = None
    feeders: int = 0
    new_visits: int = 0
    photos_saved: int = 0
    photos_failed: int = 0


def next_allowed(db) -> int:
    """The end of the last collection (its start if it never finished) plus 15 minutes,
    whether it succeeded or not. 0 when there has been none."""
    row = db.execute(
        "SELECT started, finished FROM run WHERE job = ? ORDER BY id DESC LIMIT 1", (JOB,)
    ).fetchone()
    return 0 if row is None else (row["finished"] or row["started"] or 0) + MIN_GAP


def last_success(db) -> int | None:
    """The finish time of the newest collect run without an error."""
    return db.execute(
        "SELECT MAX(finished) FROM run WHERE job = ? AND error IS NULL AND finished IS NOT NULL",
        (JOB,),
    ).fetchone()[0]


def _clock(now):
    return now if callable(now) else (lambda: now)


def _count(db, table) -> int:
    return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


async def run_collection(settings, db, api, now=time.time) -> Result:
    """`now` is a clock: a function returning seconds, or a fixed number of seconds."""
    clock = _clock(now)
    fd = os.open(Path(settings.data_dir) / LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return Result("busy")
        started = int(clock())
        with tx(db):
            run_id = db.execute(
                "INSERT INTO run (job, started) VALUES (?, ?)", (JOB, started)
            ).lastrowid
        result = Result("ok")
        errors: list[str] = []
        try:
            await _collect(settings, db, api, clock, result, errors)
        except Exception as err:  # a bug must still close the run row
            log.exception("collection crashed")
            errors.append(f"internal error: {type(err).__name__}")
        error = redact.redact("; ".join(errors)) if errors else None
        with tx(db):
            db.execute(
                "UPDATE run SET finished = ?, error = ? WHERE id = ?",
                (int(clock()), error, run_id),
            )
        result.status, result.error = ("error" if error else "ok"), error
        return result
    finally:
        os.close(fd)  # closing the descriptor drops the lock


async def _collect(settings, db, api, clock, result, errors):
    try:
        feeders = await api.feeders()
    except BirdfyError as err:
        errors.append(f"could not list the feeders: {err}")
        return
    if not feeders:
        errors.append("the account has no feeders")
        return
    result.feeders = len(feeders)
    since, visits_before = last_success(db), _count(db, "visit")
    pids = {f.serial: store.upsert_feeder(db, f.serial, f.name) for f in feeders}
    for feeder in feeders:
        errors.extend(await _read_pages(db, api, feeder, pids[feeder.serial], since, clock))
    result.new_visits = _count(db, "visit") - visits_before


async def _read_pages(db, api, feeder, pid, since, clock) -> list[str]:
    """Read one feeder's pages newest first, committing each page as it is stored. Stops
    after the page that reaches 48 hours before the last success, unless the feeder has
    never been read in full. Returns the errors, named by the feeder's public id."""
    serial = feeder.serial
    done = db.execute("SELECT backfilled_at FROM feeder WHERE serial = ?", (serial,)).fetchone()[0]
    cutoff = None if done is None or since is None else since - OVERLAP
    unusable = 0
    try:
        async with contextlib.aclosing(api.event_pages(serial)) as pages:
            async for events in pages:
                oldest = None
                with tx(db):
                    for raw in events:
                        try:
                            ts = parse_event(raw).ts_utc
                        except EventError:
                            unusable += 1
                            continue
                        store.store_event(db, serial, raw)
                        oldest = ts if oldest is None else min(oldest, ts)
                if cutoff is not None and oldest is not None and oldest <= cutoff:
                    return _unusable(pid, unusable)
    except BirdfyError as err:
        return [f"feeder {pid}: events not fully read: {err}", *_unusable(pid, unusable)]
    if unusable:
        return _unusable(pid, unusable)
    if done is None:  # only now has every page been read
        with tx(db):
            db.execute(
                "UPDATE feeder SET backfilled_at = ? WHERE serial = ?", (int(clock()), serial)
            )
    return []


def _unusable(pid, count) -> list[str]:
    return [f"feeder {pid}: {count} event(s) in an unrecognized form"] if count else []
