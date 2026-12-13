"""Everything the page can change: Keep, corrections and the safety-stop button.

Each route takes a JSON body and answers JSON with a `message` for the page to show. Writes are
checked for origin or token by web/access.py before they get here.
"""

import json

from aiohttp import web

from .. import keep, maintain, status, store
from ..db import tx as db_tx
from ..service import MAINTAIN_JOB
from . import grid, panels

MAX_SELECTION = 500
MAX_SPECIES = 10
MAX_NAME = 80
SEXES = ("", "male", "female")
ID_DIGITS = 18


def reply(message, status_code=200, **extra):
    return web.json_response({"message": message, **extra}, status=status_code)


class Refused(Exception):
    def __init__(self, message, status_code=400):
        self.message, self.status_code = message, status_code


async def body(request) -> dict:
    try:
        data = json.loads(await request.text())
    except ValueError:
        raise Refused("The request was not valid JSON.") from None
    if not isinstance(data, dict):
        raise Refused("The request must be a JSON object.")
    return data


def photo_id(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 10**ID_DIGITS:
        raise Refused("A photo id is not valid.")
    return value


def known(db, ids) -> None:
    """Unknown ids are 404 and nothing changes."""
    found = {r[0] for r in db.execute(
        f"SELECT id FROM photo WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else set()
    if len(found) != len(set(ids)):
        raise Refused("A photo was not found.", 404)


def visit_of(db, pid):
    row = db.execute("SELECT serial, alarm_id FROM photo WHERE id = ?", (photo_id(pid),)).fetchone()
    if row is None:
        raise Refused("That visit was not found.", 404)
    return row["serial"], row["alarm_id"]


def states(service, ids) -> dict:
    """What each photo's tag and Keep button should now say."""
    out = {}
    s = service.settings
    for pid in ids:
        row = service.db.execute(keep.ROWS + "WHERE p.id = ?", (pid,)).fetchone()
        if row["deleted_at"] is not None:
            out[pid] = {"kept": False, "label": "Expired", "expired": True}
        else:
            out[pid] = {"kept": bool(row["kept"]), "expired": False,
                        "label": grid.photo_label(row, s.keep_unmarked_days, service.clock())}
    return out


def plural(n, word):
    return f"{n} {word}{'s' * (n != 1)}"


async def keep_route(request):
    service = request.app["service"]
    data = await body(request)
    want = data.get("keep", True)
    if not isinstance(want, bool):
        raise Refused("keep must be true or false.")
    db, data_dir = service.db, service.settings.data_dir
    if "visit" in data:
        visit = visit_of(db, data["visit"])
        ids = [r[0] for r in db.execute(
            "SELECT id FROM photo WHERE serial = ? AND alarm_id = ?", visit)]
    else:
        ids = data.get("photos")
        if not isinstance(ids, list) or not ids:
            raise Refused("Choose at least one photo.")
        if len(ids) > MAX_SELECTION:
            raise Refused(f"Choose at most {MAX_SELECTION} photos at a time.")
        ids = [photo_id(i) for i in ids]
        known(db, ids)
        visit = None
    if want:
        result = (keep.keep_visit(db, data_dir, *visit) if visit
                  else keep.keep_photos(db, data_dir, ids))
        done, refused = result.kept, result.refused
    else:
        done = (keep.unkeep_visit(db, data_dir, *visit, now=int(service.clock())) if visit
                else keep.unkeep_photos(db, data_dir, ids, now=int(service.clock())))
        refused = [pid for pid in dict.fromkeys(ids) if pid not in done and db.execute(
            "SELECT deleted_at IS NOT NULL FROM photo WHERE id = ?", (pid,)).fetchone()[0]]
    if done:
        service.publish("kept")
    text = (f"Kept {plural(len(done), 'photo')}." if want
            else f"Removed Keep from {plural(len(done), 'photo')}.")
    if refused:
        text += (f" {plural(len(refused), 'photo')} could not be changed because "
                 f"{'it' if len(refused) == 1 else 'they'} had already expired.")
    return reply(text, kept=done, refused=refused, photos=states(service, done + refused))


def species_list(value) -> list:
    if not isinstance(value, list) or not value:
        raise Refused("Choose or type at least one species.")
    if len(value) > MAX_SPECIES:
        raise Refused(f"Give at most {MAX_SPECIES} species.")
    pairs = []
    for item in value:
        name = item.get("species") if isinstance(item, dict) else None
        sex = item.get("sex", "") if isinstance(item, dict) else None
        if not isinstance(name, str) or not isinstance(sex, str) or sex not in SEXES:
            raise Refused("Each species needs a name and a sex of male, female or none.")
        name = " ".join(name.split())
        if not 1 <= len(name) <= MAX_NAME:
            raise Refused(f"A species name must be 1 to {MAX_NAME} characters.")
        if not name.isprintable():
            raise Refused("A species name cannot contain control characters.")
        pairs.append((name, sex))
    return pairs


async def correct_route(request):
    service = request.app["service"]
    data = await body(request)
    visit = visit_of(service.db, data.get("visit"))
    mode = data.get("mode")
    if mode == "species":
        store.set_species(service.db, visit, species_list(data.get("species")))
        text = "Correction saved."
    elif mode == "not_bird":
        store.set_not_bird(service.db, visit)
        text = "Marked as not a bird."
    elif mode == "birdfy":
        store.clear_correction(service.db, visit)
        text = "Back to Birdfy's answer."
    else:
        raise Refused("mode must be species, not_bird or birdfy.")
    service.publish("corrected")
    return corrected_reply(service, visit, text)


def corrected_reply(service, visit, text):
    """The answer to a change of a visit's species: what the page should now show."""
    shown = grid.species_label(store.effective_species(service.db, visit),
                               store.is_counted(service.db, visit))
    corrected = service.db.execute(
        "SELECT verdict IS NOT NULL FROM visit WHERE serial = ? AND alarm_id = ?", visit
    ).fetchone()[0]
    birdfy = sorted((r[0], r[1]) for r in service.db.execute(
        "SELECT species, sex FROM visit_species WHERE serial = ? AND alarm_id = ? "
        "AND source = 'birdfy'", visit))
    original = grid.species_label(birdfy, bool(service.db.execute(
        "SELECT is_bird FROM visit WHERE serial = ? AND alarm_id = ?", visit).fetchone()[0]))
    return reply(text, species=shown, corrected=bool(corrected),
                 original=original if corrected else None)


async def delete_expired_route(request):
    """Only while the safety stop is active, and only for the number the page showed."""
    service = request.app["service"]
    data = await body(request)
    count = data.get("count")
    if isinstance(count, bool) or not isinstance(count, int):
        raise Refused("The number of photos is missing.")
    if status.safety_stop(service.db) is None:
        raise Refused("The safety stop is not active, so nothing was deleted.", 409)
    now = int(service.clock())
    current = panels.expired_count(service, now)
    if count != current:
        raise Refused(f"The number of expired photos is now {current}, not {count}. "
                      "Nothing was deleted. Reload the page and check it again.", 409)
    result = maintain.delete_expired(service.db, service.settings.data_dir,
                                     service.settings.keep_unmarked_days, now=now, force=True)
    # A finished maintain run replaces the stop as the last error. It keeps the previous
    # run's start time so the nightly run is not treated as already done.
    with db_tx(service.db):
        service.db.execute(
            "INSERT INTO run (job, started, finished, error) VALUES (?, "
            "(SELECT started FROM run WHERE job = ? ORDER BY id DESC LIMIT 1), ?, ?)",
            (MAINTAIN_JOB, MAINTAIN_JOB, now, "; ".join(result.errors) or None),
        )
    service.publish("maintained")
    text = f"Deleted {plural(result.deleted, 'expired photo')}."
    if result.errors:
        text += " " + " ".join(result.errors)
    return reply(text, deleted=result.deleted)


@web.middleware
async def errors(request, handler):
    try:
        return await handler(request)
    except Refused as e:
        return reply(e.message, e.status_code)


def add_routes(app) -> None:
    app.middlewares.append(errors)
    app.router.add_post("/actions/keep", keep_route)
    app.router.add_post("/actions/correct", correct_route)
    app.router.add_post("/actions/delete-expired", delete_expired_route)
