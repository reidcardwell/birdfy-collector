"""Collection against the fake Birdfy server. Every test runs the real client, the real store
and the real files, and asserts on the database, the files or the result."""

import asyncio
import contextlib
import fcntl
import itertools
import json
import logging
import os

import aiohttp
import pytest
from factories import raw_event
from fake_birdfy import EMAIL, PASSWORD_HASH, FakeBirdfy, LocalResolver

from birdfy_collector import collect, db, files
from birdfy_collector import settings as settings_mod
from birdfy_collector.api import BirdfyApi, BirdfyError, Endpoints
from birdfy_collector.commands import collect as command
from birdfy_collector.ids import public_id
from birdfy_collector.session import SessionStore

S1, S2 = "TESTSERIAL0001", "TESTSERIAL0002"
T0 = 1700001000  # just after the fake events, so they are all "recent"
HOUR = 3600
GB = 1024**3


class Rig:
    def __init__(self, fake, http, data_dir):
        env = {
            "BIRDFY_COLLECTOR_BIRDFY_EMAIL": EMAIL,
            "BIRDFY_COLLECTOR_BIRDFY_PASSWORD": "password-for-tests",
            "BIRDFY_COLLECTOR_DATA_DIR": str(data_dir),
            "BIRDFY_COLLECTOR_MIN_FREE_GB": "0",
            "TZ": "UTC",
        }
        self.settings = settings_mod.load(env)
        assert not self.settings.errors
        self.fake, self.dir = fake, data_dir
        files.ensure_dirs(data_dir)
        self.db = db.connect(data_dir)
        store = SessionStore(data_dir, EMAIL)
        self.api = BirdfyApi(http, EMAIL, PASSWORD_HASH, store, Endpoints("http", fake.port))

    def run(self, now, api=None):
        return collect.run_collection(self.settings, self.db, api or self.api, now)

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()[0]

    def count(self, table, where="1"):
        return self.one(f"SELECT COUNT(*) FROM {table} WHERE {where}")

    def photo_files(self):
        return sorted(p for p in (self.dir / "photos").rglob("*.jpeg"))

    def photo(self, alarm_id=None):
        return self.db.execute(
            "SELECT * FROM photo WHERE alarm_id = ? ORDER BY id", (alarm_id,)
        ).fetchall() if alarm_id else self.db.execute("SELECT * FROM photo ORDER BY id").fetchall()


@pytest.fixture
async def fake():
    server = await FakeBirdfy().start()
    yield server
    await server.stop()


@pytest.fixture
async def rig(fake, tmp_path):
    resolver = LocalResolver()
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=resolver)) as http:
        r = Rig(fake, http, tmp_path)
        yield r
        r.db.close()


def alarms(fake, serial):
    return [e["alarmId"] for e in fake.feeders[serial]["events"]]


def photo_requests(fake):
    return [r for r in fake.requests if r[1].startswith("/photo/")]


# --- every page, every feeder, every link ---


async def test_every_page_feeder_and_photo_is_collected(fake, rig):
    fake.page_size = 1
    fake.add_feeder(S1, "One", events=3, photos_per_event=12)
    fake.add_feeder(S2, "Two", events=2, photos_per_event=2)
    result = await rig.run(T0)
    assert result.status == "ok", result.error
    assert rig.count("visit", f"serial = '{S1}'") == 3
    assert rig.count("visit", f"serial = '{S2}'") == 2
    assert rig.count("photo") == 36 + 4 and rig.count("photo", "status = 'saved'") == 40
    assert len(rig.photo_files()) == 40  # all 12 links of the visit, not only the main photo
    assert sorted(p.name for p in rig.photo_files()) == sorted(
        n for f in (S1, S2) for names in fake.feeders[f]["photos"].values() for n in names
    )
    assert len(fake.event_params) == 5  # three pages and two pages
    assert rig.count("feeder", "backfilled_at IS NOT NULL") == 2
    assert collect.last_success(rig.db) == T0
    assert (result.new_visits, result.photos_saved, result.feeders) == (5, 40, 2)


