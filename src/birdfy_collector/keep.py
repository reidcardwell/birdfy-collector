"""Keep and un-Keep, and the one expiry rule.

Keep sets the flag in the database first, then moves the file. Maintenance finishes a move
that was interrupted, so the flag, not the folder, is the truth.
"""

import logging
import time
from dataclasses import dataclass, field

from . import files
from .db import tx

log = logging.getLogger(__name__)

DAY = 86400
GRACE_DAYS = 7

ROWS = (
    "SELECT p.id, p.serial, p.alarm_id, p.filename, p.status, p.kept, p.unkept_at, p.deleted_at, "
    "v.ts_utc, f.public_id FROM photo p JOIN visit v USING (serial, alarm_id) "
    "JOIN feeder f ON f.serial = p.serial "
)


@dataclass
class KeepResult:
    kept: list = field(default_factory=list)
    refused: list = field(default_factory=list)  # already expired (or unknown)


def expires_at(visit_ts, photo, keep_unmarked_days):
    """When a saved photo expires: its visit time plus the setting, or 7 days after it was
    un-kept if that is later. None when it never does (kept, deleted, not saved, setting 0)."""
    if photo["status"] != "saved" or photo["kept"] or photo["deleted_at"] is not None:
        return None
    if not keep_unmarked_days:
        return None
    at = visit_ts + keep_unmarked_days * DAY
    if photo["unkept_at"] is not None:
        at = max(at, photo["unkept_at"] + GRACE_DAYS * DAY)
    return at


def _move(conn, data_dir, ids, to_kept):
    """Best effort; a move that fails is finished by maintenance."""
    for pid in ids:
        row = conn.execute(ROWS + "WHERE p.id = ?", (pid,)).fetchone()
        try:
            files.move_photo(data_dir, row["public_id"], row["alarm_id"], row["filename"], to_kept)
        except FileNotFoundError:
            pass  # no file yet, or maintenance already moved it
        except OSError as e:
            log.warning("could not move photo %s: %s", pid, e)


def keep_photos(conn, data_dir, ids) -> KeepResult:
    """One conditional update per photo decides against expiry. Keeping a kept photo is fine."""
    result = KeepResult()
    with tx(conn):
        for pid in dict.fromkeys(int(i) for i in ids):
            changed = conn.execute(
                "UPDATE photo SET kept = 1 WHERE id = ? AND deleted_at IS NULL", (pid,)
            ).rowcount
            (result.kept if changed else result.refused).append(pid)
    _move(conn, data_dir, result.kept, True)
    return result


def keep_visit(conn, data_dir, serial, alarm_id) -> KeepResult:
    """Keep every photo of the visit, and every photo that arrives later."""
    result = KeepResult()
    with tx(conn):
        conn.execute(
            "UPDATE visit SET keep_all = 1 WHERE serial = ? AND alarm_id = ?", (serial, alarm_id)
        )
        rows = conn.execute(
            "SELECT id, deleted_at IS NOT NULL FROM photo WHERE serial = ? AND alarm_id = ?",
            (serial, alarm_id),
        ).fetchall()
        for pid, deleted in rows:
            if deleted:
                result.refused.append(pid)
            else:
                conn.execute("UPDATE photo SET kept = 1 WHERE id = ?", (pid,))
                result.kept.append(pid)
    _move(conn, data_dir, result.kept, True)
    return result


def unkeep_photos(conn, data_dir, ids, now=None) -> list:
    """Clear Keep. Returns the ids that changed."""
    now = int(time.time()) if now is None else now
    changed = []
    with tx(conn):
        for pid in dict.fromkeys(int(i) for i in ids):
            if conn.execute(
                "UPDATE photo SET kept = 0, unkept_at = ? "
                "WHERE id = ? AND kept = 1 AND deleted_at IS NULL",
                (now, pid),
            ).rowcount:
                changed.append(pid)
    _move(conn, data_dir, changed, False)
    return changed


def unkeep_visit(conn, data_dir, serial, alarm_id, now=None) -> list:
    now = int(time.time()) if now is None else now
    with tx(conn):
        conn.execute(
            "UPDATE visit SET keep_all = 0 WHERE serial = ? AND alarm_id = ?", (serial, alarm_id)
        )
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM photo WHERE serial = ? AND alarm_id = ? AND kept = 1",
            (serial, alarm_id),
        )]
    return unkeep_photos(conn, data_dir, ids, now)
