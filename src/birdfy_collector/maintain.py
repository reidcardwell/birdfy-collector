"""Nightly maintenance. The only code that deletes anything, and only from photos/unkept
and thumbs: never a kept photo, never a visit row."""

import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import files
from .db import tx
from .keep import DAY, ROWS, expires_at

log = logging.getLogger(__name__)

SNAPSHOT = "birdfy-snapshot.db"
STOP_KEY = "expiry_stop"
SAFETY_FRACTION = 0.25
RECENT_DAYS = 20
TEMP_MAX_AGE = DAY


@dataclass
class DeleteResult:
    expired: int = 0
    total: int = 0
    deleted: int = 0
    stopped: bool = False
    errors: list = field(default_factory=list)


@dataclass
class Report:
    errors: list = field(default_factory=list)
    delete: DeleteResult | None = None


def _path(data_dir, row, kept):
    return files.photo_path(data_dir, row["public_id"], row["alarm_id"], row["filename"], kept)


# --- 1. finish interrupted moves -----------------------------------------------------


def _present(path) -> bool:
    """A zero-length file is a write that never reached the disk: treat it as missing."""
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def finish_moves(conn, data_dir, now) -> list:
    """Put every live saved photo in the folder its flag names. A file missing from both
    folders sends the photo back to pending (a recent visit) or to unavailable."""
    errors, missing_kept = [], []
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM photo WHERE status = 'saved' AND deleted_at IS NULL")]
    for pid in ids:
        try:
            # The write lock keeps a Keep from flipping the flag while the file moves.
            with tx(conn):
                row = conn.execute(ROWS + "WHERE p.id = ?", (pid,)).fetchone()
                if row["status"] != "saved" or row["deleted_at"] is not None:
                    continue
                want = bool(row["kept"])
                dest, other = _path(data_dir, row, want), _path(data_dir, row, not want)
                if _present(dest):
                    continue
                if _present(other):
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(other, dest)
                    continue
                if _present(dest):  # moved by a Keep between the two checks
                    continue
                if want:
                    missing_kept.append(pid)
                    continue
                recent = now - row["ts_utc"] < RECENT_DAYS * DAY
                conn.execute(
                    "UPDATE photo SET status = ?, attempts = 0, first_failed_at = NULL, "
                    "last_attempt_at = NULL WHERE id = ?",
                    ("pending" if recent else "unavailable", pid),
                )
        except (OSError, sqlite3.Error) as e:
            errors.append(f"could not finish move for photo {pid}: {e}")
    if missing_kept:
        errors.append(
            f"{len(missing_kept)} kept photos have no file (first ids: {missing_kept[:5]}); "
            "restore them from a backup"
        )
    return errors


# --- 2. leftovers of claimed photos --------------------------------------------------


def _remove_files(data_dir, row) -> None:
    files.delete_file(data_dir, _path(data_dir, row, False))
    files.delete_file(data_dir, files.thumb_path(data_dir, row["id"]))


def remove_leftovers(conn, data_dir) -> list:
    errors = []
    for row in conn.execute(ROWS + "WHERE p.deleted_at IS NOT NULL").fetchall():
        try:
            _remove_files(data_dir, row)
        except (OSError, ValueError) as e:
            errors.append(f"could not remove files of deleted photo {row['id']}: {e}")
    return errors


# --- 3. expiry -----------------------------------------------------------------------


def _expired(conn, now, days) -> tuple:
    """(expired rows, how many saved unmarked photos are not yet deleted)."""
    rows = conn.execute(
        ROWS + "WHERE p.status = 'saved' AND p.kept = 0 AND p.deleted_at IS NULL"
    ).fetchall()
    out = []
    for r in rows:
        at = expires_at(r["ts_utc"], r, days)
        if at is not None and at < now:
            out.append(r)
    return out, len(rows)


def get_stop(conn):
    """The active safety stop as {count, total, at}, or None."""
    row = conn.execute("SELECT value FROM setting WHERE key = ?", (STOP_KEY,)).fetchone()
    return json.loads(row[0]) if row else None


