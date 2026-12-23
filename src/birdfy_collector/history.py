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


# A species row that counts: the user's when the visit has any, otherwise Birdfy's.
EFFECTIVE = ("(s.source = 'user' OR NOT EXISTS (SELECT 1 FROM visit_species u WHERE "
             "u.serial = s.serial AND u.alarm_id = s.alarm_id AND u.source = 'user'))")


def sexed_species(db) -> set:
    """The species with a male or a female in any counted visit. For the others nothing on
    record tells the sexes apart."""
    return {r[0] for r in db.execute(
        "SELECT DISTINCT s.species FROM visit_species s JOIN visit v USING (serial, alarm_id) "
        f"WHERE LOWER(s.sex) IN ('male', 'female') AND {EFFECTIVE} AND {COUNTED}")}


def species_table(db, tz, since=0, serial=None) -> list:
    """One entry per species seen from `since` on, most visits first, then "Not identified".
    A visit counts once for each species in it. Every feeder, unless one is named."""
    visits: dict = {}
    for r in db.execute(
        "SELECT v.serial, v.alarm_id, v.ts_utc, s.species, s.sex FROM visit v "
        "LEFT JOIN visit_species s ON s.serial = v.serial AND s.alarm_id = v.alarm_id "
        f"AND {EFFECTIVE} WHERE v.ts_utc >= ? AND (? IS NULL OR v.serial = ?) AND {COUNTED} "
        "ORDER BY v.ts_utc", (since, serial, serial),
    ):
        pairs = visits.setdefault((r["serial"], r["alarm_id"]), (r["ts_utc"], set()))[1]
        pairs.add((r["species"], (r["sex"] or "").lower()))
    stats: dict = {}
    unknown = _entry(NOT_IDENTIFIED)
    for ts, pairs in visits.values():
        seen = datetime.fromtimestamp(ts, tz).isoformat(timespec="seconds")
        for name in {sp for sp, _ in pairs}:
            entry = unknown if name is None else stats.setdefault(name, _entry(name))
            entry["total"] += 1
            for sex in ("male", "female"):
                entry[sex] += (name, sex) in pairs
            entry["first_seen"] = entry["first_seen"] or seen
            entry["last_seen"] = seen  # visits are in time order
    return sorted(stats.values(), key=lambda e: (-e["total"], e["species"])) + [unknown]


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
    total = 0
    for v in db.execute(
        "SELECT v.ts_utc FROM visit v WHERE v.serial = ? AND " + COUNTED
        + " ORDER BY v.ts_utc",
        (serial,),
    ):
        local = datetime.fromtimestamp(v["ts_utc"], tz)
        total += 1
        hours[local.hour] += 1
        first = first or local.date()  # visits are in time order
        if 1 <= (today - local.date()).days <= TYPICAL_DAYS:
            recent[local.hour] += 1
        day = local.date().isoformat()
        if day in days:
            days[day] += 1
    span = min(TYPICAL_DAYS, (today - first).days) if first else 0
    typical = [round(n / span, 1) if span else 0 for n in recent]
    return {"total": total, "days": days, "hours": hours, "hours_typical": typical,
            "species": species_table(db, tz, serial=serial)}
