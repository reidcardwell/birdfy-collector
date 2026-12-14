"""The service, its schedule and its parts, against the fake Birdfy server and a clock that
the tests move by hand. They assert on the database, the results and the schedule."""

import asyncio
import os
import signal
import time
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from factories import photo_name, raw_event
from fake_birdfy import EMAIL, PASSWORD_HASH, FakeBirdfy, LocalResolver

from birdfy_collector import cli, collect, db, files, keep_requests, maintain, status, store
from birdfy_collector import settings as settings_mod
from birdfy_collector.api import BirdfyApi, Endpoints
from birdfy_collector.ids import public_id
from birdfy_collector.service import Service, maintenance_slot, next_collection
from birdfy_collector.session import SessionStore

S1 = "TESTSERIAL0001"
T0 = 1700001000
HOUR = 3600
WINDOW = 15 * 60


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Rig:
    def __init__(self, fake, http, data_dir, time_zone="UTC"):
        env = {
            "BIRDFY_COLLECTOR_BIRDFY_EMAIL": EMAIL,
            "BIRDFY_COLLECTOR_BIRDFY_PASSWORD": "password-for-tests",
            "BIRDFY_COLLECTOR_DATA_DIR": str(data_dir),
            "BIRDFY_COLLECTOR_MIN_FREE_GB": "0",
            "BIRDFY_COLLECTOR_TIME_ZONE": time_zone,
        }
        self.settings = settings_mod.load(env)
        assert not self.settings.errors
        self.fake, self.dir = fake, data_dir
        files.ensure_dirs(data_dir)
        self.db = db.connect(data_dir)
        store = SessionStore(data_dir, EMAIL)
        self.api = BirdfyApi(http, EMAIL, PASSWORD_HASH, store, Endpoints("http", fake.port))
        self.clock = Clock(T0)

    def service(self, **kwargs):
        return Service(self.settings, self.db, self.clock, kwargs.pop("api", self.api), **kwargs)

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()[0]

    def runs(self, job="collect"):
        return self.one("SELECT COUNT(*) FROM run WHERE job = ?", job)


@pytest.fixture
async def fake():
    server = await FakeBirdfy().start()
    yield server
    await server.stop()


@pytest.fixture
async def rig(fake, tmp_path):
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=LocalResolver())) as http:
        r = Rig(fake, http, tmp_path)
        yield r
        r.db.close()


def add_event(fake, serial, alarm_id, ts, labels=("House Finch (male)",), photos=1):
    """Put a visit in the cloud, newest first."""
    ms = ts * 1000
    names = [photo_name(ms, ms + n * 500, prefix=alarm_id) for n in range(photos)]
    feeder = fake.feeders[serial]
    feeder["photos"][alarm_id] = names
    feeder["events"].append(raw_event(alarm_id=alarm_id, alert_ms=ms, pic=names[0] if names else "",
                                      pictureList=",".join(names), labels=labels))
    feeder["events"].sort(key=lambda e: -e["alertTime"])


def cloud_requests(fake):
    return len(fake.requests)


def old_run(rig, job, started, finished, error=None):
    with db.tx(rig.db):
        rig.db.execute("INSERT INTO run (job, started, finished, error) VALUES (?, ?, ?, ?)",
                       (job, started, finished, error))


# --- schedule ---


async def test_overdue_collection_runs_at_startup(fake, rig):
    fake.add_feeder(S1, events=3, photos_per_event=1)
    old_run(rig, "collect", T0 - 5 * HOUR, T0 - 5 * HOUR + 60)  # a reboot after a long outage
    svc = rig.service()
    queue = svc.subscribe()
    await svc.tick()
    assert rig.runs() == 2 and rig.one("SELECT COUNT(*) FROM visit") == 3
    assert collect.last_success(rig.db) == T0
    assert queue.get_nowait() == "collected"
    await svc.tick()  # nothing is due a second later
    assert rig.runs() == 2


