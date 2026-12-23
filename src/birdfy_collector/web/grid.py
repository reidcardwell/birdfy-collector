"""The grid at `/`: visits with their photos, filtered, sorted and paged."""

import json
import math
import re
from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from .. import keep, redact, status
from ..ai import service as ai
from ..history import EFFECTIVE, sexed_species

PAGE_SIZE = 60
NOT_IDENTIFIED = "_none"
NOT_A_BIRD = "_notbird"
SORTS = {"new": "Newest first", "expiring": "Expiring first"}
SEXES = {"": "Male and female", "male": "Male", "female": "Female"}
KEPT = {"": "Kept and unmarked", "kept": "Kept", "unmarked": "Unmarked"}
_ID = re.compile(r"[A-Za-z0-9]{1,32}")


def local_date(value, tz):
    """A YYYY-MM-DD date, or None for anything else."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def day_start(day, tz) -> int:
    return int(datetime.combine(day, time.min, tzinfo=tz).timestamp())


def parse_filters(query, feeder_ids, tz) -> dict:
    """The filters in the query string. A value that is not valid is treated as not given."""
    feeder = query.get("feeder", "")
    species = query.get("species", "")[:100]
    page = query.get("page", "")
    return {
        "feeder": feeder if _ID.fullmatch(feeder) and feeder in feeder_ids else "",
        "species": species,
        "sex": query["sex"] if query.get("sex") in SEXES else "",
        "start": local_date(query.get("from"), tz),
        "end": local_date(query.get("to"), tz),
        "kept": query["kept"] if query.get("kept") in KEPT else "",
        "sort": query["sort"] if query.get("sort") in SORTS else "new",
        "page": int(page) if page.isdigit() and 0 < int(page) < 10**6 else 1,
    }


def query_string(flt, **over) -> str:
    flt = {**flt, **over}
    pairs = [("feeder", flt["feeder"]), ("species", flt["species"]),
             ("sex", flt["sex"]),
             ("from", flt["start"] and flt["start"].isoformat()),
             ("to", flt["end"] and flt["end"].isoformat()), ("kept", flt["kept"]),
             ("sort", flt["sort"] if flt["sort"] != "new" else ""),
             ("page", flt["page"] if flt["page"] > 1 else "")]
    return urlencode([(k, v) for k, v in pairs if v])


def species_label(pairs, counted) -> str:
    if not counted:
        return "Not a bird"
    return ", ".join(f"{sp} ({sex})" if sex else sp for sp, sex in pairs) or "Not identified"


def photo_label(row, keep_days, now) -> str:
    """The tag on one photo: days left, Kept or Unmarked."""
    expires = keep.expires_at(row["ts_utc"], row, keep_days)
    if expires is not None:
        return days_left_label(math.ceil((expires - now) / keep.DAY))
    return "Kept" if row["kept"] else "Unmarked"


def days_left_label(days) -> str:
    return "Expires today" if days <= 0 else f"{days} day{'s' * (days != 1)} left"


def _effective(rows, verdict):
    """Mirrors store.effective_species: the user's answer when there is one."""
    if verdict == "not_bird":
        return []
    for source in ("user", "birdfy"):
        chosen = sorted((sp, sex) for src, sp, sex in rows if src == source)
        if chosen:
            return chosen
    return []


def _matches(flt, pairs, counted, sexed) -> bool:
    """Whether a visit passes the species and sex filters. The sex is that of the species asked
    for. A species whose sexes are not told apart passes for either; so does any visit with no
    species to have a sex, when those are asked for."""
    species, sex = flt["species"], flt["sex"]
    if species == NOT_A_BIRD:
        return not counted
    if species == NOT_IDENTIFIED:
        return counted and not pairs
    if not species and not sex:
        return True
    return any(species in ("", sp) and (sex in ("", s) or sp not in sexed) for sp, s in pairs)


def _unsexed(flt, pairs, sexed) -> str:
    """The species that let a visit through the sex filter only because their sexes are not
    told apart; empty when a bird of the sex asked for is there."""
    asked = [(sp, s) for sp, s in pairs if flt["species"] in ("", sp)]
    if not flt["sex"] or any(s == flt["sex"] for _, s in asked):
        return ""
    return ", ".join(sp for sp, _ in asked if sp not in sexed)


