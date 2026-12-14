"""Keep, corrections, the feeder panel, the settings panel and the safety-stop button, all
through real requests to the app, checked against the database, the files and the answer."""

import re

import pytest
from factories import SERIAL
from test_web_access import (  # noqa: F401  (make_site and site are fixtures)
    HEADER,
    ORIGIN,
    SECRET,
    T0,
    add_visit,
    make_service,
    make_site,
    site,
)

from birdfy_collector import files, keep, maintain, store
from birdfy_collector.web.app import create_app

DAY = 86400
NOW = T0 + 30 * DAY
ME = {HEADER: SECRET, "Origin": ORIGIN}


class Rig:
    def __init__(self, client, svc):
        self.client, self.svc = client, svc

    async def post(self, path, body, headers=ME):
        resp = await self.client.post(path, json=body, headers=headers)
        return resp.status, await resp.json()

    async def page(self, query=""):
        resp = await self.client.get("/" + query, headers={HEADER: SECRET})
        assert resp.status == 200
        return await resp.text()

    def where(self, pid):
        """(in photos/kept, in photos/unkept) for one photo."""
        row = self.svc.db.execute(keep.ROWS + "WHERE p.id = ?", (pid,)).fetchone()
        return tuple(files.photo_path(self.svc.settings.data_dir, row["public_id"], row["alarm_id"],
                                      row["filename"], kept).exists() for kept in (True, False))

    def photo(self, pid):
        return self.svc.db.execute("SELECT * FROM photo WHERE id = ?", (pid,)).fetchone()


def section(page, name):
    return re.search(rf'<section class="panel {name}">.*?</section>', page, re.DOTALL).group(0)


def feeder_panel(page):
    return section(page, "feeder")


@pytest.fixture
async def rig(aiohttp_client, tmp_path):
    svc = make_service(tmp_path, "proxy-header", clock=None)
    svc.clock.t = NOW
    client = await aiohttp_client(create_app(svc))
    yield Rig(client, svc)
    svc.db.close()


# --- Keep (AC6) ---


async def test_keeping_one_photo_moves_only_that_file(rig):
    a, b = add_visit(rig.svc, "v1", T0 + 25 * DAY)
    queue = rig.svc.subscribe()
    status, answer = await rig.post("/actions/keep", {"photos": [a]})
    assert status == 200 and answer["kept"] == [a] and answer["refused"] == []
    assert answer["message"] == "Kept 1 photo."
    assert answer["photos"][str(a)] == {"kept": True, "expired": False, "label": "Kept"}
    assert rig.where(a) == (True, False) and rig.where(b) == (False, True)
    assert rig.photo(a)["kept"] == 1 and rig.photo(b)["kept"] == 0
    assert queue.get_nowait() == "kept"


async def test_the_single_photo_view_has_a_keep_button_that_shows_the_photo_state(rig):
    a, b = add_visit(rig.svc, "v1", T0 + 25 * DAY)

    async def view(pid):
        return await (await rig.client.get(f"/view/{pid}", headers={HEADER: SECRET})).text()

    button = f'<button type="button" id="keep" data-photo="{a}" data-kept="%s" data-url="../actions/keep">%s</button>'
    page = await view(a)
    assert button % (0, "Keep") in page and 'id="message"' in page
    assert 'src="../static/app.js"' in page and 'src="../static/view.js"' in page
    await rig.post("/actions/keep", {"photos": [a]})
    assert button % (1, "Remove Keep") in await view(a)
    assert '<span id="keep-label">Kept</span>' in await view(a)
    assert 'data-kept="0"' in await view(b)  # the other photo of the visit is untouched
    js = await (await rig.client.get("/static/view.js", headers={HEADER: SECRET})).text()
    assert "window.pageFetch(btn.dataset.url" in js and "focus(" not in js


async def test_keeping_a_selection_moves_every_chosen_file_and_no_other(rig):
    one = add_visit(rig.svc, "v1", T0 + 25 * DAY)
    two = add_visit(rig.svc, "v2", T0 + 26 * DAY)
    status, answer = await rig.post("/actions/keep", {"photos": [one[0], two[1], one[0]]})
    assert status == 200 and sorted(answer["kept"]) == sorted([one[0], two[1]])
    assert answer["message"] == "Kept 2 photos."
    assert [rig.where(p) for p in (*one, *two)] == [
        (True, False), (False, True), (False, True), (True, False)]


