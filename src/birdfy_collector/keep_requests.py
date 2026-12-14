"""Keep requests: keep a visit that may not be collected yet.

A request naming a stored visit is kept at once. Any other is stored as 'waiting', and the
next collection that can answer it settles it. The newest answer per feeder stays in the
database, so it survives a restart.
"""

import logging
from datetime import datetime

from . import keep, store
from .db import tx
from .ids import valid_alarm_id

log = logging.getLogger(__name__)

MAX_WAITING = 20
SAVED = "Saved, photos kept when they arrive"
COUNTED = "(v.verdict = 'species' OR (v.verdict IS NULL AND v.is_bird = 1))"


class Answer:
    def __init__(self, status, message, request_id=None):
        self.status, self.message, self.request_id = status, message, request_id

    def __repr__(self):
        return f"Answer({self.status!r}, {self.message!r})"


def _finish(service, serial, alarm_id, now, status, message) -> Answer:
    with tx(service.db):
        rid = service.db.execute(
            "INSERT INTO keep_request (serial, alarm_id, requested_at, status, message, "
            "finished_at) VALUES (?, ?, ?, ?, ?, ?)",
            (serial, alarm_id, now, status, message, int(now)),
        ).lastrowid
    service.publish("kept")
    return Answer(status, message, rid)


def request_keep(service, feeder_public_id, event_id=None) -> Answer:
    """No event id means the newest visit made before the request."""
    db, now = service.db, service.clock()  # not rounded: see settle
    feeder = None
    if isinstance(feeder_public_id, str):
        feeder = db.execute(
            "SELECT serial FROM feeder WHERE public_id = ?", (feeder_public_id,)
        ).fetchone()
    if feeder is None:
        return Answer("refused", "Unknown feeder")
    serial = feeder[0]
    if event_id is not None and not valid_alarm_id(event_id):
        return _finish(service, serial, None, now, "refused", "Malformed event id")
    if event_id is not None and db.execute(
        "SELECT 1 FROM visit WHERE serial = ? AND alarm_id = ?", (serial, event_id)
    ).fetchone():
        return _finish(service, serial, event_id, now, "done", _keep_now(service, serial, event_id))
    with tx(db):
        same = db.execute(
            "SELECT id FROM keep_request WHERE serial = ? AND status = 'waiting' AND alarm_id IS ?",
            (serial, event_id),
        ).fetchone()
        if same:  # a repeat adds no row; a repeat of "newest" moves its moment to now
            if event_id is None:
                db.execute("UPDATE keep_request SET requested_at = ? WHERE id = ?", (now, same[0]))
            return Answer("waiting", SAVED, same[0])
        waiting = db.execute(
            "SELECT COUNT(*) FROM keep_request WHERE serial = ? AND status = 'waiting'", (serial,)
        ).fetchone()[0]
        rid = None
        if waiting < MAX_WAITING:
            rid = db.execute(
                "INSERT INTO keep_request (serial, alarm_id, requested_at, status) "
                "VALUES (?, ?, ?, 'waiting')",
                (serial, event_id, now),
            ).lastrowid
    if rid is None:
        return _finish(service, serial, event_id, now, "refused",
                       f"Too many keep requests are waiting ({MAX_WAITING})")
    service.wake()  # the collection comes forward
    return Answer("waiting", SAVED, rid)


def _keep_now(service, serial, alarm_id) -> str:
    db = service.db
    result = keep.keep_visit(db, service.settings.data_dir, serial, alarm_id)
    visit = (serial, alarm_id)
    names = ", ".join(dict.fromkeys(s for s, _ in store.effective_species(db, visit)))
    names = names or ("Unidentified bird" if store.is_counted(db, visit) else "Not a bird")
    ts, checked = db.execute(
        "SELECT ts_utc, links_checked_at FROM visit WHERE serial = ? AND alarm_id = ?", visit
    ).fetchone()
    more = checked is None or db.execute(
        "SELECT 1 FROM photo WHERE serial = ? AND alarm_id = ? AND deleted_at IS NULL "
        "AND status IN ('pending', 'failed')",
        visit,
    ).fetchone()
    n = len(result.kept)
    at = datetime.fromtimestamp(ts, service.tz).strftime("%H:%M")
    text = f"Kept {n} photo{'' if n == 1 else 's'}, {names} {at}"
    return text + (", more photos will be kept when they arrive" if more else "")


def _read_fully(result, public_id) -> bool:
    """Whether the collection read every page of the feeder, judged from its error text."""
    error = result.error or ""
    if not error:
        return True
    return not (
        result.feeders == 0
        or "internal error" in error
        or f"feeder {public_id}: events not fully read" in error
    )


def settle(service, result, started) -> list:
    """Settle waiting requests after a collection that started at `started`."""
    db, now, answers = service.db, int(service.clock()), []
    rows = db.execute(
        "SELECT r.id, r.serial, r.alarm_id, r.requested_at, f.public_id FROM keep_request r "
        "JOIN feeder f ON f.serial = r.serial WHERE r.status = 'waiting' ORDER BY r.id"
    ).fetchall()
    for row in rows:
        after = started > row["requested_at"]  # the collection began after the request
        full = after and _read_fully(result, row["public_id"])
        serial, alarm_id = row["serial"], row["alarm_id"]
        if alarm_id is None:  # newest counted bird visit at or before the request
            if not after:
                continue
            found = db.execute(
                "SELECT v.alarm_id FROM visit v WHERE v.serial = ? AND v.ts_utc <= ? AND "
                + COUNTED + " ORDER BY v.ts_utc DESC, v.alarm_id DESC LIMIT 1",
                (serial, row["requested_at"]),
            ).fetchone()
            alarm_id = found[0] if found else None
            missing = "No bird visit found before the request"
        else:
            stored = db.execute(
                "SELECT 1 FROM visit WHERE serial = ? AND alarm_id = ?", (serial, alarm_id)
            ).fetchone()
            if not stored and store.is_unreadable(db, serial, alarm_id):
                continue  # Birdfy has it: keep it once it can be read
            alarm_id = alarm_id if stored else None
            missing = "Birdfy does not know that visit"
        if alarm_id is not None:
            status, message = "done", _keep_now(service, serial, alarm_id)
        elif full:
            status, message = "refused", missing
        else:
            continue  # keeps waiting
        with tx(db):
            db.execute(
                "UPDATE keep_request SET status = ?, message = ?, finished_at = ? "
                "WHERE id = ? AND status = 'waiting'",
                (status, message, now, row["id"]),
            )
        service.publish("kept")
        answers.append(Answer(status, message, row["id"]))
    return answers


def last_results(db) -> dict:
    """The newest answer per feeder, by public id, as stored."""
    out = {}
    for r in db.execute(
        "SELECT f.public_id, r.alarm_id, r.status, r.message, r.finished_at FROM keep_request r "
        "JOIN feeder f ON f.serial = r.serial WHERE r.status != 'waiting' "
        "ORDER BY r.finished_at, r.id"
    ):
        out[r["public_id"]] = dict(r)
    return out