async def test_failed_second_page_is_not_success(fake, rig):
    fake.page_size = 1
    fake.add_feeder(S1, events=3, photos_per_event=1)
    fake.fail_pages = {"1": 500}
    result = await rig.run(T0)
    assert result.status == "error"
    assert public_id(S1) in result.error and S1 not in result.error
    assert rig.count("visit") == 1  # the first page was saved
    assert collect.last_success(rig.db) is None
    assert rig.count("feeder", "backfilled_at IS NOT NULL") == 0
    row = rig.db.execute("SELECT * FROM run").fetchone()
    assert (row["started"], row["finished"]) == (T0, T0) and row["error"] == result.error

    fake.fail_pages = {}
    again = await rig.run(T0 + HOUR)
    assert again.status == "ok", again.error
    assert rig.count("visit") == 3 and rig.count("photo", "status = 'saved'") == 3
    assert collect.last_success(rig.db) == T0 + HOUR
    assert rig.count("feeder", "backfilled_at IS NOT NULL") == 1


async def test_photo_failing_over_24_hours_blocks_success(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    fake.omit_links.add(alarms(fake, S1)[0])  # the cloud gives no link for the visit
    assert (await rig.run(T0)).status == "ok"  # failing for 0 hours
    photo = rig.photo()[0]
    assert (photo["status"], photo["attempts"], photo["first_failed_at"]) == ("failed", 1, T0)

    ok = await rig.run(T0 + 23 * HOUR)
    assert ok.status == "ok" and collect.last_success(rig.db) == T0 + 23 * HOUR

    blocked = await rig.run(T0 + 25 * HOUR)
    assert blocked.status == "error" and "24 hours" in blocked.error
    assert collect.last_success(rig.db) == T0 + 23 * HOUR  # did not move

    now = T0 + 25 * HOUR
    for _ in range(6):  # attempts 4 to 9
        now += 20 * HOUR
        assert (await rig.run(now)).status == "error"
        assert collect.last_success(rig.db) == T0 + 23 * HOUR
    assert rig.photo()[0]["status"] == "failed" and rig.photo()[0]["attempts"] == 9
    now += 20 * HOUR
    final = await rig.run(now)  # the tenth failure: unavailable no longer counts
    assert rig.photo()[0]["status"] == "unavailable" and rig.photo()[0]["attempts"] == 10
    assert final.status == "ok" and collect.last_success(rig.db) == now


async def test_stops_at_48_hours_but_reads_a_new_feeder_in_full(fake, rig):
    base = 1700500000
    fake.page_size = 1
    events = fake.add_feeder(S1, events=5, photos_per_event=1)
    for event, hours in zip(events, [1, 30, 50, 70, 90]):
        event["alertTime"] = (base - hours * HOUR) * 1000
    assert (await rig.run(base)).status == "ok" and rig.count("visit") == 5

    seen = len(fake.event_params)
    assert (await rig.run(base + HOUR)).status == "ok"
    keys = [p.get("startKey", "") for p in fake.event_params[seen:]]
    assert keys == ["", "1", "2"]  # the third page reaches 48 hours before the last success

    later = fake.add_feeder(S2, events=4, photos_per_event=1)  # added to the account later
    for event, hours in zip(later, [60, 70, 80, 90]):
        event["alertTime"] = (base - hours * HOUR) * 1000
    assert (await rig.run(base + 2 * HOUR)).status == "ok"
    assert rig.count("visit", f"serial = '{S2}'") == 4  # every page, though all are old
    assert rig.count("feeder", "backfilled_at IS NOT NULL") == 2


async def test_one_feeders_failure_does_not_stop_the_others(fake, rig):
    fake.page_size = 1
    fake.add_feeder(S1, "Long", events=3, photos_per_event=1)
    fake.add_feeder(S2, "Short", events=1, photos_per_event=1)
    fake.fail_pages = {"1": 503}
    result = await rig.run(T0)
    assert result.status == "error" and public_id(S1) in result.error
    assert public_id(S2) not in result.error
    assert rig.count("visit", f"serial = '{S2}'") == 1
    assert rig.one("SELECT backfilled_at FROM feeder WHERE serial = ?", S2) == T0
    assert rig.one("SELECT backfilled_at FROM feeder WHERE serial = ?", S1) is None
    assert rig.count("photo", "status = 'saved'") == 2  # photos still ran


async def test_no_feeders_is_an_error(fake, rig):
    result = await rig.run(T0)
    assert result.status == "error" and "no feeders" in result.error
    assert collect.last_success(rig.db) is None and rig.count("visit") == 0


@pytest.mark.parametrize("kind", ["events", "devices"])
@pytest.mark.parametrize("mode", ["not_json", "ret", "no_list", "not_object"])
async def test_unrecognized_reply_is_an_error_not_an_empty_list(fake, rig, kind, mode):
    fake.add_feeder(S1, events=3)
    fake.odd[kind] = mode
    result = await rig.run(T0)
    assert result.status == "error"
    assert collect.last_success(rig.db) is None and rig.count("visit") == 0
    assert rig.count("feeder", "backfilled_at IS NOT NULL") == 0
    assert S1 not in result.error


async def test_unreadable_events_are_saved_and_do_not_block_the_backfill(fake, rig, caplog):
    events = fake.add_feeder(S1, events=3)
    good = events[1]["alertTime"]
    events[1]["alertTime"] = None
    result = await rig.run(T0)
    assert result.status == "ok" and result.error is None
    assert "unrecognized form" in caplog.text
    assert rig.count("visit") == 2 and rig.count("feeder", "backfilled_at IS NOT NULL") == 1
    assert collect.last_success(rig.db) is not None
    assert json.loads(rig.one("SELECT raw_json FROM unreadable_event")) == events[1]
    assert (await rig.run(T0 + HOUR)).status == "ok"
    assert rig.count("unreadable_event") == 1  # seen again, kept once
    # A later version that can read it turns the saved copy into a visit.
    rig.db.execute("UPDATE unreadable_event SET raw_json = json_set(raw_json, '$.alertTime', ?)", (good,))
    events.pop(1)
    assert (await rig.run(T0 + 2 * HOUR)).status == "ok"
    assert rig.count("visit") == 3 and rig.count("unreadable_event") == 0


@pytest.mark.parametrize("total, bad, status", [
    (8, range(8), "error"), (8, range(5), "error"), (8, range(4), "ok"), (2, range(2), "error"),
    (2, range(1), "ok"), (1, range(1), "ok"),
    (12, range(1, 12, 2), "error"),  # only some kinds of event changed, and the newest is readable
    (30, range(20, 30), "ok"),  # old trouble, long past
])
async def test_a_changed_format_is_an_error_but_odd_events_are_not(fake, rig, total, bad, status):
    """The newest events all unreadable means nothing new is collected: that must not look
    healthy, even while older events still parse."""
    events = fake.add_feeder(S1, events=total)  # newest first
    for i in bad:
        events[i]["when"] = events[i].pop("alertTime")
    result = await rig.run(T0)
    assert result.status == status
    assert (collect.last_success(rig.db) is None) == (status == "error")
    assert rig.count("visit") == total - len(bad)
    assert rig.count("unreadable_event") == len(bad)


async def test_an_unreadable_format_does_not_reread_the_whole_history(fake, rig):
    events = fake.add_feeder(S1, events=9)
    fake.page_size = 3
    assert (await rig.run(T0)).status == "ok"
    for e in events:
        e["when"] = e.pop("alertTime")
    before = len(fake.event_params)
    result = await rig.run(T0 + HOUR)
    assert result.status == "error" and "changed its format" in result.error
    assert len(fake.event_params) - before == 1


async def test_a_complete_copy_replaces_the_unreadable_one(fake, rig):
    events = fake.add_feeder(S1, events=3)
    good = events[1]["alertTime"]
    events[1]["alertTime"] = None
    await rig.run(T0)
    events[1]["labelMask"] = 99  # still unreadable, and changed: the same event, not another
    await rig.run(T0 + HOUR)
    assert rig.count("unreadable_event") == 1
    events[1]["alertTime"] = good
    assert (await rig.run(T0 + 2 * HOUR)).status == "ok"
    assert rig.count("visit") == 3 and rig.count("unreadable_event") == 0
    events[1]["alertTime"] = None  # a worse copy of a known visit changes nothing
    await rig.run(T0 + 3 * HOUR)
    assert rig.count("visit") == 3 and rig.count("unreadable_event") == 0


# --- repeat runs and the lock ---


async def test_a_repeat_run_adds_nothing(fake, rig):
    fake.add_feeder(S1, events=3, photos_per_event=3)
    fake.add_feeder(S2, events=2, photos_per_event=2)
    assert (await rig.run(T0)).status == "ok"
    tables = ["visit", "photo", "visit_species", "feeder"]
    before = {t: rig.count(t) for t in tables}
    names, downloads = [p.name for p in rig.photo_files()], len(photo_requests(fake))
    again = await rig.run(T0 + HOUR)
    assert again.status == "ok" and (again.new_visits, again.photos_saved) == (0, 0)
    assert {t: rig.count(t) for t in tables} == before
    assert [p.name for p in rig.photo_files()] == names
    assert len(photo_requests(fake)) == downloads  # nothing downloaded twice
    assert fake.logins == 1  # the saved session is reused


async def test_a_second_collection_while_one_runs_stops_without_a_trace(fake, rig):
    fake.add_feeder(S1, events=3)
    fd = os.open(rig.dir / ".collect.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        result = await rig.run(T0)
        assert result.status == "busy" and result.error is None
        assert rig.count("run") == 0 and rig.count("visit") == 0 and rig.count("feeder") == 0
        assert fake.requests == []
    finally:
        os.close(fd)
    assert (await rig.run(T0)).status == "ok"  # the lock is free again
    assert rig.count("run") == 1


async def test_the_lock_is_released_when_a_run_fails(fake, rig):
    fake.add_feeder(S1, events=1)
    fake.odd["devices"] = "not_json"
    assert (await rig.run(T0)).status == "error"
    fake.odd.clear()
    assert (await rig.run(T0 + HOUR)).status == "ok"


async def test_next_allowed_counts_from_the_end_of_the_last_run(fake, rig):
    assert collect.next_allowed(rig.db) == 0
    fake.add_feeder(S1, events=1)
    ticks = itertools.count(T0)
    result = await rig.run(lambda: next(ticks))  # a clock that moves
    assert result.status == "ok"
    row = rig.db.execute("SELECT * FROM run").fetchone()
    assert row["finished"] > row["started"] == T0
    assert collect.next_allowed(rig.db) == row["finished"] + 15 * 60

    fake.odd["devices"] = "not_json"  # a failed run opens the window just the same
    await rig.run(T0 + HOUR)
    assert collect.next_allowed(rig.db) == T0 + HOUR + 15 * 60
    assert collect.last_success(rig.db) == row["finished"]

    rig.db.execute("INSERT INTO run (job, started) VALUES ('collect', ?)", (T0 + 5 * HOUR,))
    assert collect.next_allowed(rig.db) == T0 + 5 * HOUR + 15 * 60  # never finished
    rig.db.execute("INSERT INTO run (job, started, finished) VALUES ('maintain', ?, ?)",
                   (T0 + 9 * HOUR, T0 + 9 * HOUR))
    assert collect.next_allowed(rig.db) == T0 + 5 * HOUR + 15 * 60  # other jobs do not count


# --- photos ---


async def test_links_are_requested_20_visits_at_a_time_and_an_interrupted_backfill_resumes(
    fake, rig
):
    fake.add_feeder(S1, events=45, photos_per_event=1)
    later = T0 + 10 * 24 * HOUR  # past the 48 hours, so only unchecked visits are asked about

    class Interrupted:
        """Delegates to the real client, but the second link request fails."""

        def __init__(self, api):
            self.api, self.calls = api, 0

        def __getattr__(self, name):
            return getattr(self.api, name)

        async def photo_links(self, serial, raw):
            self.calls += 1
            if self.calls == 2:
                raise BirdfyError("the link request failed")
            return await self.api.photo_links(serial, raw)

    first = await rig.run(later, api=Interrupted(rig.api))
    assert first.status == "error" and "photo links" in first.error
    assert collect.last_success(rig.db) is None
    assert rig.count("photo", "status = 'saved'") == 20  # the first batch was committed
    assert rig.count("photo", "attempts > 0") == 0  # a failed link request costs no attempt
    assert rig.count("visit", "links_checked_at IS NOT NULL") == 20
    assert [len(b["eventList"]) for b in fake.link_bodies] == [20]

    fake.link_bodies.clear()
    second = await rig.run(later + HOUR)
    assert second.status == "ok", second.error
    assert [len(b["eventList"]) for b in fake.link_bodies] == [20, 5]  # only the rest
    assert rig.count("photo", "status = 'saved'") == 45 and len(rig.photo_files()) == 45


async def test_at_most_four_downloads_run_at_once(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=12)

    class Counting:
        def __init__(self, api):
            self.api, self.active, self.peak = api, 0, 0

        def __getattr__(self, name):
            return getattr(self.api, name)

        async def download(self, url):
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0.02)
                return await self.api.download(url)
            finally:
                self.active -= 1

    counting = Counting(rig.api)
    assert (await rig.run(T0, api=counting)).status == "ok"
    assert counting.peak == 4 and len(rig.photo_files()) == 12


async def test_events_with_no_bird_are_stored_and_their_photos_saved(fake, rig):
    event = fake.add_feeder(S1, events=1, photos_per_event=3)[0]
    fake.feeders[S1]["events"][0] = raw_event(
        alarm_id=event["alarmId"], alert_ms=event["alertTime"], pic=event["pic"],
        pictureList=event["pictureList"], labels=(), ai_status=0,
    )
    assert (await rig.run(T0)).status == "ok"
    assert rig.one("SELECT is_bird FROM visit") == 0
    assert rig.count("visit_species") == 0 and len(rig.photo_files()) == 3


async def test_a_late_species_is_picked_up_by_the_overlap(fake, rig):
    event = fake.add_feeder(S1, events=1, photos_per_event=2)[0]

    def with_labels(labels):
        fake.feeders[S1]["events"][0] = raw_event(
            alarm_id=event["alarmId"], alert_ms=event["alertTime"], pic=event["pic"],
            pictureList=event["pictureList"], labels=labels,
        )

    with_labels(())
    assert (await rig.run(T0)).status == "ok"
    assert rig.count("visit_species") == 0 and rig.one("SELECT is_bird FROM visit") == 0

    with_labels(("Northern Cardinal (female)",))  # Birdfy names the bird later
    assert (await rig.run(T0 + HOUR)).status == "ok"
    row = rig.db.execute("SELECT species, sex, source FROM visit_species").fetchone()
    assert tuple(row) == ("Northern Cardinal", "female", "birdfy")
    assert rig.one("SELECT is_bird FROM visit") == 1 and rig.count("visit") == 1


async def test_a_new_photo_on_a_recent_visit_is_found(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=2)
    alarm = alarms(fake, S1)[0]
    assert (await rig.run(T0)).status == "ok" and len(rig.photo_files()) == 2
    names = fake.feeders[S1]["photos"][alarm]
    names.append(names[0].replace("_0.jpeg", "_9.jpeg"))  # a third shot arrives
    assert (await rig.run(T0 + HOUR)).status == "ok"
    assert rig.count("photo", f"alarm_id = '{alarm}'") == 3 and len(rig.photo_files()) == 3


async def test_a_known_photo_with_no_link_counts_as_a_failed_attempt(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=3)
    alarm = alarms(fake, S1)[0]
    main = fake.feeders[S1]["photos"][alarm].pop(0)  # the reply leaves out the main photo
    assert (await rig.run(T0)).status == "ok"
    by_name = {p["filename"]: p for p in rig.photo()}
    assert by_name[main]["status"] == "failed" and by_name[main]["attempts"] == 1
    assert [p["status"] for n, p in by_name.items() if n != main] == ["saved", "saved"]


async def test_a_failed_link_request_is_an_error_and_uses_no_attempts(fake, rig):
    fake.add_feeder(S1, events=3, photos_per_event=2)
    fake.odd["links"] = "not_json"
    result = await rig.run(T0)
    assert result.status == "error" and "photo links" in result.error
    assert collect.last_success(rig.db) is None
    assert rig.count("visit") == 3 and rig.count("photo", "attempts > 0") == 0
    assert rig.count("photo", "status = 'pending'") == 3 and rig.photo_files() == []
    assert rig.count("visit", "links_checked_at IS NOT NULL") == 0
    fake.odd.clear()
    assert (await rig.run(T0 + HOUR)).status == "ok"
    assert len(rig.photo_files()) == 6 and rig.count("photo", "status = 'saved'") == 6


async def test_an_undecodable_photo_is_not_saved_as_good(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=2)
    fake.truncate_photos = True
    result = await rig.run(T0)
    assert result.status == "ok" and result.photos_failed == 2
    assert rig.photo_files() == [] and rig.count("photo", "status = 'failed'") == 2
    fake.truncate_photos = False
    assert (await rig.run(T0 + 2 * HOUR)).status == "ok"
    assert rig.count("photo", "status = 'saved'") == 2 and len(rig.photo_files()) == 2
    assert rig.count("photo", "attempts > 0 OR first_failed_at IS NOT NULL") == 0


async def test_links_are_never_stored_or_logged(fake, rig, caplog):
    fake.add_feeder(S1, events=2, photos_per_event=2)
    fake.omit_links.add(alarms(fake, S1)[0])
    caplog.set_level(logging.DEBUG)
    result = await rig.run(T0)
    dump = "\n".join(rig.db.iterdump())
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("birdfy_collector"))
    for text in (dump, ours, result.error or ""):
        assert "photo-query-secret" not in text and "X-Amz" not in text
        assert "127.0.0.1" not in text
    assert len(rig.photo_files()) == 2


