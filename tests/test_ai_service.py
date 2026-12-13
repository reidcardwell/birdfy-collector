"""The AI switches, the queue and the worker, with a fake provider that records what it was
sent. No test reaches a real AI service."""

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from fake_birdfy import FakeBirdfy, LocalResolver
from test_service import S1, Rig, add_event
from test_web_access import T0, add_visit, make_service

from birdfy_collector import settings as settings_mod
from birdfy_collector import status
from birdfy_collector.ai import answer, base
from birdfy_collector.ai import service as ai
from birdfy_collector.parts import ai as ai_part

DAY = 86400
AI = {"ai_provider": "openai-compatible", "ai_url": "http://ai.example.test/v1",
      "ai_model": "model-x"}
GOOD = json.dumps({"birds": [{"species": "House Finch", "sex": "male", "confidence": 0.8,
                              "reasons": "red head"}], "no_bird": False})


class Fake:
    """Records every call. `before` runs at the moment of the call; `reply` is the text."""

    name, model = "fake", "fake-1"

    def __init__(self):
        self.calls, self.reply, self.error, self.before = [], GOOD, None, None

    async def ask(self, photos, prompt):
        self.calls.append((photos, prompt))
        if self.before:
            self.before()
        if self.error:
            raise self.error
        return self.reply


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(base, "get_provider", lambda settings: (f, None))
    return f


@pytest.fixture
def svc(tmp_path, fake):
    s = make_service(tmp_path, "proxy-header", **AI)
    yield s
    s.db.close()


def finish_backfill(svc):
    svc.db.execute("UPDATE feeder SET backfilled_at = 1")
    svc.db.execute("UPDATE visit SET links_checked_at = 1")


def unidentified(svc, alarm, ts):
    return add_visit(svc, alarm, ts, labels=(), ai_status="auto_success")


def checks(svc, where="1"):
    return [dict(r) for r in svc.db.execute(f"SELECT * FROM ai_check WHERE {where} ORDER BY id")]


def turn_on(svc, automatic=True):
    ai.set_switch(svc, ai.HELP, True)
    if automatic:
        ai.set_switch(svc, ai.AUTOMATIC, True)


async def drain(svc):
    while await ai.run_next(svc):
        pass


# --- the switches (13.1) ---


def test_both_switches_are_off_on_a_new_install(svc):
    assert not ai.switch(svc.db, ai.HELP) and not ai.switch(svc.db, ai.AUTOMATIC)
    assert not ai.help_on(svc) and not ai.automatic_on(svc)


def test_a_switch_takes_effect_in_the_same_process(svc):
    ai.set_switch(svc, ai.HELP, True)
    assert ai.help_on(svc) and not ai.automatic_on(svc)
    ai.set_switch(svc, ai.AUTOMATIC, True)
    assert ai.automatic_on(svc)
    ai.set_switch(svc, ai.HELP, False)  # automatic needs both
    assert not ai.help_on(svc) and not ai.automatic_on(svc)


def test_without_a_valid_provider_both_are_off_with_the_reason(tmp_path):
    svc = make_service(tmp_path, "proxy-header")  # no provider set up
    ai.set_switch(svc, ai.HELP, True)
    ai.set_switch(svc, ai.AUTOMATIC, True)
    assert not ai.help_on(svc) and not ai.automatic_on(svc)
    assert ai.reason(svc) == "no AI provider is set up"
    svc.db.close()


def test_turning_help_off_cancels_every_queued_check(svc):
    ids = add_visit(svc, "a1", T0), add_visit(svc, "a2", T0 + 60)
    turn_on(svc, automatic=False)
    assert ai.queue_asked(svc, ("TESTSERIAL0001", "a1")) and ai.queue_asked(svc, ("TESTSERIAL0001", "a2"))
    ai.set_switch(svc, ai.HELP, False)
    assert checks(svc) == [] and ids