def delete_expired(conn, data_dir, keep_unmarked_days, now=None, force=False) -> DeleteResult:
    """Claim each expired photo in the database, then remove its files if the claim won.
    Without force, deletes nothing if more than 25% of the candidates would go. Either way
    the expired photos are worked out again here, and a run that deletes clears the stop."""
    now = int(time.time()) if now is None else now
    res = DeleteResult()
    expired, res.total = _expired(conn, now, keep_unmarked_days)
    res.expired = len(expired)
    if not force and res.expired and res.expired > SAFETY_FRACTION * res.total:
        res.stopped = True
        stop = {"count": res.expired, "total": res.total, "at": now}
        with tx(conn):
            conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)",
                         (STOP_KEY, json.dumps(stop)))
        res.errors.append(
            f"expiry stopped: {res.expired} of {res.total} unmarked photos "
            f"({res.expired * 100 // res.total}%) would expire, more than "
            f"{int(SAFETY_FRACTION * 100)}%, with keep_unmarked_days set to "
            f"{keep_unmarked_days}. Nothing was deleted. If that is right, run "
            "'maintain --force'."
        )
        return res
    for row in expired:
        with tx(conn):
            claimed = conn.execute(
                "UPDATE photo SET deleted_at = ? WHERE id = ? AND kept = 0 "
                "AND deleted_at IS NULL AND status = 'saved' AND unkept_at IS ?",
                (now, row["id"], row["unkept_at"]),
            ).rowcount
        if not claimed:
            continue
        res.deleted += 1
        try:
            _remove_files(data_dir, row)
        except (OSError, ValueError) as e:  # finished by remove_leftovers next run
            res.errors.append(f"could not remove files of expired photo {row['id']}: {e}")
    with tx(conn):
        conn.execute("DELETE FROM setting WHERE key = ?", (STOP_KEY,))
    return res


# --- 4. snapshot ---------------------------------------------------------------------


def snapshot(conn, data_dir) -> None:
    """Backup API to a temporary file, integrity check, then rename. A failure keeps the
    previous snapshot."""
    final = Path(data_dir) / SNAPSHOT
    tmp = final.with_name(SNAPSHOT + ".tmp")
    tmp.unlink(missing_ok=True)
    dest = sqlite3.connect(tmp)
    try:
        try:
            conn.backup(dest)
            result = [tuple(r) for r in dest.execute("PRAGMA integrity_check").fetchall()]
        finally:
            dest.close()
        if result != [("ok",)]:
            raise RuntimeError(f"snapshot failed integrity_check: {result[:3]}")
        os.replace(tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# --- 5. temporary files --------------------------------------------------------------


def remove_temp_files(data_dir, now) -> list:
    """Half-written files older than a day, in photos/unkept and thumbs only."""
    errors = []
    data_dir = Path(data_dir)
    for sub in ("photos/unkept", "thumbs"):
        for p in (data_dir / sub).rglob(".*.tmp"):
            try:
                if p.is_file() and p.stat().st_mtime < now - TEMP_MAX_AGE:
                    files.delete_file(data_dir, p)
            except (OSError, ValueError) as e:
                errors.append(f"could not remove temporary file {p.name}: {e}")
    return errors


# --- all of it -----------------------------------------------------------------------


def run_maintenance(conn, data_dir, keep_unmarked_days, now=None, force=False) -> Report:
    """Every step runs even if an earlier one fails; failures are collected as errors."""
    now = int(time.time()) if now is None else now
    report = Report()

    def step(name, fn):
        try:
            return fn()
        except Exception as e:
            log.exception("maintenance step %s failed", name)
            report.errors.append(f"{name} failed: {e}")

    report.errors += step("finish moves", lambda: finish_moves(conn, data_dir, now)) or []
    report.errors += step("remove leftovers", lambda: remove_leftovers(conn, data_dir)) or []
    report.delete = step(
        "expiry", lambda: delete_expired(conn, data_dir, keep_unmarked_days, now, force)
    )
    if report.delete:
        report.errors += report.delete.errors
    step("snapshot", lambda: snapshot(conn, data_dir))
    report.errors += step("temporary files", lambda: remove_temp_files(data_dir, now)) or []
    return report