# --- the retry schedule ---


async def test_retry_schedule_is_ten_attempts_over_72_hours(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    fake.omit_links.add(alarms(fake, S1)[0])
    await rig.run(T0)
    assert rig.photo()[0]["attempts"] == 1
    gaps, t = (1, 1, 2, 4, 8, 10, 14, 15, 17), T0
    assert sum(gaps) == 72
    for number, gap in enumerate(gaps, start=2):
        await rig.run(t + gap * HOUR - 10 * 60)  # ten minutes early: not yet
        assert rig.photo()[0]["attempts"] == number - 1
        t = t + gap * HOUR - 4 * 60  # four minutes early: within the tolerance
        await rig.run(t)
        photo = rig.photo()[0]
        assert photo["attempts"] == number and photo["last_attempt_at"] == t
        assert photo["status"] == ("unavailable" if number == 10 else "failed")
    assert photo["first_failed_at"] == T0
    posted = len(fake.link_bodies)
    await rig.run(t + 100 * HOUR)
    assert len(fake.link_bodies) == posted  # never requested again
    assert rig.photo()[0]["attempts"] == 10 and rig.photo()[0]["status"] == "unavailable"


# --- free space ---


async def test_low_disk_stores_visits_but_downloads_nothing(fake, rig, monkeypatch):
    fake.add_feeder(S1, events=3, photos_per_event=2)
    rig.settings.values["min_free_gb"] = 5
    monkeypatch.setattr(files, "free_space", lambda d: 1 * GB)
    result = await rig.run(T0)
    assert result.status == "error"
    assert "1.0 GB free" in result.error and "5 GB required" in result.error
    assert collect.last_success(rig.db) is None
    assert rig.count("visit") == 3  # still stored
    assert rig.photo_files() == [] and photo_requests(fake) == []
    assert rig.count("photo", "attempts > 0") == 0 and rig.count("photo", "status = 'pending'") == 3

    monkeypatch.setattr(files, "free_space", lambda d: 50 * GB)
    assert (await rig.run(T0 + HOUR)).status == "ok"
    assert len(rig.photo_files()) == 6 and collect.last_success(rig.db) == T0 + HOUR


async def test_space_is_checked_again_before_each_batch(fake, rig, monkeypatch):
    fake.add_feeder(S1, events=45, photos_per_event=1)
    rig.settings.values["min_free_gb"] = 5
    answers = iter([50 * GB, 50 * GB, 1 * GB])  # the third batch finds the disk full
    monkeypatch.setattr(files, "free_space", lambda d: next(answers, 1 * GB))
    result = await rig.run(T0)
    assert result.status == "error" and "5 GB required" in result.error
    assert len(rig.photo_files()) == 40 and rig.count("photo", "attempts > 0") == 0
    assert rig.count("visit") == 45


# --- feeder status ---


async def test_a_status_row_per_feeder_per_run(fake, rig):
    fake.add_feeder(S1, "One", events=1)
    fake.add_feeder(S2, "Two", events=1)
    assert (await rig.run(T0)).status == "ok" and (await rig.run(T0 + HOUR)).status == "ok"
    rows = rig.db.execute("SELECT * FROM feeder_status ORDER BY serial, ts_utc").fetchall()
    assert [(r["serial"], r["ts_utc"]) for r in rows] == [
        (S1, T0), (S1, T0 + HOUR), (S2, T0), (S2, T0 + HOUR)
    ]
    assert all(
        (r["battery"], r["charging"], r["wifi_signal"], r["connected"]) == (80, 1, -61, 1)
        for r in rows
    )
    assert rig.count("feeder", "status_state = 'ok'") == 2
    assert fake.logins == 1 and fake.shadow_requests == 4


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("sts_401", "not_allowed"), ("sts_403", "not_allowed"), ("sts_500", "unavailable"),
        ("shadow_401", "not_allowed"), ("shadow_403", "not_allowed"),
        ("shadow_500", "unavailable"), ("shadow_not_json", "unavailable"),
    ],
)
async def test_a_refused_or_broken_status_read_changes_nothing_else(
    fake, rig, caplog, status, state
):
    fake.add_feeder(S1, events=2)
    fake.status = status
    caplog.set_level(logging.INFO)
    first = await rig.run(T0)
    second = await rig.run(T0 + HOUR)
    assert first.status == second.status == "ok", (first.error, second.error)
    assert rig.count("feeder_status") == 0  # no row, so no zero
    assert rig.one("SELECT status_state FROM feeder") == state
    assert collect.last_success(rig.db) == T0 + HOUR  # the status read does not stop it moving
    assert fake.logins == 1  # and no extra login for the status read
    notes = [r.getMessage() for r in caplog.records if "status" in r.getMessage().lower()]
    assert len(notes) == 1 and public_id(S1) in notes[0] and S1 not in notes[0]  # logged once


