"""The AI parts of the page: the switches, Ask AI, the suggestion and Accept. Every test sends
real requests to the app and checks the page, the database and what the fake provider was sent."""

import json
import re

import pytest
from test_ai_service import AI, GOOD, Fake
from test_web_access import HEADER, ORIGIN, SECRET, T0, add_visit, make_service

from birdfy_collector import store
from birdfy_collector.ai import base
from birdfy_collector.ai import service as ai
from birdfy_collector.web.app import create_app

ME = {HEADER: SECRET, "Origin": ORIGIN}
VISIT = ("TESTSERIAL0001", "v1")


class Rig:
    def __init__(self, client, svc, fake):
        self.client, self.svc, self.fake = client, svc, fake

    async def post(self, path, body, headers=ME):
        resp = await self.client.post(path, json=body, headers=headers)
        return resp.status, await resp.json()

    async def page(self):
        resp = await self.client.get("/", headers={HEADER: SECRET})
        assert resp.status == 200
        return await resp.text()

    async def run(self):
        while await ai.run_next(self.svc):
            pass

    def count(self, sql="1"):
        return self.svc.db.execute(f"SELECT COUNT(*) FROM ai_check WHERE {sql}").fetchone()[0]

    def user_rows(self):
        return self.svc.db.execute(
            "SELECT species, sex FROM visit_species WHERE source = 'user' ORDER BY species"
        ).fetchall()


def article(page):
    return re.search(r'<article class="visit".*?</article>', page, re.DOTALL).group(0)


def settings_section(page):
    return re.search(r'<div class="ai-settings">.*?</section>', page, re.DOTALL).group(0)


@pytest.fixture
async def rig(aiohttp_client, tmp_path, monkeypatch):
    fake = Fake()
    monkeypatch.setattr(base, "get_provider", lambda settings: (fake, None))
    svc = make_service(tmp_path, "proxy-header", **AI)
    ids = add_visit(svc, "v1", T0, labels=("House Finch (male)",))
    r = Rig(await aiohttp_client(create_app(svc)), svc, fake)
    r.ids = ids
    yield r
    svc.db.close()


async def switch_on(rig):
    assert (await rig.post("/actions/ai/switch", {"switch": "ai_help", "on": True}))[0] == 200


# --- off by default (AC13) ---


async def test_a_new_install_shows_no_ai_button_and_the_routes_refuse(rig):
    page = await rig.page()
    for word in ("ask-ai", "accept-ai", "ai-box", "AI suggests"):
        assert word not in page
    assert 'data-switch="ai_help"' in page and "checked" not in settings_section(page)
    for path, body in (("ask", {"visit": rig.ids[0]}), ("status", {"visit": rig.ids[0]}),
                       ("accept", {"visit": rig.ids[0], "check": 1})):
        status, answer = await rig.post(f"/actions/ai/{path}", body)
        assert status == 409 and answer["message"] == "AI help is off."
    assert rig.count() == 0 and rig.fake.calls == []


async def test_switches_take_effect_at_once_in_either_direction(rig):
    await switch_on(rig)
    assert "ask-ai" in await rig.page()
    status, answer = await rig.post("/actions/ai/switch", {"switch": "ai_help", "on": False})
    assert status == 200 and answer["ai_help"] is False
    assert "ask-ai" not in await rig.page()
    assert (await rig.post("/actions/ai/ask", {"visit": rig.ids[0]}))[0] == 409
    assert rig.fake.calls == []


async def test_a_switch_needs_a_real_name_and_a_boolean(rig):
    for body in ({"switch": "ai_x", "on": True}, {"switch": "ai_help", "on": "yes"}, {}):
        assert (await rig.post("/actions/ai/switch", body))[0] == 400
    assert rig.svc.db.execute("SELECT COUNT(*) FROM setting WHERE key LIKE 'ai_%'").fetchone()[0] == 0


async def test_switches_cannot_be_changed_without_the_write_checks(rig):
    resp = await rig.client.post("/actions/ai/switch", json={"switch": "ai_help", "on": True},
                                 headers={HEADER: SECRET})  # no Origin
    assert resp.status == 403
    assert not ai.switch(rig.svc.db, ai.HELP)


