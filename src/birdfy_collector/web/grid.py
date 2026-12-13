"""The grid at `/`: visits with their photos, filtered, sorted and paged."""

import json
import math
import re
from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from .. import keep, redact, status
from ..ai import service as ai

PAGE_SIZE = 60
NOT_IDENTIFIED = "_none"
NOT_A_BIRD = "_notbird"
SORTS = {"new": "Newest first", "expiring": "Expiring first"}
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
        "start": local_date(query.get("from"), tz),
        "end": local_date(query.get("to"), tz),
        "kept": query["kept"] if query.get("kept") in KEPT else "",
        "sort": query["sort"] if query.get("sort") in SORTS else "new",
        "page": int(page) if page.isdigit() and 0 < int(page) < 10**6 else 1,
    }


def query_string(flt, **over) -> str:
    flt = {**flt, **over}
    pairs = [("feeder", flt["feeder"]), ("species", flt["species"]),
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


def _matches(species, pairs, counted) -> bool:
    if not species:
        return True
    if species == NOT_A_BIRD:
        return not counted
    if species == NOT_IDENTIFIED:
        return counted and not pairs
    return any(sp == species for sp, _ in pairs)


def species_options(db) -> list:
    return [r[0] for r in db.execute(
        "SELECT DISTINCT vs.species FROM visit_species vs JOIN visit v USING (serial, alarm_id) "
        "WHERE (vs.source = 'user' OR NOT EXISTS (SELECT 1 FROM visit_species u WHERE "
        "u.serial = vs.serial AND u.alarm_id = vs.alarm_id AND u.source = 'user')) "
        "AND COALESCE(v.verdict, '') <> 'not_bird' AND EXISTS (SELECT 1 FROM photo p WHERE "
        "p.serial = v.serial AND p.alarm_id = v.alarm_id AND p.status = 'saved' "
        "AND p.deleted_at IS NULL) ORDER BY vs.species")]


def find_visits(db, flt, tz, keep_days, now) -> list:
    """Every visit with a photo that passes the filters, in the order asked for."""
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
    answers: dict = {}
    for r in db.execute("SELECT serial, alarm_id, source, species, sex FROM visit_species"):
        answers.setdefault((r[0], r[1]), []).append((r[2], r[3], r[4]))
    visits: dict = {}
    for r in rows:
        key = (r["serial"], r["alarm_id"])
        if key not in visits:
            pairs = _effective(answers.get(key, []), r["verdict"])
            counted = r["verdict"] == "species" or (r["verdict"] is None and bool(r["is_bird"]))
            first = sorted((sp, sex) for src, sp, sex in answers.get(key, []) if src == "birdfy")
            visits[key] = {"key": key, "id": r["id"], "corrected": r["verdict"] is not None,
                           "original": species_label(first, bool(r["is_bird"])),
                           "ts": r["ts_utc"], "feeder": r["name"] or r["public_id"], "photos": [],
                           "pairs": pairs, "counted": counted, "expires": None,
                           "when": datetime.fromtimestamp(r["ts_utc"], tz).strftime("%Y-%m-%d %H:%M")}
        expires = keep.expires_at(r["ts_utc"], r, keep_days)
        if expires is not None:
            v = visits[key]
            v["expires"] = expires if v["expires"] is None else min(v["expires"], expires)
        visits[key]["photos"].append({"id": r["id"], "kept": bool(r["kept"]),
                                      "label": photo_label(r, keep_days, now)})
    found = [v for v in visits.values() if _matches(flt["species"], v["pairs"], v["counted"])]
    if flt["sort"] == "expiring":
        found.sort(key=lambda v: (v["expires"] is None, v["expires"] or 0))
    for v in found:
        v["species"] = species_label(v["pairs"], v["counted"])
    return found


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
    found = find_visits(db, flt, tz, s.keep_unmarked_days, now)
    pages = max(1, math.ceil(len(found) / PAGE_SIZE))
    flt["page"] = min(flt["page"], pages)
    shown = found[(flt["page"] - 1) * PAGE_SIZE:flt["page"] * PAGE_SIZE]
    ai_on = ai.help_on(service)
    for v in shown:
        v["ai"] = ai_card(db, v) if ai_on else None
    st = status.get_status(db, s.collection_interval)
    last = (datetime.fromtimestamp(st.last_success, tz).strftime("%Y-%m-%d %H:%M")
            if st.last_success else None)
    filtered = bool(flt["feeder"] or flt["species"] or flt["start"] or flt["end"] or flt["kept"])
    return {
        "flt": flt, "feeders": feeders, "species_options": species_options(db), "kept_options": KEPT,
        "sort_options": SORTS, "not_identified": NOT_IDENTIFIED, "not_a_bird": NOT_A_BIRD,
        "visits": shown, "ai_on": ai_on,
        "total": len(found), "pages": pages, "filtered": filtered,
        "any_photos": bool(db.execute(
            "SELECT 1 FROM photo WHERE status = 'saved' AND deleted_at IS NULL LIMIT 1"
        ).fetchone()),
        "error": None if st.last_error == "none" else redact.redact(st.last_error),
        "last_collection": last,
        "prev_query": query_string(flt, page=flt["page"] - 1),
        "next_query": query_string(flt, page=flt["page"] + 1),
    }