# --- running checks (13.2) ---


async def test_a_check_sends_the_photos_and_stores_the_checked_answer(svc, fake):
    add_visit(svc, "a1", T0, shots=3)
    turn_on(svc, automatic=False)
    cid = ai.queue_asked(svc, ("TESTSERIAL0001", "a1"))
    await drain(svc)
    (row,) = checks(svc)
    assert row["id"] == cid and row["status"] == "done" and row["trigger"] == "asked"
    assert (row["provider"], row["model"]) == ("fake", "fake-1")
    assert json.loads(row["result_json"])["birds"][0]["species"] == "House Finch"
    (photos, prompt), = fake.calls
    assert len(photos) == 3 and prompt == answer.PROMPT


@pytest.mark.parametrize("failure", [
    base.ProviderError("no answer within 120 seconds"),
    base.ProviderError("the service refused the request"),
    RuntimeError("boom with details"),
    "not json at all",
    json.dumps({"birds": [{"species": "", "sex": "male", "confidence": 2, "reasons": "x"}],
                "no_bird": False}),
])
async def test_every_failure_is_stored_and_changes_nothing(svc, fake, failure):
    add_visit(svc, "a1", T0)
    turn_on(svc, automatic=False)
    visit = ("TESTSERIAL0001", "a1")
    before = svc.db.execute("SELECT verdict FROM visit").fetchone()[0]
    ai.queue_asked(svc, visit)
    if isinstance(failure, str):
        fake.reply = failure
    else:
        fake.error = failure
    await drain(svc)
    (row,) = checks(svc)
    assert row["status"] == "failed" and row["error"] and row["result_json"] is None
    assert "boom with details" not in row["error"]
    assert svc.db.execute("SELECT verdict FROM visit").fetchone()[0] == before
    assert svc.db.execute("SELECT COUNT(*) FROM visit_species WHERE source = 'user'").fetchone()[0] == 0


def test_a_check_left_running_by_a_restart_fails_and_is_not_retried(svc, fake):
    add_visit(svc, "a1", T0)
    svc.db.execute("INSERT INTO ai_check (serial, alarm_id, trigger, status, created_at) "
                   "VALUES ('TESTSERIAL0001', 'a1', 'auto', 'running', 1)")
    assert ai.recover(svc) == 1
    (row,) = checks(svc)
    assert row["status"] == "failed" and row["error"] == "interrupted by a restart"
    turn_on(svc)
    finish_backfill(svc)
    assert ai.queue_auto(svc) == 0  # the automatic check already happened
    assert fake.calls == []


async def test_switching_off_between_queueing_and_running_makes_no_call(svc, fake):
    add_visit(svc, "a1", T0)
    turn_on(svc, automatic=False)
    ai.queue_asked(svc, ("TESTSERIAL0001", "a1"))
    svc.db.execute("UPDATE setting SET value = '0' WHERE key = 'ai_help'")  # off, queue untouched
    await drain(svc)
    assert fake.calls == [] and checks(svc) == []


async def test_switching_off_while_the_photos_are_read_makes_no_call(svc, fake, monkeypatch):
    add_visit(svc, "a1", T0)
    turn_on(svc, automatic=False)
    ai.queue_asked(svc, ("TESTSERIAL0001", "a1"))
    real, seen = ai._allowed, []

    def allowed(service, trigger):  # the first look is before the photos are read
        seen.append(trigger)
        out = real(service, trigger)
        if len(seen) == 1:
            svc.db.execute("UPDATE setting SET value = '0' WHERE key = 'ai_help'")
        return out

    monkeypatch.setattr(ai, "_allowed", allowed)
    await drain(svc)
    assert fake.calls == [] and checks(svc) == []