async def test_keeping_a_whole_visit_moves_all_its_files_and_keeps_later_photos(rig):
    a, b = add_visit(rig.svc, "v1", T0 + 25 * DAY)
    (other,) = add_visit(rig.svc, "v2", T0 + 26 * DAY, shots=1)
    status, answer = await rig.post("/actions/keep", {"visit": b})  # any photo names its visit
    assert status == 200 and sorted(answer["kept"]) == sorted([a, b])
    assert rig.where(a) == (True, False) and rig.where(b) == (True, False)
    assert rig.where(other) == (False, True)
    assert rig.svc.db.execute("SELECT keep_all FROM visit WHERE alarm_id = 'v1'").fetchone()[0] == 1


async def test_remove_keep_for_a_photo_and_a_visit_moves_files_back(rig):
    a, b = add_visit(rig.svc, "v1", T0 + 25 * DAY)
    await rig.post("/actions/keep", {"visit": a})
    status, answer = await rig.post("/actions/keep", {"photos": [a], "keep": False})
    assert status == 200 and answer["kept"] == [a] and "Removed Keep from 1 photo" in answer["message"]
    assert rig.where(a) == (False, True) and rig.where(b) == (True, False)
    status, answer = await rig.post("/actions/keep", {"visit": a, "keep": False})
    assert rig.where(b) == (False, True)
    assert rig.svc.db.execute("SELECT keep_all FROM visit WHERE alarm_id = 'v1'").fetchone()[0] == 0


async def test_an_expired_photo_is_refused_with_a_message_and_the_rest_are_kept(rig):
    a, b = add_visit(rig.svc, "v1", T0)
    rig.svc.db.execute("UPDATE photo SET deleted_at = ? WHERE id = ?", (NOW, b))
    status, answer = await rig.post("/actions/keep", {"photos": [a, b]})
    assert status == 200 and answer["kept"] == [a] and answer["refused"] == [b]
    assert answer["message"] == "Kept 1 photo. 1 photo could not be changed because it had already expired."
    assert answer["photos"][str(b)]["label"] == "Expired" and answer["photos"][str(b)]["expired"]
    assert rig.photo(b)["kept"] == 0 and rig.photo(a)["kept"] == 1
    status, answer = await rig.post("/actions/keep", {"visit": a})
    assert answer["refused"] == [b] and "already expired" in answer["message"]


async def test_unknown_ids_are_404_and_change_nothing(rig):
    a, _ = add_visit(rig.svc, "v1", T0 + 25 * DAY)
    status, answer = await rig.post("/actions/keep", {"photos": [a, 99999]})
    assert status == 404 and "not found" in answer["message"]
    assert rig.photo(a)["kept"] == 0 and rig.where(a) == (False, True)
    assert (await rig.post("/actions/keep", {"visit": 99999}))[0] == 404
    assert (await rig.post("/actions/correct", {"visit": 99999, "mode": "not_bird"}))[0] == 404


async def test_a_selection_is_limited_to_500_and_bad_bodies_are_refused(rig):
    a, _ = add_visit(rig.svc, "v1", T0 + 25 * DAY)
    status, answer = await rig.post("/actions/keep", {"photos": [a] * 501})
    assert status == 400 and "at most 500" in answer["message"]
    assert (await rig.post("/actions/keep", {"photos": [a] * 500}))[0] == 200
    for bad in ({}, {"photos": []}, {"photos": ["1"]}, {"photos": [True]}, {"photos": [a], "keep": "yes"},
                {"photos": [-1]}, {"photos": [10**30]}, [1]):
        assert (await rig.post("/actions/keep", bad))[0] == 400, bad
    resp = await rig.client.post("/actions/keep", data="not json", headers=ME)
    assert resp.status == 400 and "JSON" in (await resp.json())["message"]


# --- corrections (AC12) ---


