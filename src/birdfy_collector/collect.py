"""One collection run: pages, photos and feeder status, with an honest success rule."""

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from . import files, redact, store
from .api import LINK_BATCH, BirdfyError, BirdfyReplyError, StatusNotAllowed, StatusUnsupported
from .db import tx
from .events import EventError, parse_event

log = logging.getLogger(__name__)

LOCK_NAME = ".collect.lock"
MIN_GAP = 15 * 60  # C2: never collect within 15 minutes of the last collection
JOB = "collect"
OVERLAP = 48 * 3600  # re-read this far before the last success, for late species and photos
NEWEST = 20  # the events judged when deciding whether Birdfy changed its format
FORMAT_CHANGED = 5  # this many unreadable ones among them are no longer odd ones out
MAX_DOWNLOADS = 4
GB = 1024**3
STALE_AFTER = 24 * 3600
RETRY_GAPS = (1, 1, 2, 4, 8, 10, 14, 15, 17)  # hours since the last attempt; 72 in all
RETRY_TOLERANCE = 5 * 60


@dataclass
class Result:
    status: str  # "ok", "error" or "busy"
    error: str | None = None
    feeders: int = 0
    new_visits: int = 0
    photos_saved: int = 0
    photos_failed: int = 0
    low_disk: bool = False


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
    visits_before = _count(db, "visit")
    pids = {f.serial: store.upsert_feeder(db, f.serial, f.name) for f in feeders}
    for feeder in feeders:
        store.set_feeder_model(db, pids[feeder.serial], feeder.model)
        errors.extend(await _read_pages(db, api, feeder, pids[feeder.serial], clock))
    store.retry_unreadable(db)  # after the pages, so a newer answer for a visit wins
    result.new_visits = _count(db, "visit") - visits_before
    for feeder in feeders:
        if not result.low_disk:  # one message; the next run checks again
            errors.extend(
                await _photos(settings, db, api, feeder, pids[feeder.serial], clock, result)
            )
    errors.extend(_stale_failures(db, list(pids), int(clock())))
    for feeder in feeders:  # last, and never an error: see _read_status
        await _read_status(db, api, feeder, pids[feeder.serial], clock)


_STATUS_STATES = ((StatusNotAllowed, "not_allowed"), (StatusUnsupported, "unsupported"))


async def _read_status(db, api, feeder, pid, clock) -> None:
    """One status read per feeder. A refusal, a failure or an unsupported model is recorded
    as the feeder's state, stores no row, and is logged once when the state changes."""
    serial = feeder.serial
    before = db.execute(
        "SELECT status_state FROM feeder WHERE serial = ?", (serial,)
    ).fetchone()[0]
    try:
        status = await api.feeder_status(feeder)
    except BirdfyError as err:
        state = next((s for kind, s in _STATUS_STATES if isinstance(err, kind)), "unavailable")
        store.feeder_status_failed(db, serial, state, now=int(clock()))
    else:
        state = "ok"
        store.save_feeder_status(
            db, serial, int(clock()), status.battery, _flag(status.charging),
            status.wifi_signal, _flag(status.connected), now=int(clock()),
        )
    if state != before and not (before is None and state == "ok"):
        log.warning("Feeder %s status is now: %s", pid, state)


def _flag(value) -> int | None:
    return None if value is None else int(value)


async def _read_pages(db, api, feeder, pid, clock) -> list[str]:
    """Read one feeder's pages newest first, committing each page as it is stored. Stops
    after the page that reaches 48 hours before this feeder's last full read, unless it has
    never been read in full. Returns the errors, named by the feeder's public id."""
    serial = feeder.serial
    started = int(clock())
    done = db.execute("SELECT backfilled_at FROM feeder WHERE serial = ?", (serial,)).fetchone()[0]
    cutoff = None if done is None else done - OVERLAP
    unusable = seen = newest_unusable = 0  # events come newest first
    try:
        async with contextlib.aclosing(api.event_pages(serial)) as pages:
            async for events in pages:
                oldest = None
                with tx(db):
                    for raw in events:
                        seen += 1
                        try:
                            ts = parse_event(raw).ts_utc
                        except EventError as err:
                            unusable += 1
                            newest_unusable += seen <= NEWEST
                            store.save_unreadable(db, serial, raw, str(err), started)
                            continue
                        store.store_event(db, serial, raw)
                        oldest = ts if oldest is None else min(oldest, ts)
                # A page with nothing readable has no time to compare: going on would read
                # the whole history again on every run.
                if cutoff is not None and (oldest is None or oldest <= cutoff):
                    break
    except BirdfyError as err:
        _warn_unusable(pid, unusable)
        return [f"feeder {pid}: events not fully read: {err}"]
    _warn_unusable(pid, unusable)
    newest = min(seen, NEWEST)
    if newest_unusable >= FORMAT_CHANGED or (newest_unusable == newest and newest > 1):
        # Worded like a failed page, because Keep requests must wait for such a visit too.
        return [(f"feeder {pid}: events not fully read: {newest_unusable} of the newest {newest} "
                 "could not be read; Birdfy may have changed its format")]
    _mark_read(db, serial, started)  # only now has every needed page been read
    return []


def _mark_read(db, serial, started) -> None:
    """Record when this feeder was last read in full: the base of its next cutoff."""
    with tx(db):
        db.execute("UPDATE feeder SET backfilled_at = ? WHERE serial = ?", (started, serial))


def _stale_failures(db, serials, now) -> list[str]:
    """The success rule's last clause: a photo failing for more than 24 hours blocks success
    until it is marked unavailable. Unavailable photos no longer count. Only feeders on the
    account in this run are counted, as only their photos are retried."""
    marks = ",".join("?" * len(serials))
    count = db.execute(
        "SELECT COUNT(*) FROM photo WHERE status = 'failed' AND deleted_at IS NULL "
        f"AND first_failed_at < ? AND serial IN ({marks})",
        (now - STALE_AFTER, *serials),
    ).fetchone()[0]
    return [f"{count} photo(s) have been failing for more than 24 hours"] if count else []


