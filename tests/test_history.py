"""The history of a feeder: what counts, and which day and hour a visit lands on."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from factories import SERIAL, raw_event

from birdfy_collector import db as dbm
from birdfy_collector import store
from birdfy_collector.history import DAYS, NOT_IDENTIFIED, feeder_history

NY = ZoneInfo("America/New_York")
NOW = int(datetime(2026, 11, 3, 12, 0, tzinfo=NY).timestamp())


@pytest.fixture
def conn(tmp_path):
    c = dbm.connect(tmp_path)
    store.upsert_feeder(c, SERIAL, "Yard Feeder")
    yield c
    c.close()


def local(y, m, d, hh, mm, fold=0):
    return int(datetime(y, m, d, hh, mm, tzinfo=NY, fold=fold).timestamp())


def add(conn, alarm_id, ts, labels=("House Finch (male)",), **extra):
    return store.store_event(conn, SERIAL, raw_event(alarm_id, ts * 1000, labels=labels, **extra))


def history(conn, tz=NY, now=NOW):
    return feeder_history(conn, SERIAL, tz, now)


def by_name(h):
    return {e["species"]: e for e in h["species"]}


def test_male_and_female_of_one_species_count_one_visit(conn):
    add(conn, "a1", NOW - 100, labels=("House Finch (male)", "House Finch (female)"))
    add(conn, "a2", NOW - 50, labels=("House Finch (male)",))
    h = history(conn)
    finch = by_name(h)["House Finch"]
    assert h["total"] == 2
    assert (finch["total"], finch["male"], finch["female"]) == (2, 2, 1)
    assert finch["first_seen"] < finch["last_seen"]
    assert sum(h["hours"]) == 2 and sum(h["days"].values()) == 2


def test_two_species_in_one_visit_count_once_each_but_once_in_the_total(conn):
    add(conn, "a1", NOW - 100, labels=("House Finch (male)", "Blue Jay"))
    h = history(conn)
    assert h["total"] == 1
    assert by_name(h)["House Finch"]["total"] == by_name(h)["Blue Jay"]["total"] == 1


def test_a_correction_moves_a_visit_and_not_a_bird_removes_it(conn):
    visit = add(conn, "a1", NOW - 100)
    other = add(conn, "a2", NOW - 90, labels=("Blue Jay",))
    store.set_species(conn, visit, [("Goldfinch", "female")])
    h = history(conn)
    assert "House Finch" not in by_name(h)
    assert by_name(h)["Goldfinch"]["female"] == 1 and h["total"] == 2
    store.set_not_bird(conn, other)
    h = history(conn)
    assert h["total"] == 1 and "Blue Jay" not in by_name(h)
    store.clear_correction(conn, visit)
    assert "House Finch" in by_name(history(conn))


def test_unidentified_birds_and_non_birds(conn):
    add(conn, "a1", NOW - 100, labels=(), aiRecognitionStatus="auto_success")  # a bird, no species
    add(conn, "a2", NOW - 90, labels=())  # not a bird
    add(conn, "a3", NOW - 80)
    h = history(conn)
    assert h["total"] == 2
    assert h["species"][-1]["species"] == NOT_IDENTIFIED and h["species"][-1]["total"] == 1
    assert sum(e["total"] for e in h["species"]) == h["total"]
    store.set_species(conn, (SERIAL, "a2"), [("Robin", "")])  # the user says it is a bird
    assert history(conn)["total"] == 3


def test_empty_history_still_has_90_days_24_hours_and_the_unidentified_row(conn):
    h = history(conn)
    assert h["total"] == 0 and len(h["days"]) == DAYS == 90 and h["hours"] == [0] * 24
    assert [e["species"] for e in h["species"]] == [NOT_IDENTIFIED]
    days = list(h["days"])
    assert days[-1] == "2026-11-03" and days[0] == "2026-08-06" and not any(h["days"].values())


def test_days_outside_the_window_count_in_hours_but_not_days(conn):
    add(conn, "old", local(2026, 1, 5, 7, 0))
    h = history(conn)
    assert h["total"] == 1 and h["hours"][7] == 1 and sum(h["days"].values()) == 0


def test_typical_hours_average_the_last_30_whole_days_without_today(conn):
    assert history(conn)["hours_typical"] == [0] * 24  # no visits: nothing to divide by
    add(conn, "today", local(2026, 11, 3, 7, 0))
    assert history(conn)["hours_typical"] == [0] * 24  # first visit today: no whole day yet
    for n, day in enumerate((2, 2, 1, 1, 1)):  # five visits at 7 AM over two whole days
        add(conn, f"r{n}", local(2026, 11, day, 7, 5 + n))
    add(conn, "ten", local(2026, 10, 31, 16, 0))  # the first visit, three whole days back
    h = history(conn)["hours_typical"]
    assert h[7] == round(5 / 3, 1) == 1.7 and h[16] == 0.3 and sum(h) == 2.0
    add(conn, "edge", local(2026, 10, 4, 9, 0))  # 30 days back: the oldest day that counts
    add(conn, "old", local(2026, 10, 3, 9, 0))  # 31 days back: outside, and the divisor stays 30
    h = history(conn)
    assert h["hours_typical"][7] == round(5 / 30, 1) and h["hours"][9] == 2
    assert h["hours_typical"][9] == round(1 / 30, 1) == 0.0


def test_autumn_clock_change_and_local_midnight(conn):
    add(conn, "first", local(2026, 11, 1, 1, 30, fold=0))  # 01:30 EDT
    add(conn, "second", local(2026, 11, 1, 1, 30, fold=1))  # 01:30 EST, an hour later
    add(conn, "late", local(2026, 11, 1, 23, 50))
    add(conn, "early", local(2026, 11, 2, 0, 10))
    h = history(conn)
    assert h["days"]["2026-11-01"] == 3 and h["days"]["2026-11-02"] == 1
    assert h["hours"][1] == 2 and h["hours"][23] == 1 and h["hours"][0] == 1
    utc = history(conn, ZoneInfo("UTC"))  # the same visits on a different clock
    assert utc["hours"][1] == 0 and utc["hours"][5] == 2 and utc["hours"][6] == 1


def test_other_feeders_are_not_counted(conn):
    store.upsert_feeder(conn, "OTHERSERIAL", "Other")
    store.store_event(conn, "OTHERSERIAL", raw_event("o1", NOW * 1000 - 5000))
    add(conn, "a1", NOW - 100)
    assert history(conn)["total"] == 1
