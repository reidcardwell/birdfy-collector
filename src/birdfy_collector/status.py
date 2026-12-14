"""What the program reports about itself: the last collection, the next, the backfill,
the safety stop and the last error."""

import json
from dataclasses import dataclass

from . import collect
from .maintain import STOP_KEY
from .service import MAINTAIN_JOB, next_collection


@dataclass
class Status:
    last_success: int | None
    next_collection: int
    backfill_complete: bool
    safety_stop: dict | None
    last_error: str  # "none" when both jobs last finished cleanly
    unreadable: int  # events saved as received because they could not be read: a warning


def backfill_complete(db) -> bool:
    """Every feeder backfilled and no visit with unchecked links."""
    feeders = db.execute("SELECT COUNT(*) FROM feeder").fetchone()[0]
    open_feeders = db.execute(
        "SELECT COUNT(*) FROM feeder WHERE backfilled_at IS NULL"
    ).fetchone()[0]
    unchecked = db.execute(
        "SELECT COUNT(*) FROM visit WHERE links_checked_at IS NULL"
    ).fetchone()[0]
    return feeders > 0 and not open_feeders and not unchecked


def safety_stop(db) -> dict | None:
    row = db.execute("SELECT value FROM setting WHERE key = ?", (STOP_KEY,)).fetchone()
    try:
        value = json.loads(row[0]) if row else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def last_error(db) -> str:
    """The error of each job's newest finished run, if it had one."""
    found = []
    for job in (collect.JOB, MAINTAIN_JOB):
        row = db.execute(
            "SELECT error FROM run WHERE job = ? AND finished IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (job,),
        ).fetchone()
        if row and row[0]:
            found.append(f"{job}: {row[0]}")
    return "; ".join(found) or "none"


def get_status(db, interval_minutes) -> Status:
    return Status(
        collect.last_success(db),
        next_collection(db, interval_minutes),
        backfill_complete(db),
        safety_stop(db),
        last_error(db),
        db.execute("SELECT COUNT(*) FROM unreadable_event").fetchone()[0],
    )