async def test_a_correction_changes_the_species_filter_shows_the_original_and_can_be_undone(rig):
    a, _ = add_visit(rig.svc, "v1", T0 + 25 * DAY, labels=("House Finch (male)",))
    queue = rig.svc.subscribe()
    status, answer = await rig.post("/actions/correct", {
        "visit": a, "mode": "species", "species": [{"species": "Purple Finch", "sex": "male"}]})
    assert status == 200 and answer["species"] == "Purple Finch (male)"
    assert answer["corrected"] and answer["original"] == "House Finch (male)"
    assert queue.get_nowait() == "corrected"
    page = await rig.page("?species=Purple+Finch")
    assert page.count("<article") == 1
    assert 'Birdfy said: <span>House Finch (male)</span>' in page
    assert "<article" not in await rig.page("?species=House+Finch")

    status, answer = await rig.post("/actions/correct", {"visit": a, "mode": "birdfy"})
    assert status == 200 and answer["species"] == "House Finch (male)" and not answer["corrected"]
    assert queue.get_nowait() == "corrected"
    assert (await rig.page("?species=House+Finch")).count("<article") == 1
    assert "<article" not in await rig.page("?species=Purple+Finch")
    row = rig.svc.db.execute("SELECT verdict FROM visit WHERE alarm_id = 'v1'").fetchone()
    assert row[0] is None  # Birdfy's rows were never touched
    assert rig.svc.db.execute(
        "SELECT COUNT(*) FROM visit_species WHERE source = 'birdfy'").fetchone()[0] == 1


async def test_several_species_and_not_a_bird_and_the_original_beside_it(rig):
    a, _ = add_visit(rig.svc, "v1", T0 + 25 * DAY)
    status, answer = await rig.post("/actions/correct", {"visit": a, "mode": "species", "species": [
        {"species": "  Blue Jay ", "sex": ""}, {"species": "Downy Woodpecker", "sex": "female"}]})
    assert status == 200 and answer["species"] == "Blue Jay, Downy Woodpecker (female)"
    status, answer = await rig.post("/actions/correct", {"visit": a, "mode": "not_bird"})
    assert answer["species"] == "Not a bird" and answer["original"] == "House Finch (male)"
    assert "<article" in await rig.page("?species=_notbird")
    view = await (await rig.client.get(f"/view/{a}", headers={HEADER: SECRET})).text()
    assert "Birdfy said: <span>House Finch (male)</span>" in view


async def test_typed_species_are_trimmed_checked_and_escaped_on_the_page(rig):
    a, _ = add_visit(rig.svc, "v1", T0 + 25 * DAY)
    evil = '<script>alert("x")</script>'
    status, _ = await rig.post("/actions/correct", {
        "visit": a, "mode": "species", "species": [{"species": f"  {evil}  ", "sex": ""}]})
    assert status == 200
    stored = rig.svc.db.execute("SELECT species FROM visit_species WHERE source = 'user'").fetchone()[0]
    assert stored == evil  # trimmed, kept as typed
    for page in (await rig.page(), await rig.page("?species=" + "%3Cscript%3Ealert%28%22x%22%29%3C%2Fscript%3E")):
        assert evil not in page and "&lt;script&gt;" in page
    view = await (await rig.client.get(f"/view/{a}", headers={HEADER: SECRET})).text()
    assert evil not in view


async def test_species_names_and_sexes_are_validated(rig):
    a, _ = add_visit(rig.svc, "v1", T0 + 25 * DAY)

    async def send(species):
        return (await rig.post("/actions/correct", {"visit": a, "mode": "species", "species": species}))[0]

    assert await send([{"species": "x" * 80, "sex": ""}]) == 200
    assert await send([{"species": "x" * 81, "sex": ""}]) == 400
    assert await send([{"species": "   ", "sex": ""}]) == 400
    assert await send([{"species": "Bad\x00Name", "sex": ""}]) == 400
    assert await send([{"species": "Finch", "sex": "other"}]) == 400
    assert await send([{"species": 5, "sex": ""}]) == 400
    assert await send([]) == 400 and await send("Finch") == 400
    assert await send([{"species": f"Bird {n}", "sex": ""} for n in range(11)]) == 400
    assert (await rig.post("/actions/correct", {"visit": a, "mode": "other"}))[0] == 400
    names = [r[0] for r in rig.svc.db.execute("SELECT species FROM visit_species WHERE source = 'user'")]
    assert names == ["x" * 80]  # a refused request changed nothing after the good one


# --- the feeder panel (AC26) ---


def hourly(svc, first, last, step=3600, **values):
    for ts in range(first, last + 1, step):
        store.save_feeder_status(svc.db, SERIAL, ts, now=ts, **values)


