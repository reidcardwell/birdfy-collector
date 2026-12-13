"""AI help: the two switches, the queue of checks and what a check does.

Both switches live in the setting table and are off when absent. They are read each time
they matter, and again just before every provider call, so a change needs no restart. With no
valid provider both count as off and the reason is available. A suggestion is only stored;
nothing here changes a visit.
"""

import asyncio
import json
import logging
import time
from collections import Counter
from datetime import datetime, timedelta
from datetime import time as day_time
from pathlib import Path

from .. import files, redact, status
from ..db import tx
from . import answer, base

log = logging.getLogger(__name__)

HELP, AUTOMATIC = "ai_help", "ai_automatic"
SWITCHES = (HELP, AUTOMATIC)
FEW_VISITS = 5  # a species with fewer visits than this is worth a second look
MAX_ERROR = 200
SAMPLE = Path(base.__file__).with_name("sample.jpg")


# --- the switches ---------------------------------------------------------------------


def switch(db, key) -> bool:
    """The stored switch alone; off when absent."""
    row = db.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return bool(row) and row[0] == "1"


def provider_for(service):
    """(provider, None) or (None, the reason there is none). Read fresh each time."""
    try:
        return base.get_provider(service.settings)
    except Exception as err:  # noqa: BLE001 - a provider that cannot be built is just unusable
        return None, f"the AI provider could not be set up ({type(err).__name__})"


def help_on(service) -> bool:
    return switch(service.db, HELP) and provider_for(service)[0] is not None


def automatic_on(service) -> bool:
    """Automatic checks need both switches and a valid provider."""
    return switch(service.db, AUTOMATIC) and help_on(service)


def reason(service) -> str | None:
    """Why AI cannot be used, or None when there is a valid provider."""
    return provider_for(service)[1]