def _wanted(db, serial, alarm_id, now) -> list:
    """Photos of a visit to fetch now: new ones, and failed ones whose retry is due."""
    rows = db.execute(
        "SELECT filename, status, attempts, last_attempt_at FROM photo WHERE serial = ? "
        "AND alarm_id = ? AND deleted_at IS NULL AND status IN ('pending', 'failed')",
        (serial, alarm_id),
    ).fetchall()
    return [r for r in rows if r["status"] == "pending" or _retry_due(r, now)]


def _retry_due(row, now) -> bool:
    """Whether the gap since the last attempt has passed (less a little tolerance, so an
    hourly run is not just too early). The tenth failure makes a photo unavailable."""
    if not row["attempts"] or row["last_attempt_at"] is None:
        return True
    gap = RETRY_GAPS[min(row["attempts"], len(RETRY_GAPS)) - 1] * 3600
    return now >= row["last_attempt_at"] + gap - RETRY_TOLERANCE


def _visits_to_check(db, serial, now) -> list[str]:
    """Newest first: visits never checked, visits from the last 48 hours, and visits with
    a photo still to fetch (new, or failed with its retry due)."""
    due = {
        r["alarm_id"]
        for r in db.execute(
            "SELECT alarm_id, status, attempts, last_attempt_at FROM photo WHERE serial = ? "
            "AND deleted_at IS NULL AND status IN ('pending', 'failed')",
            (serial,),
        )
        if r["status"] == "pending" or _retry_due(r, now)
    }
    rows = db.execute(
        "SELECT alarm_id, ts_utc, links_checked_at FROM visit WHERE serial = ? "
        "ORDER BY ts_utc DESC",
        (serial,),
    )
    return [
        r["alarm_id"]
        for r in rows
        if r["links_checked_at"] is None or r["ts_utc"] >= now - OVERLAP or r["alarm_id"] in due
    ]


def _raw_event(db, serial, alarm_id) -> dict:
    row = db.execute(
        "SELECT raw_json FROM visit WHERE serial = ? AND alarm_id = ?", (serial, alarm_id)
    ).fetchone()
    try:
        raw = json.loads(row["raw_json"])
    except (TypeError, ValueError):
        raw = None
    return {**(raw if isinstance(raw, dict) else {}), "alarmId": alarm_id}


async def _photos(settings, db, api, feeder, pid, clock, result) -> list[str]:
    """Request links 20 visits at a time, add a row for every link name, download at most 4
    at once, and commit per batch. Links are never stored or logged."""
    serial = feeder.serial
    ids = _visits_to_check(db, serial, int(clock()))
    sem = asyncio.Semaphore(MAX_DOWNLOADS)

    async def fetch(alarm_id, name, url):
        async with sem:
            try:
                data = await api.download(url)
                if store.save_photo(db, settings.data_dir, serial, alarm_id, name, data):
                    result.photos_saved += 1
            except (BirdfyError, files.CorruptImage, OSError):
                failed(alarm_id, name)

    def failed(alarm_id, name):
        store.photo_failed(db, serial, alarm_id, name, now=int(clock()))
        result.photos_failed += 1

    errors: list[str] = []
    for start in range(0, len(ids), LINK_BATCH):
        batch = ids[start : start + LINK_BATCH]
        if message := _low_space(settings):  # C8: visits are stored, nothing is downloaded
            result.low_disk = True
            return [*errors, message]
        bad = 0
        try:
            try:
                links = await api.photo_links(serial, [_raw_event(db, serial, a) for a in batch])
            except BirdfyReplyError as reply_err:
                # ask visit by visit, so one malformed visit blocks no other
                links = {}
                for alarm_id in batch:
                    try:
                        links.update(
                            await api.photo_links(serial, [_raw_event(db, serial, alarm_id)])
                        )
                    except BirdfyReplyError:
                        bad += 1
                if bad == len(batch):  # the whole reply is unusable: stop, no attempt is used up
                    raise reply_err from None
        except BirdfyError as err:  # no photo attempt is used up
            return [*errors, f"feeder {pid}: photo links not received: {err}"]
        if bad:  # only these visits are at fault: their photos count an attempt below
            errors.append(f"feeder {pid}: photo links for {bad} visit(s) in an unusable form")
        downloads = []
        for alarm_id in batch:
            names = links.get(alarm_id)
            if names:
                store.add_photo_names(db, serial, alarm_id, names)
            for row in _wanted(db, serial, alarm_id, int(clock())):
                url = (names or {}).get(row["filename"])
                if url is None:  # the visit or this photo is missing from the reply
                    failed(alarm_id, row["filename"])
                else:
                    downloads.append(fetch(alarm_id, row["filename"], url))
        await asyncio.gather(*downloads)
        with tx(db):
            db.executemany(
                "UPDATE visit SET links_checked_at = ? WHERE serial = ? AND alarm_id = ?",
                [(int(clock()), serial, a) for a in batch],
            )
    return errors


def _low_space(settings) -> str | None:
    free, need = files.free_space(settings.data_dir), settings.min_free_gb * GB
    if free >= need:
        return None
    return f"disk space is low: {free / GB:.1f} GB free, {settings.min_free_gb} GB required"


def _warn_unusable(pid, count) -> None:
    """Events that cannot be parsed are saved as received and logged, not an error: every page
    was still read, so the read cutoff must advance. The page shows how many there are."""
    if count:
        log.warning("feeder %s: %s event(s) in an unrecognized form were saved unread", pid, count)