async def test_collection_follows_the_interval_from_the_last_start(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    svc = rig.service()
    await svc.tick()
    assert next_collection(rig.db, 60) == T0 + HOUR
    rig.clock.t = T0 + HOUR - 1
    await svc.tick()
    assert rig.runs() == 1
    rig.clock.t = T0 + HOUR
    await svc.tick()
    assert rig.runs() == 2


async def test_restart_inside_the_window_does_not_collect(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    # The last run started long ago (so one is overdue) but ended five minutes ago.
    old_run(rig, "collect", T0 - 2 * HOUR, T0 - 300)
    assert collect.next_allowed(rig.db) == T0 - 300 + WINDOW
    fresh = rig.service()  # a restarted program: nothing in memory
    await fresh.tick()
    assert rig.runs() == 1 and cloud_requests(fake) == 0
    rig.clock.t = T0 - 300 + WINDOW
    await fresh.tick()
    assert rig.runs() == 2


async def test_failed_run_does_not_stop_the_loop(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    fake.fail_pages = {"": 500}
    svc = rig.service()
    await svc.tick()
    assert rig.one("SELECT error FROM run WHERE job = 'collect'") is not None
    fake.fail_pages = {}
    rig.clock.t = T0 + HOUR
    await svc.tick()
    assert collect.last_success(rig.db) == T0 + HOUR


# --- Keep inside the window ---


async def test_keep_inside_window_waits_for_the_15_minutes(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    svc = rig.service()
    await svc.tick()  # the first collection, at T0
    pid = public_id(S1)
    add_event(fake, S1, "0001-alarm-new", T0 + 60, photos=2)

    rig.clock.t = T0 + 100
    queue = svc.subscribe()
    answer = svc.request_keep(pid, "0001-alarm-new")
    assert (answer.status, answer.message) == ("waiting", "Saved, photos kept when they arrive")
    assert queue.empty()
    before = cloud_requests(fake)
    for t in (T0 + 101, T0 + WINDOW - 1):  # inside the window: no request to Birdfy
        rig.clock.t = t
        await svc.tick()
        assert cloud_requests(fake) == before
    assert next_collection(rig.db, 60) == T0 + WINDOW  # brought forward from T0 + 1 hour

    rig.clock.t = T0 + WINDOW  # right after the window, not at the next hour
    await svc.tick()
    assert cloud_requests(fake) > before and rig.runs() == 2
    row = rig.db.execute("SELECT * FROM keep_request").fetchone()
    assert row["status"] == "done" and row["message"].startswith("Kept 2 photos, House Finch")
    assert rig.one("SELECT keep_all FROM visit WHERE alarm_id = '0001-alarm-new'") == 1
    assert rig.one("SELECT COUNT(*) FROM photo WHERE alarm_id = '0001-alarm-new' AND kept = 1") == 2
    assert [queue.get_nowait() for _ in range(2)] == ["collected", "kept"]


async def test_keep_after_the_window_collects_at_once(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    svc = rig.service()
    await svc.tick()
    add_event(fake, S1, "0001-alarm-new", T0 + HOUR - 30)
    rig.clock.t = T0 + 2000  # the window is over; the hour is not
    svc.request_keep(public_id(S1), "0001-alarm-new")
    assert next_collection(rig.db, 60) == T0 + WINDOW
    await svc.tick()
    assert rig.one("SELECT status FROM keep_request") == "done"


# --- "newest" and unknown ids (AC18) ---


async def test_newest_ignores_a_visit_after_the_press_and_a_non_bird(fake, rig):
    fake.add_feeder(S1, events=0)
    svc = rig.service()
    clock = rig.clock
    clock.t = T0 - 2 * HOUR
    await svc.tick()  # the feeder is known, nothing else
    clock.t = T0
    add_event(fake, S1, "0001-alarm-bird", T0 - 300)
    add_event(fake, S1, "0001-alarm-rock", T0 - 100, labels=())  # newer, not a bird
    add_event(fake, S1, "0001-alarm-later", T0 + 500)  # after the press
    answer = svc.request_keep(public_id(S1))
    assert answer.status == "waiting"
    clock.t = T0 + 1000
    await svc.tick()
    row = rig.db.execute("SELECT * FROM keep_request").fetchone()
    assert row["status"] == "done" and "House Finch" in row["message"]
    kept = {r[0] for r in rig.db.execute("SELECT alarm_id FROM visit WHERE keep_all = 1")}
    assert kept == {"0001-alarm-bird"}


async def test_newest_waits_for_a_collection_that_started_after_the_press(fake, rig):
    fake.add_feeder(S1, events=0)
    svc = rig.service()
    rig.clock.t = T0 - 2 * HOUR
    await svc.tick()
    store.store_event(rig.db, S1, raw_event(alarm_id="0001-alarm-bird", alert_ms=(T0 - 300) * 1000))
    rig.clock.t = T0
    svc.request_keep(public_id(S1))
    # A collection that began a moment before the press cannot answer it.
    keep_requests.settle(svc, collect.Result("ok", feeders=1), T0 - 1)
    assert rig.one("SELECT status FROM keep_request") == "waiting"
    keep_requests.settle(svc, collect.Result("ok", feeders=1), T0 + 1)
    assert rig.one("SELECT status FROM keep_request") == "done"


async def test_unknown_id_is_refused_after_a_full_collection_but_waits_after_a_failed_one(
    fake, rig
):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    svc = rig.service()
    await svc.tick()
    pid = public_id(S1)
    rig.clock.t = T0 + 10
    svc.request_keep(pid, "0001-alarm-unknown")
    queue = svc.subscribe()

    fake.fail_pages = {"": 500}  # the page cannot be read
    rig.clock.t = T0 + HOUR
    await svc.tick()
    assert rig.one("SELECT error FROM run ORDER BY id DESC LIMIT 1") is not None
    assert rig.one("SELECT status FROM keep_request") == "waiting"
    assert queue.get_nowait() == "collected" and queue.empty()

    fake.fail_pages = {}
    rig.clock.t = T0 + 2 * HOUR
    await svc.tick()
    row = rig.db.execute("SELECT status, message FROM keep_request").fetchone()
    assert row["status"] == "refused"
    assert [queue.get_nowait() for _ in range(2)] == ["collected", "kept"]


async def test_request_made_during_a_collection_is_not_refused_by_it(fake, rig):
    fake.add_feeder(S1, events=1, photos_per_event=1)
    svc = rig.service()
    await svc.tick()
    svc.request_keep(public_id(S1), "0001-alarm-unknown")  # same instant as the collection
    keep_requests.settle(svc, collect.Result("ok", feeders=1), T0)
    assert rig.one("SELECT status FROM keep_request") == "waiting"


# --- the 02:30 maintenance ---


@pytest.mark.parametrize("zone,day", [
    ("America/New_York", (2026, 3, 8)),
    ("America/New_York", (2026, 11, 1)),
    ("Europe/Berlin", (2026, 3, 29)),
    ("Europe/Berlin", (2026, 10, 25)),
])
async def test_maintenance_runs_once_on_a_clock_change_day(fake, rig, zone, day):
    tz = ZoneInfo(zone)
    svc = Service(rig.settings, rig.db, rig.clock, None)
    svc.tz = tz
    midnight = int(datetime(*day, tzinfo=tz).timestamp())
    old_run(rig, "maintain", midnight - 3600, midnight - 3000)  # yesterday's is done
    t = midnight
    while datetime.fromtimestamp(t, tz).date() == datetime(*day).date():
        rig.clock.t = t
        await svc.tick()
        t += 600
    starts = [r[0] for r in rig.db.execute(
        "SELECT started FROM run WHERE job = 'maintain' AND started >= ?", (midnight,))]
    assert len(starts) == 1
    assert starts[0] == maintenance_slot(starts[0], tz)  # 02:30, or 03:30 where it is skipped
    assert rig.one("SELECT finished FROM run WHERE job = 'maintain' AND started >= ?", midnight)


async def test_maintenance_catches_up_at_startup_and_not_twice(fake, rig):
    tz = ZoneInfo("UTC")
    day = int(datetime(2026, 6, 10, tzinfo=tz).timestamp())
    old_run(rig, "maintain", day - 86400 + 3 * 3600, day - 86400 + 3 * 3600 + 5)  # day before
    svc = rig.service(api=None)
    rig.clock.t = day + 10 * 3600  # started at ten; the 02:30 was missed
    queue = svc.subscribe()
    await svc.tick()
    assert rig.runs("maintain") == 2 and queue.get_nowait() == "maintained"
    assert os.path.exists(rig.dir / maintain.SNAPSHOT)
    rig.clock.t += 600
    await svc.tick()
    assert rig.runs("maintain") == 2


# --- status ---


async def test_status_reports_runs_backfill_and_errors(fake, rig):
    fake.add_feeder(S1, events=2, photos_per_event=1)
    assert status.get_status(rig.db, 60).last_error == "none"
    assert status.get_status(rig.db, 60).backfill_complete is False  # no feeder yet
    svc = rig.service()
    await svc.tick()
    s = status.get_status(rig.db, 60)
    assert s.last_success == T0 and s.next_collection == T0 + HOUR
    assert s.backfill_complete is True and s.safety_stop is None
    assert s.last_error == "none"
    old_run(rig, "collect", T0 + 1, T0 + 2, "could not list the feeders")
    old_run(rig, "maintain", T0 + 1, T0 + 2, "snapshot failed")
    assert status.get_status(rig.db, 60).last_error == (
        "collect: could not list the feeders; maintain: snapshot failed")
    old_run(rig, "collect", T0 + 3, T0 + 4)  # the collect job recovers
    assert status.get_status(rig.db, 60).last_error == "maintain: snapshot failed"
    old_run(rig, "maintain", T0 + 5, None, None)  # an unfinished run does not clear it
    assert status.get_status(rig.db, 60).last_error == "maintain: snapshot failed"
    with db.tx(rig.db):
        rig.db.execute("UPDATE visit SET links_checked_at = NULL")
    assert status.get_status(rig.db, 60).backfill_complete is False


async def test_status_shows_the_safety_stop(fake, rig):
    with db.tx(rig.db):
        rig.db.execute("INSERT INTO setting VALUES (?, ?)",
                       (maintain.STOP_KEY, '{"count": 3, "total": 4, "at": 1}'))
    assert status.get_status(rig.db, 60).safety_stop == {"count": 3, "total": 4, "at": 1}


# --- parts ---


def part(run, critical=False):
    return SimpleNamespace(__name__="birdfy_collector.parts.test_part", run=run, CRITICAL=critical)


async def test_a_crashing_optional_part_does_not_stop_collection(fake, rig):
    fake.add_feeder(S1, events=2, photos_per_event=1)
    starts = []

    async def crash(service):
        starts.append(1)
        raise RuntimeError("boom")

    svc = Service(rig.settings, rig.db, time.time, rig.api, parts=[part(crash)], backoff=(0.01,))
    task = asyncio.create_task(svc.run())
    for _ in range(1500):
        if collect.last_success(rig.db) and len(starts) >= 3:
            break
        await asyncio.sleep(0.02)
    svc.stop()
    assert await asyncio.wait_for(task, 10) == 0
    assert len(starts) >= 3  # restarted after each crash
    assert rig.one("SELECT COUNT(*) FROM visit") == 2 and collect.last_success(rig.db)


async def test_a_critical_part_that_fails_stops_the_program_with_exit_code_1(fake, rig):
    async def crash(service):
        raise RuntimeError("boom")

    svc = rig.service(parts=[part(crash, critical=True)])
    assert await asyncio.wait_for(svc.run(), 10) == 1


async def test_a_part_that_finishes_is_not_restarted(fake, rig):
    calls = []

    async def once(service):
        calls.append(1)

    svc = rig.service(api=None, parts=[part(once)], backoff=(0.01,))
    task = asyncio.create_task(svc.run())
    await asyncio.sleep(0.2)
    svc.stop()
    assert await asyncio.wait_for(task, 10) == 0 and calls == [1]


async def test_sigterm_stops_within_ten_seconds_and_leaves_no_temporary_file(fake, rig):
    fake.add_feeder(S1, events=2, photos_per_event=1)
    svc = Service(rig.settings, rig.db, time.time, rig.api, parts=[])
    task = asyncio.create_task(svc.run())
    await svc.started.wait()
    began = time.monotonic()
    os.kill(os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(task, 10) == 0
    assert time.monotonic() - began < 10
    assert not list(rig.dir.rglob("*.tmp"))


# --- serve ---


def test_serve_without_page_access_exits_2_naming_the_setting(tmp_path, capsys):
    env = {
        "BIRDFY_COLLECTOR_BIRDFY_EMAIL": EMAIL,
        "BIRDFY_COLLECTOR_BIRDFY_PASSWORD": "password-for-tests",
        "BIRDFY_COLLECTOR_DATA_DIR": str(tmp_path),
        "BIRDFY_COLLECTOR_TIME_ZONE": "UTC",
    }
    assert cli.main(["serve"], env=env) == 2
    assert "page_access" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())  # nothing was started or created