async def test_turning_ai_off_hides_suggestions_but_keeps_accepted_corrections(rig):
    await switch_on(rig)
    await rig.post("/actions/ai/ask", {"visit": rig.ids[0]})
    await rig.run()
    _, check = ai.latest(rig.svc.db, VISIT)
    assert (await rig.post("/actions/ai/accept", {"visit": rig.ids[0], "check": check["id"]}))[0] == 200
    await rig.post("/actions/ai/switch", {"switch": "ai_help", "on": False})
    page = await rig.page()
    assert "AI suggests" not in page and "ask-ai" not in page
    assert store.effective_species(rig.svc.db, VISIT) == [("House Finch", "male")]
    assert rig.user_rows()
    assert "Birdfy said" in page


# --- asking and accepting (AC15) ---


async def test_a_suggestion_changes_nothing_until_it_is_accepted(rig):
    rig.fake.reply = json.dumps({"birds": [{"species": "Purple Finch", "sex": "female",
                                            "confidence": 0.72, "reasons": "streaked breast"}],
                                 "no_bird": False})
    await switch_on(rig)
    status, answer = await rig.post("/actions/ai/ask", {"visit": rig.ids[0]})
    assert status == 200
    assert "Waiting for the AI provider" in await rig.page()
    assert rig.fake.calls == []  # queued only
    await rig.run()
    (photos, _), = rig.fake.calls
    assert len(photos) == 2
    page = article(await rig.page())
    assert "Purple Finch (female)" in page and "72% sure: streaked breast" in page
    assert "fake, fake-1" in page and "Ask AI again" in page
    assert store.effective_species(rig.svc.db, VISIT) == [("House Finch", "male")]
    assert rig.user_rows() == [] and rig.svc.db.execute("SELECT verdict FROM visit").fetchone()[0] is None
    queue = rig.svc.subscribe()
    _, check = ai.latest(rig.svc.db, VISIT)
    status, answer = await rig.post("/actions/ai/accept", {"visit": rig.ids[0], "check": check["id"]})
    assert status == 200 and answer["species"] == "Purple Finch (female)"
    assert answer["corrected"] is True and answer["original"] == "House Finch (male)"
    assert store.effective_species(rig.svc.db, VISIT) == [("Purple Finch", "female")]
    assert queue.get_nowait() == "corrected"
    assert "Accepted." in await rig.page()


async def test_an_unknown_sex_is_saved_as_not_stated_and_no_bird_as_not_a_bird(rig):
    await switch_on(rig)
    rig.fake.reply = json.dumps({"birds": [{"species": "Blue Jay", "sex": "unknown",
                                            "confidence": 1, "reasons": "crest"}], "no_bird": False})
    await rig.post("/actions/ai/ask", {"visit": rig.ids[0]})
    await rig.run()
    _, check = ai.latest(rig.svc.db, VISIT)
    await rig.post("/actions/ai/accept", {"visit": rig.ids[0], "check": check["id"]})
    assert store.effective_species(rig.svc.db, VISIT) == [("Blue Jay", "")]
    rig.fake.reply = json.dumps({"birds": [], "no_bird": True})
    await rig.post("/actions/ai/ask", {"visit": rig.ids[0]})
    await rig.run()
    _, check = ai.latest(rig.svc.db, VISIT)
    status, answer = await rig.post("/actions/ai/accept", {"visit": rig.ids[0], "check": check["id"]})
    assert status == 200 and answer["species"] == "Not a bird"
    assert not store.is_counted(rig.svc.db, VISIT)


async def test_accept_needs_a_finished_check_of_that_visit(rig):
    other = add_visit(rig.svc, "v2", T0 + 600)
    await switch_on(rig)
    await rig.post("/actions/ai/ask", {"visit": rig.ids[0]})
    waiting = ai.latest(rig.svc.db, VISIT)[0]["id"]
    await rig.post("/actions/ai/ask", {"visit": other[0]})
    await rig.run()
    done_elsewhere = ai.latest(rig.svc.db, ("TESTSERIAL0001", "v2"))[0]["id"]
    rig.svc.db.execute("UPDATE ai_check SET status = 'failed' WHERE id = ?", (waiting,))
    for body in ({"visit": rig.ids[0], "check": waiting},  # failed
                 {"visit": rig.ids[0], "check": done_elsewhere},  # someone else's
                 {"visit": rig.ids[0], "check": 999}, {"visit": rig.ids[0]},
                 {"visit": rig.ids[0], "check": True}):
        status, _ = await rig.post("/actions/ai/accept", body)
        assert status in (400, 409)
    assert rig.user_rows() == []