async def test_the_worker_part_runs_checks_after_a_collection_and_recovers_on_start(svc, fake):
    add_visit(svc, "a1", T0)
    add_visit(svc, "a2", T0 + 60, labels=(), ai_status="auto_success")
    svc.db.execute("INSERT INTO ai_check (serial, alarm_id, trigger, status, created_at) "
                   "VALUES ('TESTSERIAL0001', 'a1', 'asked', 'running', 1)")
    finish_backfill(svc)
    turn_on(svc)
    task = asyncio.create_task(ai_part.run(svc))
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(fake.calls) >= 2:
                break
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    states = {(r["alarm_id"], r["trigger"]): r["status"] for r in checks(svc)}
    assert states[("a1", "asked")] == "failed"  # left running, so failed
    assert states[("a2", "auto")] == "done" and states[("a1", "auto")] == "done"
    assert not svc._subscribers


# --- automatic checks (13.3) ---


def test_nothing_is_queued_before_the_backfill_is_complete(svc):
    unidentified(svc, "a1", T0)
    turn_on(svc)
    assert ai.queue_auto(svc) == 0
    svc.db.execute("UPDATE feeder SET backfilled_at = 1")  # visits still unchecked for photos
    assert ai.queue_auto(svc) == 0
    finish_backfill(svc)
    assert ai.queue_auto(svc) == 1


def test_automatic_checks_need_both_switches(svc):
    unidentified(svc, "a1", T0)
    finish_backfill(svc)
    ai.set_switch(svc, ai.AUTOMATIC, True)
    assert ai.queue_auto(svc) == 0  # help is off
    ai.set_switch(svc, ai.HELP, True)
    assert ai.queue_auto(svc) == 1


@pytest.mark.parametrize("visits, queued", [(4, 4), (5, 0)])
def test_a_species_with_fewer_than_five_visits_is_checked(svc, visits, queued):
    for n in range(visits):
        add_visit(svc, f"f{n}", T0 + n * 60)
    finish_backfill(svc)
    turn_on(svc)
    assert ai.queue_auto(svc) == queued


def test_only_counted_uncorrected_visits_with_photos_are_checked_newest_first(svc):
    from birdfy_collector import store

    unidentified(svc, "old", T0)
    unidentified(svc, "new", T0 + 600)
    unidentified(svc, "fixed", T0 + 300)
    store.set_species(svc.db, ("TESTSERIAL0001", "fixed"), [("Blue Jay", "")])
    add_visit(svc, "nobird", T0 + 900, labels=(), ai_status=0)  # Birdfy says not a bird
    add_visit(svc, "nophotos", T0 + 1200, labels=(), ai_status="auto_success")
    svc.db.execute("UPDATE photo SET status = 'pending' WHERE alarm_id = 'nophotos'")
    finish_backfill(svc)
    turn_on(svc)
    assert ai.queue_auto(svc) == 2
    assert [c["alarm_id"] for c in checks(svc)] == ["new", "old"]


def test_each_visit_is_checked_automatically_once_ever(svc):
    unidentified(svc, "a1", T0)
    finish_backfill(svc)
    turn_on(svc)
    assert ai.queue_auto(svc) == 1
    assert ai.queue_auto(svc) == 0
    svc.db.execute("UPDATE ai_check SET status = 'failed'")
    assert ai.queue_auto(svc) == 0  # a failure is not retried by itself
    assert len(checks(svc)) == 1


def test_the_daily_limit_resets_at_local_midnight(tmp_path, fake):
    tz = ZoneInfo("America/Chicago")
    svc = make_service(tmp_path, "proxy-header", tz="America/Chicago", ai_daily_limit=2, **AI)
    for n in range(6):
        unidentified(svc, f"a{n}", T0 + n * 60)
    finish_backfill(svc)
    turn_on(svc)
    evening = int(datetime(2023, 11, 14, 23, 30, tzinfo=tz).timestamp())
    svc.clock.t = evening
    assert ai.queue_auto(svc) == 2 and ai.auto_used_today(svc) == 2
    assert ai.queue_auto(svc) == 0
    svc.clock.t = evening + 20 * 60  # still the same local day, though UTC has turned over
    assert ai.queue_auto(svc) == 0
    svc.clock.t = evening + 40 * 60  # after local midnight
    assert ai.auto_used_today(svc) == 0
    assert ai.queue_auto(svc) == 2
    assert len(checks(svc)) == 4
    svc.db.close()


