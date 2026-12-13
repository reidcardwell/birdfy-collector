"""One collection run: pages, photos and feeder status, with an honest success rule."""

import fcntl
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from . import redact
from .api import BirdfyError
from .db import tx

log = logging.getLogger(__name__)

LOCK_NAME = ".collect.lock"
MIN_GAP = 15 * 60  # C2: never collect within 15 minutes of the last collection
JOB = "collect"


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
