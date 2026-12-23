"""The species page: visits by species over a period, with males, females, first and last."""

from datetime import datetime, timedelta
from urllib.parse import urlencode

from .. import history
from ..history import sexed_species, species_table
from .grid import NOT_IDENTIFIED, day_start
from .page import render

PERIODS = {"today": ("Today", 1), "7": ("Last 7 days", 7), "30": ("Last 30 days", 30),
           "all": ("All time", None)}
DEFAULT = "all"


def _seen(stamp, today) -> tuple:
    """("Dec 22", "17:22"), with the year when it is not this one."""
    at = datetime.fromisoformat(stamp)
    return f"{at:%b} {at.day}" + (f", {at.year}" if at.year != today.year else ""), f"{at:%H:%M}"


def _photos_query(name, start) -> str:
    """The photo page's filters for one row: its species, over the same period."""
    species = NOT_IDENTIFIED if name == history.NOT_IDENTIFIED else name
    return urlencode({"species": species, **({"from": start.isoformat()} if start else {})})


def build(service, query) -> dict:
    """Everything the species template shows. A period is whole local days, today included."""
    period = query["period"] if query.get("period") in PERIODS else DEFAULT
    days, tz = PERIODS[period][1], service.tz
    today = datetime.fromtimestamp(service.clock(), tz).date()
    start = today - timedelta(days=days - 1) if days else None
    since = day_start(start, tz) if start else 0
    sexed = sexed_species(service.db)
    rows = [{**e, "sexed": e["species"] in sexed,
             "query": _photos_query(e["species"], start),
             "first": _seen(e["first_seen"], today), "last": _seen(e["last_seen"], today)}
            for e in species_table(service.db, tz, since) if e["total"]]
    return {"period": period, "periods": {k: v[0] for k, v in PERIODS.items()}, "rows": rows}


async def page(request):
    return render(request, "species.html", **build(request.app["service"], request.query))