async def test_a_queued_check_cannot_be_accepted(rig):
    await switch_on(rig)
    await rig.post("/actions/ai/ask", {"visit": rig.ids[0]})
    queued = ai.latest(rig.svc.db, VISIT)[0]["id"]
    assert (await rig.post("/actions/ai/accept", {"visit": rig.ids[0], "check": queued}))[0] == 409
    assert rig.user_rows() == []


async def test_asking_twice_while_waiting_and_asking_without_photos_are_refused(rig):
    await switch_on(rig)
    assert (await rig.post("/actions/ai/ask", {"visit": rig.ids[0]}))[0] == 200
    assert (await rig.post("/actions/ai/ask", {"visit": rig.ids[0]}))[0] == 409
    assert rig.count() == 1
    rig.svc.db.execute("UPDATE photo SET status = 'pending'")
    await rig.run()
    rig.svc.db.execute("DELETE FROM ai_check")
    assert (await rig.post("/actions/ai/ask", {"visit": rig.ids[0]}))[0] == 409
    assert (await rig.post("/actions/ai/ask", {"visit": 99999}))[0] == 404


@pytest.mark.parametrize("failure, shown", [
    (base.ProviderError("no answer within 120 seconds"), "no answer within 120 seconds"),
    (base.ProviderError("the service refused the request"), "the service refused"),
    (RuntimeError("secret detail"), "internal error: RuntimeError"),
    ("this is not json", "not in the expected format"),
])
async def test_a_failed_check_is_shown_as_failed_with_a_way_to_ask_again(rig, failure, shown):
    await switch_on(rig)
    if isinstance(failure, str):
        rig.fake.reply = failure
    else:
        rig.fake.error = failure
    await rig.post("/actions/ai/ask", {"visit": rig.ids[0]})
    await rig.run()
    page = article(await rig.page())
    assert "AI check failed" in page and shown in page and "secret detail" not in page
    assert "Ask AI again" in page and "accept-ai" not in page
    assert store.effective_species(rig.svc.db, VISIT) == [("House Finch", "male")]
    rig.fake.error, rig.fake.reply = None, GOOD  # asking again works
    assert (await rig.post("/actions/ai/ask", {"visit": rig.ids[0]}))[0] == 200
    await rig.run()
    assert "AI suggests" in article(await rig.page()) and rig.count("status = 'failed'") == 1


# --- the settings panel ---


async def test_the_panel_names_where_photos_go_and_counts_todays_automatic_checks(rig):
    await switch_on(rig)
    text = settings_section(await rig.page())
    assert "http://ai.example.test/v1" in text and "model-x" in text
    assert "Automatic checks used today: 0 of 25" in text and 'id="ai-test"' in text
    rig.svc.db.execute("INSERT INTO ai_check (serial, alarm_id, trigger, status, created_at) "
                       "VALUES ('TESTSERIAL0001', 'v1', 'auto', 'failed', ?)", (T0,))
    assert "Automatic checks used today: 1 of 25" in settings_section(await rig.page())


async def test_the_panel_disables_the_switches_and_says_why_without_a_provider(
        aiohttp_client, tmp_path):
    svc = make_service(tmp_path, "proxy-header", ai_provider="anthropic")  # no key
    add_visit(svc, "v1", T0)
    client = await aiohttp_client(create_app(svc))
    ai.set_switch(svc, ai.HELP, True)  # even if somehow stored
    page = await (await client.get("/", headers={HEADER: SECRET})).text()
    text = settings_section(page)
    assert text.count("disabled") == 2 and "checked" not in text
    assert "AI is unavailable" in text and "needs an API key" in text
    assert "ask-ai" not in page and 'id="ai-test"' not in text
    status = (await client.post("/actions/ai/switch", json={"switch": "ai_help", "on": True},
                                headers=ME)).status
    assert status == 409
    resp = await client.post("/actions/ai/test", json={}, headers=ME)
    assert resp.status == 502 and "not usable" in (await resp.json())["message"]
    svc.db.close()


async def test_the_test_button_sends_only_the_bundled_sample(rig):
    status, answer = await rig.post("/actions/ai/test", {})
    assert status == 200 and answer["worked"] is True
    (photos, _), = rig.fake.calls
    assert len(photos) == 1 and photos[0] == ai.SAMPLE.read_bytes()
    rig.fake.reply = "nonsense"
    status, answer = await rig.post("/actions/ai/test", {})
    assert status == 502 and "expected format" in answer["message"]
    assert rig.count() == 0