async def test_feeder_panel_shows_current_values_with_their_time_and_a_chart_with_gaps(rig):
    add_visit(rig.svc, "v1", T0 + 25 * DAY)
    hourly(rig.svc, NOW - 12 * DAY, NOW - 12 * DAY + 5 * 3600, battery=40, charging=0,
           wifi_signal=-70, connected=1)
    hourly(rig.svc, NOW - 3600, NOW - 3600, battery=87, charging=1, wifi_signal=-55, connected=1)
    store.save_feeder_status(rig.svc.db, SERIAL, NOW - 7200, battery=85, charging=1, wifi_signal=-56,
                             connected=1, now=NOW - 7200)
    panel = feeder_panel(await rig.page())
    assert "<dt>Battery</dt><dd>87%</dd>" in panel and "<dt>Charging</dt><dd>yes</dd>" in panel
    assert "<dt>Signal</dt><dd>-55</dd>" in panel and "<dt>Connection</dt><dd>connected</dd>" in panel
    assert "<dt>Read at</dt><dd>2026-" not in panel  # the clock here is in 2023
    assert re.search(r"<dt>Read at</dt><dd>2023-12-\d\d \d\d:\d\d</dd>", panel)
    assert panel.count("<polyline") == 2  # the days with no rows leave a gap
    assert "<svg" in panel and "<img" not in panel


async def test_a_refused_read_says_not_available_on_this_account_and_never_an_old_value(rig):
    add_visit(rig.svc, "v1", T0 + 25 * DAY)
    hourly(rig.svc, NOW - 5 * DAY, NOW - 5 * DAY + 3 * 3600, battery=64, charging=1,
           wifi_signal=-60, connected=1)
    store.feeder_status_failed(rig.svc.db, SERIAL, "not_allowed", now=NOW)
    panel = feeder_panel(await rig.page())
    assert "not available on this account" in panel
    assert "<dt>Battery</dt>" not in panel and "64%" not in panel and "0%</dd>" not in panel
    assert panel.count("<polyline") == 1  # earlier rows still draw


@pytest.mark.parametrize("state", ["unavailable", "unsupported"])
async def test_a_failed_read_or_unsupported_model_says_not_available(rig, state):
    add_visit(rig.svc, "v1", T0 + 25 * DAY)
    hourly(rig.svc, NOW - 5 * DAY, NOW - 5 * DAY + 3 * 3600, battery=64, charging=1,
           wifi_signal=-60, connected=1)
    store.feeder_status_failed(rig.svc.db, SERIAL, state, now=NOW)
    panel = feeder_panel(await rig.page())
    assert "Status: not available</p>" in panel and "on this account" not in panel
    assert "<dt>Battery</dt>" not in panel and "64%" not in panel
    assert panel.count("<polyline") == 1


async def test_a_missing_battery_value_is_not_shown_as_zero(rig):
    add_visit(rig.svc, "v1", T0 + 25 * DAY)
    store.save_feeder_status(rig.svc.db, SERIAL, NOW - 3600, battery=None, charging=None,
                             wifi_signal=None, connected=1, now=NOW - 3600)
    panel = feeder_panel(await rig.page())
    assert "<dt>Battery</dt><dd>not available</dd>" in panel
    assert "<dt>Charging</dt><dd>not available</dd>" in panel
    assert "<dt>Signal</dt><dd>not available</dd>" in panel
    assert "<dd>0%</dd>" not in panel and "<polyline" not in panel and "<circle" not in panel


async def test_a_feeder_never_read_says_so_and_a_lone_row_is_a_dot(rig):
    add_visit(rig.svc, "v1", T0 + 25 * DAY)
    assert "Status: not read yet" in feeder_panel(await rig.page())
    store.save_feeder_status(rig.svc.db, SERIAL, NOW - 3600, battery=50, charging=0, wifi_signal=-60,
                             connected=1, now=NOW - 3600)
    panel = feeder_panel(await rig.page())
    assert panel.count("<circle") == 1 and "<polyline" not in panel


# --- the settings panel (AC5, AC9) ---


