"""The species page: visits by species over a period, with males, females, first and last."""

from datetime import datetime, timedelta

from ..history import sexed_species, species_table
from .grid import day_start
from .page import render

PERIODS = {"today": ("Today", 1), "7": ("Last 7 days", 7), "30": ("Last 30 days", 30),
           "all": ("All time", None)}
DEFAULT = "all"


def build(service, query) -> dict:
    """Everything the species template shows. A period is whole local days, today included."""
    period = query["period"] if query.get("period") in PERIODS else DEFAULT
    days, tz = PERIODS[period][1], service.tz
    today = datetime.fromtimestamp(service.clock(), tz).date()
    since = day_start(today - timedelta(days=days - 1), tz) if days else 0
    sexed = sexed_species(service.db)
    rows = [{**e, "sexed": e["species"] in sexed,
             "first": e["first_seen"][:16].split("T"), "last": e["last_seen"][:16].split("T")}
            for e in species_table(service.db, tz, since) if e["total"]]
    return {"period": period, "periods": {k: v[0] for k, v in PERIODS.items()}, "rows": rows}


async def page(request):
    return render(request, "species.html", **build(request.app["service"], request.query))