async def test_status_recovering_is_stored_and_logged(fake, rig, caplog):
    fake.add_feeder(S1, events=1)
    fake.status = "sts_403"
    caplog.set_level(logging.INFO)
    await rig.run(T0)
    assert rig.count("feeder_status") == 0
    fake.status = "ok"
    await rig.run(T0 + HOUR)
    assert rig.count("feeder_status") == 1 and rig.one("SELECT status_state FROM feeder") == "ok"
    assert len([r for r in caplog.records if "status" in r.getMessage().lower()]) == 2


async def test_a_vicohome_model_is_unsupported_and_the_other_feeder_still_reads(fake, rig):
    fake.add_feeder(S1, "Plain", events=1)
    fake.add_feeder(S2, "Vico", events=1, vicohome=True)
    result = await rig.run(T0)
    assert result.status == "ok", result.error
    assert rig.one("SELECT status_state FROM feeder WHERE serial = ?", S2) == "unsupported"
    assert rig.one("SELECT status_state FROM feeder WHERE serial = ?", S1) == "ok"
    assert rig.count("feeder_status", f"serial = '{S2}'") == 0
    assert rig.count("feeder_status", f"serial = '{S1}'") == 1


async def test_a_good_status_does_not_rescue_a_run_that_missed_pages(fake, rig):
    fake.page_size = 1
    fake.add_feeder(S1, events=3)
    fake.fail_pages = {"1": 500}
    result = await rig.run(T0)
    assert result.status == "error" and rig.count("feeder_status") == 1
    assert collect.last_success(rig.db) is None


