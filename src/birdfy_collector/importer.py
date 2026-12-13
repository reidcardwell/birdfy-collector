"""Import a saved copy: events.jsonl (one raw event per line) and
photos/<alarm id>/<file name>. Everything goes through the store, as cloud data does.
The source folder is only read; anything else in it is ignored."""

import contextlib
import fcntl
import json
from dataclasses import dataclass, field
from pathlib import Path

from . import files, store
from .collect import LOCK_NAME  # the one lock file, shared with the collection
from .events import parse_event
from .ids import public_id as make_public_id
from .ids import valid_alarm_id, valid_photo_name

EVENTS_FILE = "events.jsonl"


class ImportAbort(Exception):
    """The import cannot start; nothing was written."""


class Busy(ImportAbort):
    pass


@dataclass
class Report:
    events_read: int = 0
    visits_added: int = 0
    photos_added: int = 0
    photos_present: int = 0
    photos_expired: int = 0
    problems: list = field(default_factory=list)
    out_of_space: bool = False


@contextlib.contextmanager
def collection_lock(data_dir):
    """The lock a collection takes. Raises Busy if another run holds it."""
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    with open(Path(data_dir) / LOCK_NAME, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Busy("another collection or import is running") from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def read_events(folder):
    """Yield (line number, raw event or None, problem or None) for each non-blank line."""
    path = Path(folder) / EVENTS_FILE
    if not path.is_file():
        raise ImportAbort(f"{EVENTS_FILE} not found in {folder}")
    with open(path, encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except ValueError:
                yield n, None, "not valid JSON"
                continue
            if not isinstance(raw, dict):
                yield n, None, "not a JSON object"
                continue
            yield n, raw, None


# --- choosing the feeder -------------------------------------------------------


def _listing(known) -> str:
    return "\n".join(f"  {name or '(no name)'}  (id {pid})" for _, name, pid in known)


def known_feeders(conn):
    return [(r["serial"], r["name"], r["public_id"])
            for r in conn.execute("SELECT serial, name, public_id FROM feeder ORDER BY name")]


def _pic_serials(folder, known):
    serials = {s for s, _, _ in known}
    found = set()
    for _, raw, _ in read_events(folder):
        if raw and raw.get("pic"):
            found |= serials & set(str(raw["pic"]).split("?", 1)[0].split("/"))
    return found


def choose_feeder(conn, folder, feeder_arg, fetch_devices):
    """Returns (serial, name, in_database). `fetch_devices()` returns Birdfy's feeders
    (objects with serial and name) and is called only when the database has none."""
    known = known_feeders(conn)
    in_db = bool(known)
    if not known:
        known = [(f.serial, f.name, make_public_id(f.serial)) for f in fetch_devices()]
    if not known:
        raise ImportAbort("no feeder in the database or on the Birdfy account")
    if feeder_arg:
        want = feeder_arg.strip().lower()
        hits = [k for k in known if want in ((k[1] or "").lower(), k[2].lower())]
        if len(hits) != 1:
            raise ImportAbort(f"--feeder {feeder_arg!r} matches "
                              f"{'more than one feeder' if hits else 'no feeder'}. Feeders:\n"
                              + _listing(known))
        chosen = hits[0]
    elif len(known) == 1:
        chosen = known[0]
    else:
        found = _pic_serials(folder, known)
        if len(found) != 1:
            raise ImportAbort("Cannot tell which feeder these events belong to. "
                              "Run again with --feeder <name or id>. Feeders:\n" + _listing(known))
        chosen = next(k for k in known if k[0] in found)
    return chosen[0], chosen[1], in_db


# --- the import ----------------------------------------------------------------


def _import_events(conn, folder, serial, rep):
    for n, raw, problem in read_events(folder):
        rep.events_read += 1
        if raw is not None:
            try:
                alarm = parse_event(raw).alarm_id
                before = conn.execute("SELECT 1 FROM visit WHERE serial = ? AND alarm_id = ?",
                                      (serial, alarm)).fetchone()
                store.store_event(conn, serial, raw, replace=False)
                rep.visits_added += before is None
                continue
            except ValueError as e:
                problem = str(e)
        rep.problems.append(f"events.jsonl line {n}: {problem}")


def _settled(conn, data_dir, serial, alarm, name):
    """'expired' for a deleted photo, 'present' for one already saved on disk, else None."""
    row = conn.execute("SELECT status, deleted_at FROM photo WHERE serial = ? AND alarm_id = ? "
                       "AND filename = ?", (serial, alarm, name)).fetchone()
    if row is None:
        return None
    if row["deleted_at"] is not None:
        return "expired"
    pid = make_public_id(serial)
    if row["status"] == "saved" and any(
            files.photo_path(data_dir, pid, alarm, name, k).is_file() for k in (True, False)):
        return "present"
    return None


def _import_photo(conn, data_dir, serial, alarm, path, rep, min_free_bytes) -> bool:
    """Returns False when the free-space limit stops the import."""
    name = path.name
    if not valid_photo_name(name):
        rep.problems.append(f"alarm {alarm}: photo has an invalid file name")
        return True
    state = _settled(conn, data_dir, serial, alarm, name)
    if state:
        rep.photos_expired += state == "expired"
        rep.photos_present += state == "present"
        return True
    if files.free_space(data_dir) < min_free_bytes:
        rep.out_of_space = True
        return False
    try:
        saved = store.save_photo(conn, data_dir, serial, alarm, name, path.read_bytes())
    except (files.CorruptImage, ValueError, OSError) as e:
        rep.problems.append(f"alarm {alarm}: photo {name} not imported: {e}")
        return True
    if saved is None:
        rep.photos_expired += 1
    else:
        rep.photos_added += 1
    return True


def import_folder(conn, data_dir, folder, serial, min_free_bytes=0) -> Report:
    rep = Report()
    _import_events(conn, folder, serial, rep)
    files.ensure_dirs(data_dir)
    root = Path(folder) / "photos"
    for adir in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
        alarm = adir.name
        if not valid_alarm_id(alarm) or not conn.execute(
                "SELECT 1 FROM visit WHERE serial = ? AND alarm_id = ?", (serial, alarm)).fetchone():
            continue
        for path in sorted(p for p in adir.iterdir() if p.is_file()):
            if not _import_photo(conn, data_dir, serial, alarm, path, rep, min_free_bytes):
                return rep
    return rep
