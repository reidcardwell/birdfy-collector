# ruff: noqa: F811, F401
"""Keep requests: what is answered at once, what waits, and what is stored."""

from zoneinfo import ZoneInfo

from factories import raw_event
from test_service import S1, T0, add_event, fake, rig

from birdfy_collector import collect, db, keep_requests, store
from birdfy_collector.ids import public_id

PID = public_id(S1)
FIRST = "0001-alarm-0000"  # the newest of three default events, at 1700000180


async def collected(fake, rig):
    fake.add_feeder(S1, events=3, photos_per_event=2)
    svc = rig.service()
    await svc.tick()
    return svc


def rows(rig):
    return rig.db.execute("SELECT * FROM keep_request ORDER BY id").fetchall()


async def test_malformed_id_and_unknown_feeder_are_refused_at_once(fake, rig):
    svc = await collected(fake, rig)
    queue = svc.subscribe()
    for bad in ("../etc/passwd", "a" * 65, "", "id with space", 12):
        answer = svc.request_keep(PID, bad)
        assert answer.status == "refused", bad
    assert svc.request_keep("nope", FIRST).status == "refused"
    assert svc.request_keep(None, FIRST).status == "refused"
    assert not [r for r in rows(rig) if r["status"] == "waiting"]
    assert all(r["alarm_id"] is None for r in rows(rig))  # nothing hostile is stored
    assert len(rows(rig)) == 5  # the unknown feeder has no row to belong to
    assert queue.qsize() == 5


async def test_stored_visit_is_kept_now_with_a_message_in_local_time(fake, rig):
    svc = await collected(fake, rig)
    svc.tz = ZoneInfo("America/New_York")  # 22:16 UTC is 17:16 local
    answer = svc.request_keep(PID, FIRST)
    assert (answer.status, answer.message) == ("done", "Kept 2 photos, House Finch 17:16")
    assert rig.one("SELECT keep_all FROM visit WHERE alarm_id = ?", FIRST) == 1
    assert rig.one("SELECT COUNT(*) FROM photo WHERE alarm_id = ? AND kept = 1", FIRST) == 2
    assert [r["status"] for r in rows(rig)] == ["done"]


async def test_message_says_so_when_photos_are_still_to_come(fake, rig):
    store.upsert_feeder(rig.db, S1, "Test Feeder")
    store.store_event(rig.db, S1, raw_event(alarm_id="x-1", alert_ms=T0 * 1000))  # photo pending
    svc = rig.service(api=None)
    answer = svc.request_keep(PID, "x-1")
    assert answer.status == "done"
    assert answer.message.endswith("more photos will be kept when they arrive")


async def test_other_requests_wait_and_a_repeat_adds_no_row(fake, rig):
    svc = await collected(fake, rig)
    first = svc.request_keep(PID, "0001-alarm-future")
    again = svc.request_keep(PID, "0001-alarm-future")
    assert first.status == again.status == "waiting"
    assert first.message == again.message == "Saved, photos kept when they arrive"
    assert first.request_id == again.request_id and len(rows(rig)) == 1
    newest = svc.request_keep(PID)  # "newest" waits even though visits are stored
    assert newest.status == "waiting" and len(rows(rig)) == 2
    svc.request_keep(PID)
    assert len(rows(rig)) == 2


async def test_twenty_waiting_requests_is_the_limit_for_a_feeder(fake, rig):
    svc = await collected(fake, rig)
    for i in range(20):
        assert svc.request_keep(PID, f"future-{i}").status == "waiting"
    assert svc.request_keep(PID, "future-20").status == "refused"
    assert svc.request_keep(PID, "future-3").status == "waiting"  # a repeat is not a new one
    assert len([r for r in rows(rig) if r["status"] == "waiting"]) == 20


async def test_newest_result_per_feeder_survives_a_restart(fake, rig):
    svc = await collected(fake, rig)
    svc.request_keep(PID, "bad id")
    rig.clock.t += 5
    answer = svc.request_keep(PID, FIRST)
    rig.db.close()
    rig.db = db.connect(rig.dir)  # a restart: only the file is left
    last = keep_requests.last_results(rig.db)
    assert list(last) == [PID]
    assert (last[PID]["status"], last[PID]["message"]) == ("done", answer.message)


async def test_a_named_visit_that_arrives_is_kept_even_without_a_covering_collection(
    fake, rig
):
    svc = await collected(fake, rig)
    rig.clock.t = T0 + 50
    svc.request_keep(PID, "0001-alarm-late")
    add_event(fake, S1, "0001-alarm-late", T0 + 40)
    rig.clock.t = T0 + 900
    await svc.tick()
    assert rig.one("SELECT status FROM keep_request WHERE alarm_id = '0001-alarm-late'") == "done"


async def test_a_visit_that_cannot_be_read_yet_keeps_its_request_waiting(fake, rig):
    """With one odd event the collection succeeds, and with a changed format it fails: in
    both cases Birdfy does know the visit, so the Keep must not be refused."""
    svc = await collected(fake, rig)
    events = fake.feeders[S1]["events"]
    add_event(fake, S1, "0001-alarm-0099", T0 + 60)
    odd = next(e for e in events if e["alarmId"] == "0001-alarm-0099")
    good = odd.pop("alertTime")
    svc.clock.t = T0 + 120
    assert svc.request_keep(PID, "0001-alarm-0099").status == "waiting"
    svc.clock.t = T0 + 3600
    await svc.tick()
    assert collect.last_success(rig.db) == T0 + 3600 and rows(rig)[0]["status"] == "waiting"
    others = [(e, e.pop("alertTime")) for e in events if e is not odd]
    svc.clock.t = T0 + 7200
    await svc.tick()
    assert collect.last_success(rig.db) == T0 + 3600 and rows(rig)[0]["status"] == "waiting"
    for e, when in [*others, (odd, good)]:
        e["alertTime"] = when
    svc.clock.t = T0 + 10800
    await svc.tick()
    assert rows(rig)[0]["status"] == "done"