async def test_low_disk_error_is_shown_in_full_in_the_settings_panel(rig):
    add_visit(rig.svc, "v1", T0 + 25 * DAY)
    message = "disk space is low: 1.0 GB free, 5 GB required"
    rig.svc.db.execute("INSERT INTO run (job, started, finished, error) VALUES ('collect', ?, ?, ?)",
                       (NOW - 600, NOW - 590, message))
    panel = section(await rig.page(), "settings")
    assert f'<p class="error" role="alert">Last error: collect: {message}</p>' in panel
    assert "Delete expired photos now" not in panel


async def test_settings_panel_shows_times_backfill_counts_and_disk_use(rig):
    a, _ = add_visit(rig.svc, "v1", T0 + 25 * DAY)
    add_visit(rig.svc, "v2", T0 + 26 * DAY, shots=1)
    keep.keep_photos(rig.svc.db, rig.svc.settings.data_dir, [a])
    rig.svc.db.execute("INSERT INTO run (job, started, finished) VALUES ('collect', ?, ?)",
                       (NOW - 7200, NOW - 7100))
    panel = section(await rig.page(), "settings")
    assert re.search(r"<dt>Last collection</dt><dd>2023-\d\d-\d\d \d\d:\d\d</dd>", panel)
    assert re.search(r"<dt>Next collection</dt><dd>(Due now|2023-)", panel)
    assert "<dt>Backfill</dt><dd>0 of 1 feeders read; 2 visits still to check for photos</dd>" in panel
    assert "<dt>Photos: Kept</dt><dd>1</dd>" in panel and "<dt>Photos: Unmarked</dt><dd>2</dd>" in panel
    assert re.search(r"<dt>Disk used by photos</dt><dd>0\.00 GB \(\d+\.\d GB free\)</dd>", panel)
    assert "No errors." in panel


@pytest.fixture
async def stopped(aiohttp_client, tmp_path):
    """Three old unmarked visits (6 photos), one recent and one old but kept, then a run that
    finds more than a quarter of the unmarked photos expired."""
    svc = make_service(tmp_path, "proxy-header", clock=None, keep_unmarked_days=30)
    svc.clock.t = T0 + 40 * DAY
    client = await aiohttp_client(create_app(svc))
    rig = Rig(client, svc)
    rig.old = [p for n in (1, 2, 3) for p in add_visit(svc, f"o{n}", T0 + n * 60)]
    rig.recent = add_visit(svc, "r1", T0 + 39 * DAY)
    rig.kept = add_visit(svc, "k1", T0 + 60)
    keep.keep_visit(svc.db, svc.settings.data_dir, SERIAL, "k1")
    yield rig
    svc.db.close()


def stop_now(rig):
    result = maintain.delete_expired(rig.svc.db, rig.svc.settings.data_dir, 30,
                                     now=int(rig.svc.clock()))
    assert result.stopped and result.deleted == 0


async def test_delete_button_is_absent_without_a_stop_and_present_with_one(stopped):
    page = await stopped.page()
    assert "Delete expired photos now" not in page and "delete-expired" not in page
    stop_now(stopped)
    page = await stopped.page()
    assert page.count("Delete expired photos now") == 1
    assert 'data-count="6"' in page and 'data-days="30"' in page
    assert "6 photos have expired" in page and "kept for 30 days" in page


async def test_delete_button_deletes_only_expired_unmarked_photos(stopped):
    stop_now(stopped)
    queue = stopped.svc.subscribe()
    status, answer = await stopped.post("/actions/delete-expired", {"count": 6})
    assert status == 200 and answer["deleted"] == 6 and "Deleted 6 expired photos" in answer["message"]
    assert queue.get_nowait() == "maintained"
    assert all(stopped.photo(p)["deleted_at"] is not None for p in stopped.old)
    assert [stopped.where(p) for p in stopped.old] == [(False, False)] * 6
    assert all(stopped.photo(p)["deleted_at"] is None for p in (*stopped.recent, *stopped.kept))
    assert [stopped.where(p) for p in stopped.recent] == [(False, True)] * 2
    assert [stopped.where(p) for p in stopped.kept] == [(True, False)] * 2
    assert maintain.get_stop(stopped.svc.db) is None
    assert "Delete expired photos now" not in await stopped.page()