def test_asked_checks_are_not_limited(tmp_path, fake):
    svc = make_service(tmp_path, "proxy-header", ai_daily_limit=1, **AI)
    turn_on(svc)
    for n in range(3):
        add_visit(svc, f"a{n}", T0 + n * 60)
        assert ai.queue_asked(svc, ("TESTSERIAL0001", f"a{n}"))
    assert ai.auto_used_today(svc) == 0
    svc.db.close()


def test_cancelling_automatic_checks_frees_their_place_in_the_limit(svc):
    unidentified(svc, "a1", T0)
    finish_backfill(svc)
    turn_on(svc)
    ai.queue_auto(svc)
    ai.set_switch(svc, ai.AUTOMATIC, False)
    assert checks(svc) == [] and ai.auto_used_today(svc) == 0


# --- collection (AC13, AC15) ---


@pytest.fixture
async def crig(tmp_path):
    server = await FakeBirdfy().start()
    connector = aiohttp.TCPConnector(resolver=LocalResolver())
    async with aiohttp.ClientSession(connector=connector) as http:
        r = Rig(server, http, tmp_path)
        r.settings = settings_mod.load({
            "BIRDFY_COLLECTOR_BIRDFY_EMAIL": "owner@example.com",
            "BIRDFY_COLLECTOR_BIRDFY_PASSWORD": "password-for-tests",
            "BIRDFY_COLLECTOR_DATA_DIR": str(tmp_path),
            "BIRDFY_COLLECTOR_MIN_FREE_GB": "0",
            "BIRDFY_COLLECTOR_AI_PROVIDER": AI["ai_provider"],
            "BIRDFY_COLLECTOR_AI_URL": AI["ai_url"],
            "BIRDFY_COLLECTOR_AI_MODEL": AI["ai_model"]})
        server.add_feeder(S1, events=0)
        for n in range(3):
            add_event(server, S1, f"u{n}", 1700000000 + n * 60, labels=())
        for event in server.feeders[S1]["events"]:
            event["aiRecognitionStatus"] = "auto_success"  # a bird that was not identified
        yield r
        r.db.close()
    await server.stop()


async def collect_with_worker(rig):
    svc = rig.service(parts=[ai_part])
    task = asyncio.create_task(ai_part.run(svc))
    await asyncio.sleep(0)
    try:
        result = await svc.maybe_collect()
        await asyncio.sleep(0.3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return svc, result


async def test_a_collection_of_unidentified_visits_makes_no_call_on_a_new_install(crig, fake):
    svc, result = await collect_with_worker(crig)
    assert result.status == "ok" and result.new_visits == 3
    assert status.backfill_complete(svc.db) and len(ai.candidates(svc.db)) == 3
    assert fake.calls == [] and crig.one("SELECT COUNT(*) FROM ai_check") == 0


async def test_a_failing_provider_does_not_fail_the_collection(crig, fake):
    fake.error = base.ProviderError("the service refused the request")
    ai.set_switch(crig.service(), ai.HELP, True)
    ai.set_switch(crig.service(), ai.AUTOMATIC, True)
    _, result = await collect_with_worker(crig)
    assert result.status == "ok" and result.error is None
    assert crig.one("SELECT COUNT(*) FROM ai_check WHERE status = 'failed' AND trigger = 'auto'") == 3
    assert len(fake.calls) == 3
    assert crig.one("SELECT COUNT(*) FROM photo WHERE status = 'saved'") == 3
    assert crig.one("SELECT error FROM run WHERE job = 'collect'") is None
