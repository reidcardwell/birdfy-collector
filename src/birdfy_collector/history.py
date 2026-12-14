"""The visit history of one feeder: totals, days, hours of the day, a typical day and species.

Only counted bird visits are used (the user's verdict wins over Birdfy's) and species are the
effective ones: the user's answer when there is one, otherwise Birdfy's. Days and hours follow
the configured time zone.
"""

from datetime import datetime, timedelta

from .keep_requests import COUNTED

DAYS = 90
TYPICAL_DAYS = 30
NOT_IDENTIFIED = "Not identified"


def _entry(name) -> dict:
    return {"species": name, "total": 0, "male": 0, "female": 0,
            "first_seen": None, "last_seen": None}


def feeder_history(db, serial, tz, now) -> dict:
    """total, days (the last 90 local days, oldest first, zeros filled), hours (24 numbers,
    all time), hours_typical (24 numbers: visits per day in that hour, over the last 30 whole
    local days or since the first visit when that is later; today is left out because it is
    not over) and species (one entry per species, then "Not identified")."""
    today = datetime.fromtimestamp(now, tz).date()
    days = {(today - timedelta(days=n)).isoformat(): 0 for n in range(DAYS - 1, -1, -1)}
    hours = [0] * 24
    recent = [0] * 24
    first = None
    chosen: dict[str, dict[str, list]] = {}
    for r in db.execute(
        "SELECT v.alarm_id, s.source, s.species, s.sex FROM visit v JOIN visit_species s "
        "ON s.serial = v.serial AND s.alarm_id = v.alarm_id WHERE v.serial = ? AND " + COUNTED,
        (serial,),
    ):
        chosen.setdefault(r["alarm_id"], {})[r["source"]] = chosen.get(r["alarm_id"], {}).get(
            r["source"], []) + [(r["species"], r["sex"].lower())]
    stats: dict[str, dict] = {}
    unknown = _entry(NOT_IDENTIFIED)
    total = 0
    for v in db.execute(
        "SELECT v.alarm_id, v.ts_utc FROM visit v WHERE v.serial = ? AND " + COUNTED
        + " ORDER BY v.ts_utc",
        (serial,),
    ):
        ts = v["ts_utc"]
        local = datetime.fromtimestamp(ts, tz)
        total += 1
        hours[local.hour] += 1
        first = first or local.date()  # visits are in time order
        if 1 <= (today - local.date()).days <= TYPICAL_DAYS:
            recent[local.hour] += 1
        day = local.date().isoformat()
        if day in days:
            days[day] += 1
        sources = chosen.get(v["alarm_id"], {})
        pairs = sources.get("user") or sources.get("birdfy") or []
        names = {sp for sp, _ in pairs}
        for name in names or {None}:
            entry = unknown if name is None else stats.setdefault(name, _entry(name))
            entry["total"] += 1
            for sex in ("male", "female"):
                if (name, sex) in pairs:
                    entry[sex] += 1
            entry["first_seen"] = entry["first_seen"] or local.isoformat(timespec="seconds")
            entry["last_seen"] = local.isoformat(timespec="seconds")  # visits are in time order
    species = sorted(stats.values(), key=lambda e: (-e["total"], e["species"])) + [unknown]
    span = min(TYPICAL_DAYS, (today - first).days) if first else 0
    typical = [round(n / span, 1) if span else 0 for n in recent]
    return {"total": total, "days": days, "hours": hours, "hours_typical": typical,
            "species": species}