# --- the command ---


@pytest.fixture
def cmd(rig, monkeypatch, capsys):
    clock = [T0]

    @contextlib.asynccontextmanager
    async def open_api(settings):
        yield rig.api

    monkeypatch.setattr(command, "open_api", open_api)
    monkeypatch.setattr(command, "_now", lambda: clock[0])

    class Handle:
        def at(self, now):
            clock[0] = now
            return self

        async def run(self):
            code = await command.main(rig.settings)
            return code, capsys.readouterr()

    return Handle()


async def test_command_collects_prints_a_summary_and_exits_1_on_error(fake, rig, cmd):
    fake.add_feeder(S1, events=3, photos_per_event=2)
    code, out = await cmd.at(T0).run()
    assert code == 0 and "1 feeder(s): 3 new visit(s), 6 photo(s) saved" in out.out
    assert len(rig.photo_files()) == 6

    fake.odd["events"] = "no_list"
    code, out = await cmd.at(T0 + HOUR).run()
    assert code == 1 and "error:" in out.err
    assert collect.last_success(rig.db) == T0


async def test_command_inside_the_15_minute_window_makes_no_request(fake, rig, cmd):
    fake.add_feeder(S1, events=2)
    assert (await cmd.at(T0).run())[0] == 0
    requests = list(fake.requests)
    code, out = await cmd.at(T0 + 14 * 60).run()
    assert code == 0 and "Not collecting" in out.out and "15 minutes" in out.out
    assert fake.requests == requests and rig.count("run") == 1

    fake.odd["events"] = "not_json"  # a failed run closes the window just the same
    assert (await cmd.at(T0 + 15 * 60).run())[0] == 1
    requests = list(fake.requests)
    code, out = await cmd.at(T0 + 16 * 60).run()
    assert code == 0 and "Not collecting" in out.out
    assert fake.requests == requests and rig.count("run") == 2

    fake.odd.clear()
    assert (await cmd.at(T0 + 30 * 60).run())[0] == 0
    assert len(fake.requests) > len(requests) and rig.count("run") == 3


