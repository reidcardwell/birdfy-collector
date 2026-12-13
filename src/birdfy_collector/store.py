"""The one code path that stores events, photos, feeder status and corrections.

A visit is identified by the pair (serial, alarm_id).
"""

import hashlib
import json
import re
import time

from . import files
from .db import tx
from .events import EventError, parse_event
from .ids import public_id as make_public_id
from .ids import valid_alarm_id, valid_photo_name

MAX_ATTEMPTS = 10
_STATES = {"ok", "not_allowed", "unavailable", "unsupported"}


def _now() -> int:
    return int(time.time())


def _shot_ts(name: str):
    """Best effort: file names look like <prefix>_<visit ms>_<shot ms>_<w>_<h>_<n>.<ext>."""
    parts = name.split("_")
    if len(parts) > 2 and parts[2].isdigit():
        return int(parts[2]) // 1000
    return None


# --- feeders -----------------------------------------------------------------


def _slugify(name) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-") or "feeder"


def upsert_feeder(conn, serial: str, name: str | None) -> str:
    """Set the public id and, once only, a slug from the name. Returns the public id."""
    pid = make_public_id(serial)
    with tx(conn):
        conn.execute(
            "INSERT INTO feeder (serial, public_id, name) VALUES (?, ?, ?) "
            "ON CONFLICT(serial) DO UPDATE SET name = excluded.name",
            (serial, pid, name),
        )
        if conn.execute("SELECT slug FROM feeder WHERE serial = ?", (serial,)).fetchone()[0] is None:
            slug = _slugify(name)
            if conn.execute("SELECT 1 FROM feeder WHERE slug = ?", (slug,)).fetchone():
                slug = f"{slug}-{pid}"
            conn.execute("UPDATE feeder SET slug = ? WHERE serial = ?", (slug, serial))
    return pid


MODEL_KEY = "feeder_model:"


def set_feeder_model(conn, public_id: str, model: str | None) -> None:
    """Remember a feeder's model (not personal) for diagnostics, keyed by its public id."""
    if not model:
        return
    with tx(conn):
        conn.execute(
            "INSERT INTO setting (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (MODEL_KEY + public_id, str(model)[:40]),
        )


def _public_id(conn, serial) -> str:
    row = conn.execute("SELECT public_id FROM feeder WHERE serial = ?", (serial,)).fetchone()
    if row is None:
        raise KeyError(f"unknown feeder {serial}")
    return row[0]


# --- events ------------------------------------------------------------------


def store_event(conn, serial: str, raw: dict, replace: bool = True):
    """Insert or update a visit, replace its Birdfy species and add a pending row for the
    main photo. With replace=False an existing visit is left as it is. Returns the visit."""
    ev = parse_event(raw)
    visit = (serial, ev.alarm_id)
    with tx(conn):
        # An earlier copy that could not be read is out of date now.
        conn.execute("DELETE FROM unreadable_event WHERE serial = ? AND digest = ?",
                     (serial, _unreadable_key(raw)))
        exists = conn.execute(
            "SELECT 1 FROM visit WHERE serial = ? AND alarm_id = ?", visit
        ).fetchone()
        if exists and not replace:
            return visit
        conn.execute(
            "INSERT INTO visit (serial, alarm_id, ts_utc, is_bird, raw_json) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(serial, alarm_id) DO UPDATE SET "
            "ts_utc = excluded.ts_utc, is_bird = excluded.is_bird, raw_json = excluded.raw_json",
            (serial, ev.alarm_id, ev.ts_utc, int(ev.is_bird), json.dumps(raw)),
        )
        conn.execute(
            "DELETE FROM visit_species WHERE serial = ? AND alarm_id = ? AND source = 'birdfy'",
            visit,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO visit_species (serial, alarm_id, source, species, sex) "
            "VALUES (?, ?, 'birdfy', ?, ?)",
            [(*visit, sp, sex) for sp, sex in ev.species],
        )
        if ev.photo_name:
            add_photo_names(conn, serial, ev.alarm_id, [ev.photo_name])
    return visit


