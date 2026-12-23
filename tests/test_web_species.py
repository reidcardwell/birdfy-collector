"""The species page: which visits a period covers and what each row shows."""

import re

import pytest
from factories import SERIAL
from test_web_access import T0, add_visit, make_service
from test_web_grid import OTHER, Grid, stamp

from birdfy_collector import store
from birdfy_collector.web.app import create_app

ZONE = "America/New_York"


@pytest.fixture
async def grid(aiohttp_client, tmp_path):
    svc = make_service(tmp_path, "proxy-header", tz=ZONE)
    svc.clock.t = stamp("2026-03-12 12:00", ZONE)  # clocks went forward on 2026-03-08
    yield Grid(await aiohttp_client(create_app(svc)), svc)
    svc.db.close()


async def rows(grid, period=""):
    page = await grid.get("/species" + (f"?period={period}" if period else ""))
    found = re.findall(r"<tr><th scope=\"row\">(.*?)</tr>", page)
    return [re.sub(r"\s+", " ", re.sub(r"</t[hd]><td>", "|", r).replace("</td>", "")
                   .replace("<span>", "").replace("</span>", "")) for r in found]


async def test_rows_show_totals_sexes_first_and_last(grid):
    add_visit(grid.svc, "a", stamp("2026-03-01 07:05", ZONE),
              labels=("House Finch (male)", "House Finch (female)"))
    add_visit(grid.svc, "b", stamp("2026-03-12 08:00", ZONE), labels=("House Finch (male)", "Blue Jay"))
    add_visit(grid.svc, "c", stamp("2026-03-12 09:00", ZONE), labels=("Bird",), ai_status="auto_success")
    add_visit(grid.svc, "d", stamp("2026-03-12 10:00", ZONE))
    store.set_not_bird(grid.svc.db, (SERIAL, "d"))
    assert await rows(grid) == [
        "House Finch|2|2|1|2026-03-01 07:05|2026-03-12 08:00",
        "Blue Jay|1|–|–|2026-03-12 08:00|2026-03-12 08:00",
        "Not identified|1|–|–|2026-03-12 09:00|2026-03-12 09:00"]


async def test_periods_are_whole_local_days_with_today_included(grid):
    for n, when in enumerate(("2026-02-10 23:59", "2026-02-11 00:00", "2026-03-05 23:59",
                              "2026-03-06 00:00", "2026-03-11 23:59", "2026-03-12 00:00")):
        add_visit(grid.svc, f"v{n}", stamp(when, ZONE))
    for period, count, first in (("today", 1, "2026-03-12 00:00"), ("7", 3, "2026-03-06 00:00"),
                                 ("30", 5, "2026-02-11 00:00"), ("all", 6, "2026-02-10 23:59"),
                                 ("bad", 6, "2026-02-10 23:59")):
        (row,) = await rows(grid, period)
        assert row.split("|")[1] == str(count) and row.split("|")[4] == first, period
    assert '<option value="7" selected>' in await grid.get("/species?period=7")


async def test_a_sex_seen_only_outside_the_period_shows_zero_not_a_dash(grid):
    add_visit(grid.svc, "old", stamp("2026-01-01 08:00", ZONE))
    add_visit(grid.svc, "new", stamp("2026-03-12 08:00", ZONE), labels=("House Finch",))
    (row,) = await rows(grid, "today")
    assert row.startswith("House Finch|1|0|0|")


async def test_every_feeder_and_expired_photos_count(grid):
    add_visit(grid.svc, "a", T0)
    add_visit(grid.svc, "a", T0 + 60, serial=OTHER)  # the same alarm id on another feeder
    grid.svc.db.execute("UPDATE photo SET deleted_at = 1")
    (row,) = await rows(grid)
    assert row.startswith("House Finch|2|2|0|")


async def test_an_empty_period_says_so_and_names_are_escaped(grid):
    assert "No birds were seen" in await grid.get("/species")
    add_visit(grid.svc, labels=("<b>Jay</b>",))
    page = await grid.get("/species")
    assert "&lt;b&gt;Jay" in page and "<b>Jay" not in page