async def test_command_while_another_run_holds_the_lock_exits_0_without_contact(fake, rig, cmd):
    fake.add_feeder(S1, events=2)
    fd = os.open(rig.dir / ".collect.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        code, out = await cmd.at(T0).run()
    finally:
        os.close(fd)
    assert code == 0 and "another collection is running" in out.out
    assert fake.requests == [] and rig.count("run") == 0 and rig.count("visit") == 0


# --- review fixes: one bad visit, an absent feeder ---


async def test_one_malformed_visit_does_not_block_the_others(fake, rig):
    from birdfy_collector.api import BirdfyReplyError

    fake.add_feeder(S1, events=3, photos_per_event=2)
    bad, real = alarms(fake, S1)[0], rig.api.photo_links

    async def links(serial, raws):
        if any(r["alarmId"] == bad for r in raws):
            raise BirdfyReplyError("downloadLink: a picList entry has an unusable name")
        return await real(serial, raws)

    rig.api.photo_links = links
    result = await rig.run(T0)
    assert result.status == "error" and "unusable form" in result.error
    assert rig.count("photo", "status = 'saved'") == 4 and len(rig.photo_files()) == 4
    assert rig.count("visit", "links_checked_at IS NOT NULL") == 3


async def test_failed_photos_of_an_absent_feeder_do_not_block_success(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    fake.add_feeder(S2, events=1, photos_per_event=1)
    fake.truncate_photos = True
    assert (await rig.run(T0)).photos_failed == 2
    del fake.feeders[S2]
    fake.truncate_photos = False
    result = await rig.run(T0 + 30 * HOUR)
    assert result.status == "ok", result.error
    assert rig.count("photo", f"serial = '{S2}' AND status = 'failed'") == 1


async def test_each_feeder_keeps_its_own_last_full_read(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    fake.add_feeder(S2, events=1, photos_per_event=1)
    assert (await rig.run(T0)).status == "ok"
    saved = fake.feeders.pop(S2)
    assert (await rig.run(T0 + 100 * HOUR)).status == "ok"
    q = "SELECT backfilled_at FROM feeder WHERE serial = ?"
    assert rig.one(q, S1) == T0 + 100 * HOUR and rig.one(q, S2) == T0
    fake.feeders[S2] = saved
    assert (await rig.run(T0 + 200 * HOUR)).status == "ok"
    assert rig.one(q, S2) == T0 + 200 * HOUR