def _unreadable_key(raw) -> str:
    """One event, one row: by its alarm id when that is usable, otherwise by its content."""
    alarm_id = (raw.get("alarmId") or raw.get("id")) if isinstance(raw, dict) else None
    text = f"id:{alarm_id}" if valid_alarm_id(alarm_id) else json.dumps(raw, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def is_unreadable(conn, serial: str, alarm_id: str) -> bool:
    """Whether this event is saved but waits for a version that can read it."""
    return conn.execute(
        "SELECT 1 FROM unreadable_event WHERE serial = ? AND digest = ?",
        (serial, _unreadable_key({"alarmId": alarm_id})),
    ).fetchone() is not None


def save_unreadable(conn, serial: str, raw, reason: str, now: int) -> None:
    """Keep an event that cannot be parsed as it last came, unless it is already a visit."""
    alarm_id = (raw.get("alarmId") or raw.get("id")) if isinstance(raw, dict) else None
    if valid_alarm_id(alarm_id) and conn.execute(
        "SELECT 1 FROM visit WHERE serial = ? AND alarm_id = ?", (serial, alarm_id)
    ).fetchone():
        return
    conn.execute(
        "INSERT INTO unreadable_event (serial, digest, raw_json, reason, first_seen) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(serial, digest) DO UPDATE SET "
        "raw_json = excluded.raw_json, reason = excluded.reason",
        (serial, _unreadable_key(raw), json.dumps(raw), reason, now),
    )


def retry_unreadable(conn) -> int:
    """Store the saved events this version can read. Returns how many are still unreadable."""
    left = 0
    for rowid, serial, text in conn.execute(
        "SELECT rowid, serial, raw_json FROM unreadable_event"
    ).fetchall():
        try:
            with tx(conn):
                store_event(conn, serial, json.loads(text), replace=False)
                conn.execute("DELETE FROM unreadable_event WHERE rowid = ?", (rowid,))
        except EventError:
            left += 1
    return left


def add_photo_names(conn, serial, alarm_id, names) -> int:
    """Add a pending row for each new name. Returns how many were new."""
    names = list(names)
    if not valid_alarm_id(alarm_id) or not all(valid_photo_name(n) for n in names):
        raise ValueError("invalid alarm id or photo name")
    added = 0
    with tx(conn):
        for name in names:
            added += conn.execute(
                "INSERT OR IGNORE INTO photo (serial, alarm_id, filename, shot_ts) "
                "VALUES (?, ?, ?, ?)",
                (serial, alarm_id, name, _shot_ts(name)),
            ).rowcount
    return added


# --- photos ------------------------------------------------------------------


def _photo_row(conn, serial, alarm_id, name):
    return conn.execute(
        "SELECT p.*, v.keep_all FROM photo p JOIN visit v USING (serial, alarm_id) "
        "WHERE p.serial = ? AND p.alarm_id = ? AND p.filename = ?",
        (serial, alarm_id, name),
    ).fetchone()


def save_photo(conn, data_dir, serial, alarm_id, name, data: bytes):
    """Write the photo and mark it saved. Returns its path, or None for a photo that was
    deleted (it is never brought back). A corrupt photo raises and leaves no file."""
    add_photo_names(conn, serial, alarm_id, [name])
    row = _photo_row(conn, serial, alarm_id, name)
    if row["deleted_at"] is not None:
        return None
    kept = bool(row["kept"] or row["keep_all"])
    path = files.photo_path(data_dir, _public_id(conn, serial), alarm_id, name, kept)
    files.write_photo(path, data)
    with tx(conn):
        cur = _photo_row(conn, serial, alarm_id, name)
        now_kept = bool(cur["kept"] or cur["keep_all"])
        conn.execute(
            "UPDATE photo SET status = 'saved', kept = ?, attempts = 0, first_failed_at = NULL, "
            "last_attempt_at = NULL WHERE id = ?",
            (int(now_kept), row["id"]),
        )
        if now_kept != kept:
            # A Keep committed while the file was being written; move it to match.
            pid = _public_id(conn, serial)
            try:
                files.move_photo(data_dir, pid, alarm_id, name, now_kept)
            except FileNotFoundError:
                pass
            path = files.photo_path(data_dir, pid, alarm_id, name, now_kept)
    return path


def photo_failed(conn, serial, alarm_id, name, now=None) -> str:
    """Count one failed attempt. The tenth makes the photo unavailable. Returns the status."""
    now = _now() if now is None else now
    with tx(conn):
        conn.execute(
            "UPDATE photo SET attempts = attempts + 1, "
            "first_failed_at = COALESCE(first_failed_at, ?), last_attempt_at = ?, "
            "status = CASE WHEN attempts + 1 >= ? THEN 'unavailable' ELSE 'failed' END "
            "WHERE serial = ? AND alarm_id = ? AND filename = ?",
            (now, now, MAX_ATTEMPTS, serial, alarm_id, name),
        )
    return conn.execute(
        "SELECT status FROM photo WHERE serial = ? AND alarm_id = ? AND filename = ?",
        (serial, alarm_id, name),
    ).fetchone()[0]


# --- feeder status -----------------------------------------------------------


def save_feeder_status(conn, serial, ts_utc, battery=None, charging=None, wifi_signal=None,
                       connected=None, now=None):
    now = _now() if now is None else now
    with tx(conn):
        conn.execute(
            "INSERT INTO feeder_status (serial, ts_utc, battery, charging, wifi_signal, connected) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(serial, ts_utc) DO NOTHING",
            (serial, ts_utc, battery, charging, wifi_signal, connected),
        )
        conn.execute(
            "UPDATE feeder SET status_state = 'ok', status_checked_at = ? WHERE serial = ?",
            (now, serial),
        )


def feeder_status_failed(conn, serial, state, now=None):
    if state not in _STATES - {"ok"}:
        raise ValueError(f"invalid status state {state!r}")
    now = _now() if now is None else now
    with tx(conn):
        conn.execute(
            "UPDATE feeder SET status_state = ?, status_checked_at = ? WHERE serial = ?",
            (state, now, serial),
        )


# --- corrections -------------------------------------------------------------


def _clear_user(conn, visit):
    conn.execute(
        "DELETE FROM visit_species WHERE serial = ? AND alarm_id = ? AND source = 'user'", visit
    )


def set_species(conn, visit, species_sex):
    """The user's answer: these (species, sex) pairs."""
    pairs = {(sp.strip(), (sex or "").strip()) for sp, sex in species_sex if sp.strip()}
    if not pairs:
        raise ValueError("give at least one species, or use set_not_bird")
    with tx(conn):
        _clear_user(conn, visit)
        conn.executemany(
            "INSERT INTO visit_species (serial, alarm_id, source, species, sex) "
            "VALUES (?, ?, 'user', ?, ?)",
            [(*visit, sp, sex) for sp, sex in sorted(pairs)],
        )
        conn.execute(
            "UPDATE visit SET verdict = 'species' WHERE serial = ? AND alarm_id = ?", visit
        )


def set_not_bird(conn, visit):
    with tx(conn):
        _clear_user(conn, visit)
        conn.execute(
            "UPDATE visit SET verdict = 'not_bird' WHERE serial = ? AND alarm_id = ?", visit
        )


def clear_correction(conn, visit):
    with tx(conn):
        _clear_user(conn, visit)
        conn.execute("UPDATE visit SET verdict = NULL WHERE serial = ? AND alarm_id = ?", visit)


def _verdict(conn, visit):
    row = conn.execute(
        "SELECT verdict, is_bird FROM visit WHERE serial = ? AND alarm_id = ?", visit
    ).fetchone()
    if row is None:
        raise KeyError(f"unknown visit {visit}")
    return row["verdict"], row["is_bird"]


def effective_species(conn, visit) -> list:
    """The user's (species, sex) pairs when there are any, otherwise Birdfy's."""
    verdict, _ = _verdict(conn, visit)
    if verdict == "not_bird":
        return []
    rows = conn.execute(
        "SELECT source, species, sex FROM visit_species WHERE serial = ? AND alarm_id = ? "
        "ORDER BY species, sex",
        visit,
    ).fetchall()
    for source in ("user", "birdfy"):
        chosen = [(r["species"], r["sex"]) for r in rows if r["source"] == source]
        if chosen:
            return chosen
    return []


def is_counted(conn, visit) -> bool:
    """Whether the visit counts as a bird: the user's verdict wins over Birdfy's."""
    verdict, is_bird = _verdict(conn, visit)
    return verdict == "species" or (verdict is None and bool(is_bird))