async def test_delete_button_clears_the_stop_from_last_error_and_keeps_the_nightly_run(stopped):
    from birdfy_collector import service, status
    db = stopped.svc.db
    db.execute("INSERT INTO run (job, started, finished, error) VALUES ('maintain', 100, 101, "
               "'expiry stopped: nothing was deleted')")
    assert "expiry stopped" in status.last_error(db)
    stop_now(stopped)
    code, _ = await stopped.post("/actions/delete-expired", {"count": 6})
    assert code == 200
    assert status.last_error(db) == "none"
    assert service.last_start(db, service.MAINTAIN_JOB) == 100


async def test_delete_is_refused_when_the_number_differs_or_the_stop_is_gone(stopped):
    status, answer = await stopped.post("/actions/delete-expired", {"count": 6})  # no stop yet
    assert status == 409 and "not active" in answer["message"]
    stop_now(stopped)
    for wrong in (5, 7, 0):
        status, answer = await stopped.post("/actions/delete-expired", {"count": wrong})
        assert status == 409 and "is now 6" in answer["message"]
    for bad in ({}, {"count": "6"}, {"count": True}):
        assert (await stopped.post("/actions/delete-expired", bad))[0] == 400
    assert all(stopped.photo(p)["deleted_at"] is None for p in stopped.old)
    assert maintain.get_stop(stopped.svc.db) is not None
    # time passes: another photo expires, so the number the page showed is out of date
    stopped.svc.clock.t += 30 * DAY
    status, answer = await stopped.post("/actions/delete-expired", {"count": 6})
    assert status == 409 and "is now 8" in answer["message"]
    assert all(stopped.photo(p)["deleted_at"] is None for p in (*stopped.old, *stopped.recent))
    # the stop goes away by another route (maintain --force): the button's number is now stale
    maintain.delete_expired(stopped.svc.db, stopped.svc.settings.data_dir, 30,
                            now=int(stopped.svc.clock()), force=True)
    status, answer = await stopped.post("/actions/delete-expired", {"count": 8})
    assert status == 409 and "not active" in answer["message"]


# --- every new route refuses a foreign origin ---

ROUTES = [("/actions/keep", lambda ids: {"photos": ids}),
          ("/actions/keep", lambda ids: {"visit": ids[0]}),
          ("/actions/correct", lambda ids: {"visit": ids[0], "mode": "not_bird"}),
          ("/actions/correct", lambda ids: {"visit": ids[0], "mode": "species",
                                            "species": [{"species": "Blue Jay", "sex": ""}]}),
          ("/actions/delete-expired", lambda ids: {"count": 0})]


@pytest.mark.parametrize("route", range(len(ROUTES)))
async def test_each_new_route_refuses_a_foreign_origin_and_changes_nothing(site, route):  # noqa: F811
    await site.enter()
    path, make = ROUTES[route]
    body = make(site.ids)
    maintain.delete_expired(site.svc.db, site.svc.settings.data_dir, 1, now=T0 + 400 * DAY)
    before = [tuple(r) for r in site.svc.db.execute("SELECT * FROM photo")]
    verdict = site.svc.db.execute("SELECT verdict FROM visit").fetchone()[0]
    for headers in (site.writer("https://evil.example", token="wrong"), site.writer(None, token=None)):
        resp = await site.client.post(path, json=body, headers=headers)
        assert resp.status == 403, path
    assert [tuple(r) for r in site.svc.db.execute("SELECT * FROM photo")] == before
    assert site.svc.db.execute("SELECT verdict FROM visit").fetchone()[0] == verdict
    assert not any(site.svc.db.execute("SELECT 1 FROM visit_species WHERE source = 'user'"))
    assert maintain.get_stop(site.svc.db) is not None  # the stop was not cleared
    resp = await site.client.post(path, json=body, headers=site.writer())
    assert resp.status in (200, 409)  # the route is there: the right origin gets an answer


# --- the message ---


async def test_the_message_never_takes_the_focus(rig):
    """Focusing it scrolled the page back to the top after every Keep."""
    resp = await rig.client.get("/static/actions.js", headers={HEADER: SECRET})
    say = re.search(r"function say\(.*?\n  }\n", await resp.text(), re.DOTALL).group(0)
    assert "box.hidden = false" in say and "focus(" not in say
    assert 'id="message"' in (page := await rig.page()) and "tabindex" not in page
    css = await (await rig.client.get("/static/app.css", headers={HEADER: SECRET})).text()
    assert re.search(r"\.message \{ position: fixed;", css)