def sex_notice(flt, sexed) -> str:
    """Why the sex filter leaves everything in for the species chosen, if it does."""
    species = flt["species"]
    if not flt["sex"] or not species or species in sexed:
        return ""
    if species in (NOT_A_BIRD, NOT_IDENTIFIED):
        return "Male/Female does not apply to these visits, so all of them are shown."
    return f"Male and female are not told apart for {species}, so all its visits are shown."


def species_options(db) -> list:
    return [r[0] for r in db.execute(
        "SELECT DISTINCT s.species FROM visit_species s JOIN visit v USING (serial, alarm_id) "
        f"WHERE {EFFECTIVE} AND COALESCE(v.verdict, '') <> 'not_bird' AND EXISTS (SELECT 1 FROM photo p WHERE "
        "p.serial = v.serial AND p.alarm_id = v.alarm_id AND p.status = 'saved' "
        "AND p.deleted_at IS NULL) ORDER BY s.species")]


ANSWER_CHUNK = 400


def _answers(db, keys) -> dict:
    """The species rows of just these visits."""
    answers: dict = {}
    keys = list(keys)
    for i in range(0, len(keys), ANSWER_CHUNK):
        chunk = keys[i:i + ANSWER_CHUNK]
        marks = ",".join(["(?, ?)"] * len(chunk))
        for r in db.execute(
            "SELECT serial, alarm_id, source, species, sex FROM visit_species "
            f"WHERE (serial, alarm_id) IN (VALUES {marks})", [x for k in chunk for x in k]
        ):
            answers.setdefault((r[0], r[1]), []).append((r[2], r[3], r[4]))
    return answers


def _counted(first) -> bool:
    return first["verdict"] == "species" or (first["verdict"] is None and bool(first["is_bird"]))


def find_visits(db, flt, tz, keep_days, now, sexed) -> tuple:
    """The visits with a photo that passes the filters, in the order asked for: how many
    there are, how many pages, and the visits of the requested page (clamping flt["page"])."""
    where, args = ["p.status = 'saved'", "p.deleted_at IS NULL"], []
    if flt["feeder"]:
        where.append("f.public_id = ?")
        args.append(flt["feeder"])
    if flt["start"]:
        where.append("v.ts_utc >= ?")
        args.append(day_start(flt["start"], tz))
    if flt["end"]:
        where.append("v.ts_utc < ?")
        args.append(day_start(flt["end"] + timedelta(days=1), tz))
    if flt["kept"]:
        where.append("p.kept = ?")
        args.append(int(flt["kept"] == "kept"))
    rows = db.execute(
        "SELECT p.id, p.status, p.kept, p.unkept_at, p.deleted_at, v.serial, v.alarm_id, "
        "v.ts_utc, v.verdict, v.is_bird, f.public_id, f.name FROM photo p "
        "JOIN visit v USING (serial, alarm_id) JOIN feeder f ON f.serial = v.serial "
        "WHERE " + " AND ".join(where) + " ORDER BY v.ts_utc DESC, p.shot_ts, p.id", args
    ).fetchall()
    grouped: dict = {}
    for r in rows:
        grouped.setdefault((r["serial"], r["alarm_id"]), []).append(r)
    if flt["species"] or flt["sex"]:  # only these filters need every visit's answers
        everyone = _answers(db, grouped)
        grouped = {k: g for k, g in grouped.items() if _matches(
            flt, _effective(everyone.get(k, []), g[0]["verdict"]), _counted(g[0]), sexed)}

    def expires(group):
        found = [e for r in group if (e := keep.expires_at(r["ts_utc"], r, keep_days)) is not None]
        return min(found) if found else None

    keys = list(grouped)
    if flt["sort"] == "expiring":
        soonest = {k: expires(g) for k, g in grouped.items()}
        keys.sort(key=lambda k: (soonest[k] is None, soonest[k] or 0))
    pages = max(1, math.ceil(len(keys) / PAGE_SIZE))
    flt["page"] = min(flt["page"], pages)
    shown = keys[(flt["page"] - 1) * PAGE_SIZE:flt["page"] * PAGE_SIZE]
    answers = _answers(db, shown)  # the rest of the history is never read for species
    visits = []
    for key in shown:
        group = grouped[key]
        r = group[0]
        given = answers.get(key, [])
        pairs = _effective(given, r["verdict"])
        counted = _counted(r)
        first = sorted((sp, sex) for src, sp, sex in given if src == "birdfy")
        visits.append({
            "key": key, "id": r["id"], "corrected": r["verdict"] is not None,
            "original": species_label(first, bool(r["is_bird"])), "ts": r["ts_utc"],
            "feeder": r["name"] or r["public_id"], "pairs": pairs, "counted": counted,
            "expires": expires(group), "species": species_label(pairs, counted),
            "unsexed": _unsexed(flt, pairs, sexed),
            "photos": [{"id": p["id"], "kept": bool(p["kept"]),
                        "label": photo_label(p, keep_days, now)} for p in group],
            "when": datetime.fromtimestamp(r["ts_utc"], tz).strftime("%Y-%m-%d %H:%M")})
    return len(keys), pages, visits