def set_switch(service, key, on: bool) -> None:
    """Store a switch. Turning one off cancels the checks it would have run."""
    if key not in SWITCHES:
        raise ValueError("unknown switch")
    with tx(service.db):
        service.db.execute(
            "INSERT INTO setting (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, "1" if on else "0"))
    if not on:
        cancel_queued(service, auto_only=key == AUTOMATIC)


def cancel_queued(service, auto_only=False) -> int:
    """Remove queued checks. They never ran, so nothing was sent and nothing is counted."""
    where = " AND trigger = 'auto'" if auto_only else ""
    with tx(service.db):
        return service.db.execute(f"DELETE FROM ai_check WHERE status = 'queued'{where}").rowcount


# --- queueing -------------------------------------------------------------------------


def _now(service) -> int:
    return int(service.clock())


def day_bounds(service) -> tuple[int, int]:
    """The start of the local day and of the next one, as timestamps."""
    day = datetime.fromtimestamp(_now(service), service.tz).date()

    def at(d):
        return int(datetime.combine(d, day_time.min, tzinfo=service.tz).timestamp())

    return at(day), at(day + timedelta(days=1))


def auto_used_today(service) -> int:
    start, end = day_bounds(service)
    return service.db.execute(
        "SELECT COUNT(*) FROM ai_check WHERE trigger = 'auto' AND created_at >= ? "
        "AND created_at < ?", (start, end)).fetchone()[0]


def has_photos(db, visit) -> bool:
    return db.execute("SELECT 1 FROM photo WHERE serial = ? AND alarm_id = ? AND status = 'saved' "
                      "AND deleted_at IS NULL LIMIT 1", visit).fetchone() is not None


def active_check(db, visit):
    return db.execute("SELECT id FROM ai_check WHERE serial = ? AND alarm_id = ? "
                      "AND status IN ('queued', 'running')", visit).fetchone()


def queue_asked(service, visit) -> int | None:
    """Queue a check the user asked for. Returns its id, or None when AI is off, the visit has no
    saved photos or it already has a check waiting. Asked checks are not limited."""
    if not help_on(service) or not has_photos(service.db, visit) or active_check(service.db, visit):
        return None
    with tx(service.db):
        return service.db.execute(
            "INSERT INTO ai_check (serial, alarm_id, trigger, status, created_at) "
            "VALUES (?, ?, 'asked', 'queued', ?)", (*visit, _now(service))).lastrowid


def candidates(db) -> list:
    """Visits worth an automatic check, newest first: counted bird visits without a correction
    that are not identified or have a species with fewer than 5 visits, that have saved photos
    and have never had an automatic check."""
    answers: dict = {}
    for r in db.execute("SELECT serial, alarm_id, source, species FROM visit_species"):
        answers.setdefault((r[0], r[1]), {}).setdefault(r[2], set()).add(r[3])
    rows = db.execute("SELECT serial, alarm_id, verdict, is_bird FROM visit "
                      "ORDER BY ts_utc DESC, alarm_id DESC").fetchall()
    seen, counted = {}, Counter()
    for r in rows:
        if r["verdict"] == "not_bird" or (r["verdict"] is None and not r["is_bird"]):
            continue
        key = (r["serial"], r["alarm_id"])
        by = answers.get(key, {})
        seen[key] = by.get("user") or by.get("birdfy") or set()
        counted.update(seen[key])
    done = {(r[0], r[1]) for r in db.execute(
        "SELECT serial, alarm_id FROM ai_check WHERE trigger = 'auto'")}
    out = []
    for r in rows:
        key = (r["serial"], r["alarm_id"])
        if r["verdict"] is not None or key not in seen or key in done:
            continue
        names = seen[key]
        if (not names or any(counted[n] < FEW_VISITS for n in names)) and has_photos(db, key):
            out.append(key)
    return out


def queue_auto(service) -> int:
    """Queue automatic checks. Only with both switches on and a valid provider, only once the
    backfill is complete, and no more than the daily limit counts from the database."""
    if not automatic_on(service) or not status.backfill_complete(service.db):
        return 0
    room = service.settings.ai_daily_limit - auto_used_today(service)
    if room <= 0:
        return 0
    added = 0
    with tx(service.db):
        for visit in candidates(service.db)[:room]:
            added += service.db.execute(
                "INSERT OR IGNORE INTO ai_check (serial, alarm_id, trigger, status, created_at) "
                "VALUES (?, ?, 'auto', 'queued', ?)", (*visit, _now(service))).rowcount
    return added


# --- running a check ------------------------------------------------------------------


def recover(service) -> int:
    """A check left running by a restart failed. It is not tried again by itself."""
    with tx(service.db):
        return service.db.execute(
            "UPDATE ai_check SET status = 'failed', error = 'interrupted by a restart', "
            "finished_at = ? WHERE status = 'running'", (_now(service),)).rowcount


def _short(text) -> str:
    return redact.redact(" ".join(str(text).split()))[:MAX_ERROR]


def _finish(service, check_id, state, result=None, error=None) -> None:
    with tx(service.db):
        service.db.execute(
            "UPDATE ai_check SET status = ?, result_json = ?, error = ?, finished_at = ? "
            "WHERE id = ?", (state, result, error, _now(service), check_id))


def cancel_one(service, cid) -> None:
    with tx(service.db):
        service.db.execute("DELETE FROM ai_check WHERE id = ? AND status IN ('queued', 'running')",
                           (cid,))


def _visit_photos(service, visit) -> list:
    return service.db.execute(
        "SELECT p.filename, p.kept, p.alarm_id, f.public_id FROM photo p JOIN feeder f "
        "USING (serial) WHERE p.serial = ? AND p.alarm_id = ? AND p.status = 'saved' "
        "AND p.deleted_at IS NULL ORDER BY COALESCE(p.shot_ts, 0), p.id LIMIT ?",
        (*visit, base.MAX_PHOTOS)).fetchall()


def _read(data_dir, rows) -> list[bytes]:
    out = []
    for r in rows:
        for kept in (bool(r["kept"]), not r["kept"]):
            try:
                path = files.photo_path(data_dir, r["public_id"], r["alarm_id"], r["filename"],
                                        kept)
                if path.is_file():
                    out.append(path.read_bytes())
                    break
            except (ValueError, OSError):
                continue
    if not out:
        raise base.ProviderError("there are no saved photos to send")
    return out


def _allowed(service, trigger) -> bool:
    return automatic_on(service) if trigger == "auto" else help_on(service)


async def run_next(service) -> bool:
    """Run the oldest queued check (asked ones first). Returns False when none was waiting.
    Whatever goes wrong is stored on the check; nothing is raised."""
    row = service.db.execute(
        "SELECT * FROM ai_check WHERE status = 'queued' "
        "ORDER BY (trigger = 'asked') DESC, id LIMIT 1").fetchone()
    if row is None:
        return False
    cid, visit = row["id"], (row["serial"], row["alarm_id"])
    try:
        provider, _ = provider_for(service)
        if provider is None or not _allowed(service, row["trigger"]):
            cancel_one(service, cid)
            return True
        with tx(service.db):
            service.db.execute("UPDATE ai_check SET status = 'running', provider = ?, model = ? "
                               "WHERE id = ?", (provider.name, provider.model, cid))
        photos = await asyncio.to_thread(_read, service.settings.data_dir,
                                         _visit_photos(service, visit))
        if not _allowed(service, row["trigger"]):  # read again, right before the call
            cancel_one(service, cid)
            return True
        checked = answer.check_answer(await provider.ask(photos, answer.PROMPT))
        _finish(service, cid, "done", result=json.dumps(checked))
    except asyncio.CancelledError:
        raise
    except base.ProviderError as err:
        _finish(service, cid, "failed", error=_short(err))
    except Exception as err:
        log.exception("AI check %s failed", cid)
        _finish(service, cid, "failed", error=f"internal error: {type(err).__name__}")
    return True


async def test_provider(service) -> tuple[bool, str]:
    """Send the bundled sample, which is not a photo of the user's. Returns (worked, message)."""
    provider, why = provider_for(service)
    if provider is None:
        return False, f"AI is not usable: {why}"
    started = time.monotonic()
    try:
        data = await asyncio.to_thread(SAMPLE.read_bytes)
        answer.check_answer(await provider.ask([data], answer.PROMPT))
    except base.ProviderError as err:
        return False, f"The test failed: {_short(err)}"
    except Exception as err:  # noqa: BLE001
        return False, f"The test failed: internal error: {type(err).__name__}"
    return True, f"The test worked in {time.monotonic() - started:.1f} seconds."


def destination(service) -> str:
    """Where photos are sent, in words. Never includes a key."""
    s = service.settings
    if s.ai_provider == "openai-compatible":
        return redact.redact(f"{s.ai_url} (model {s.ai_model})")
    if s.ai_provider == "anthropic":
        return f"the Anthropic API (model {s.ai_model})"
    if s.ai_provider == "claude-cli":
        return f"Anthropic, through the Claude Code login on this machine (model {s.ai_model})"
    return "nowhere: no provider is set up"


def latest(db, visit):
    """(the newest check of a visit, the newest finished one); either may be None."""
    rows = db.execute("SELECT * FROM ai_check WHERE serial = ? AND alarm_id = ? ORDER BY id DESC",
                      visit).fetchall()
    return (rows[0] if rows else None), next((r for r in rows if r["status"] == "done" and r["result_json"]), None)