def ai_card(db, v) -> dict:
    """What the page says about AI for one visit: a waiting or failed check, and the newest
    finished suggestion with who made it."""
    check, done = ai.latest(db, v["key"])
    failed = check is not None and check["status"] == "failed"
    card = {"busy": bool(check and check["status"] in ("queued", "running")),
            "failed": (check["error"] or "no reason was given") if failed else None,
            "suggestion": None}
    if done is not None:
        data = json.loads(done["result_json"])
        pairs = sorted({(b["species"], "" if b["sex"] == "unknown" else b["sex"])
                        for b in data["birds"]})
        card["suggestion"] = {
            "check": done["id"], "provider": done["provider"], "model": done["model"],
            "label": species_label(pairs, not data["no_bird"]),
            "birds": [{**b, "percent": round(b["confidence"] * 100)} for b in data["birds"]],
            "accepted": v["corrected"] and v["counted"] == (not data["no_bird"])
            and (data["no_bird"] or v["pairs"] == pairs)}
    return card


def build(service, query) -> dict:
    """Everything the grid template shows."""
    db, s, tz = service.db, service.settings, service.tz
    feeders = [{"public_id": r[0], "label": r[1] or r[0]} for r in db.execute(
        "SELECT public_id, name FROM feeder ORDER BY name, public_id")]
    flt = parse_filters(query, {f["public_id"] for f in feeders}, tz)
    now = int(service.clock())
    sexed = sexed_species(db) if flt["sex"] else set()
    total, pages, shown = find_visits(db, flt, tz, s.keep_unmarked_days, now, sexed)
    ai_on = ai.help_on(service)
    for v in shown:
        v["ai"] = ai_card(db, v) if ai_on else None
    st = status.get_status(db, s.collection_interval)
    last = (datetime.fromtimestamp(st.last_success, tz).strftime("%Y-%m-%d %H:%M")
            if st.last_success else None)
    filtered = any(flt[k] for k in ("feeder", "species", "sex", "start", "end", "kept"))
    return {
        "flt": flt, "feeders": feeders, "species_options": species_options(db), "kept_options": KEPT,
        "sex_options": SEXES, "sex_notice": sex_notice(flt, sexed),
        "sort_options": SORTS, "not_identified": NOT_IDENTIFIED, "not_a_bird": NOT_A_BIRD,
        "visits": shown, "ai_on": ai_on,
        "total": total, "pages": pages, "filtered": filtered,
        "any_photos": bool(db.execute(
            "SELECT 1 FROM photo WHERE status = 'saved' AND deleted_at IS NULL LIMIT 1"
        ).fetchone()),
        "error": None if st.last_error == "none" else redact.redact(st.last_error),
        "unreadable": st.unreadable, "last_collection": last,
        "prev_query": query_string(flt, page=flt["page"] - 1),
        "next_query": query_string(flt, page=flt["page"] + 1),
    }
