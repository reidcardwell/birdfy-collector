"""The grid, the photo routes and the page behind a path prefix, read through real requests."""

import html
import io
import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from factories import SERIAL, jpeg_bytes
from PIL import Image
from test_web_access import HEADER, SECRET, T0, add_visit, make_service

from birdfy_collector import files, keep, store
from birdfy_collector.web import access
from birdfy_collector.web.app import create_app

DAY = 86400
OTHER = "TESTSERIAL0002"
READ = {HEADER: SECRET}


class Grid:
    def __init__(self, client, svc):
        self.client, self.svc = client, svc

    async def get(self, path="/", status=200):
        resp = await self.client.get(path, headers=READ)
        assert resp.status == status, path
        return await resp.text()

    async def visits(self, query=""):
        """(time, species line) for each visit on the page, in order."""
        page = await self.get("/" + query)
        found = re.findall(r'<article class="visit"[^>]*>\s*<header>\s*<h2>(.*?)</h2>\s*<p>(.*?)</p>',
                           page, re.DOTALL)
        return [(t, html.unescape(line)) for t, line in found]

    def times(self, visits):
        return [t for t, _ in visits]


@pytest.fixture
async def grid(aiohttp_client, tmp_path):
    svc = make_service(tmp_path, "proxy-header", clock=None)
    svc.clock.t = T0 + 30 * DAY
    client = await aiohttp_client(create_app(svc))
    yield Grid(client, svc)
    svc.db.close()


async def test_unreadable_events_are_a_warning_not_an_error(grid):
    add_visit(grid.svc, "a1", T0)
    assert "could not be read" not in await grid.get()
    store.save_unreadable(grid.svc.db, SERIAL, {"alarmId": "a2"}, "no time", T0)
    page = await grid.get()
    assert "1 event from Birdfy could not be read" in page and "Last error" not in page


async def test_the_settings_panel_opens_by_itself_only_for_a_problem(grid):
    add_visit(grid.svc, "a1", T0)
    assert '<details class="panels">' in await grid.get()
    grid.svc.db.execute("INSERT INTO run (job, started, finished, error) VALUES ('collect', 1, 2, 'x')")
    assert '<details class="panels" open>' in await grid.get()


def species_select(page):
    """The species filter only; the correction forms have their own list of names."""
    return re.search(r'<select name="species">.*?</select>', page, re.DOTALL).group(0)


def stamp(text, tz="UTC"):
    return int(datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(tz)).timestamp())


def local(ts, tz="UTC"):
    return datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M")


# --- order, filters and what a visit shows ---


async def test_visits_are_grouped_newest_first_with_time_species_and_sex(grid):
    add_visit(grid.svc, "a1", T0, labels=("House Finch (male)", "House Finch (female)"))
    add_visit(grid.svc, "a2", T0 + 3 * 3600, labels=("Northern Cardinal (female)",))
    add_visit(grid.svc, "a3", T0 + 2 * 3600, labels=("Bird",), ai_status="auto_success")
    got = await grid.visits()
    assert got == [
        (local(T0 + 3 * 3600), "Northern Cardinal (female) · Back Yard"),
        (local(T0 + 2 * 3600), "Not identified · Back Yard"),
        (local(T0), "House Finch (female), House Finch (male) · Back Yard"),
    ]
    page = await grid.get()
    assert page.count("<article") == 3 and page.count("<img") == 6  # two photos each


async def test_expiring_first_orders_by_the_soonest_expiry_and_puts_kept_last(grid):
    add_visit(grid.svc, "old", T0 - 40 * DAY)
    add_visit(grid.svc, "mid", T0 - 10 * DAY)
    add_visit(grid.svc, "new", T0)
    keep.keep_visit(grid.svc.db, grid.svc.settings.data_dir, SERIAL, "mid")
    grid.svc.clock.t = T0
    newest = grid.times(await grid.visits())
    assert newest == [local(T0), local(T0 - 10 * DAY), local(T0 - 40 * DAY)]
    assert grid.times(await grid.visits("?sort=expiring")) == [
        local(T0 - 40 * DAY), local(T0), local(T0 - 10 * DAY)]  # old, new, then the kept one


async def test_feeder_filter_uses_the_public_id_and_ignores_a_bad_value(grid):
    add_visit(grid.svc, "a1", T0, feeder_name="Back Yard")
    add_visit(grid.svc, "b1", T0 + 60, serial=OTHER, feeder_name="Front Porch")
    other = store.upsert_feeder(grid.svc.db, OTHER, "Front Porch")
    assert [v for _, v in await grid.visits(f"?feeder={other}")] == ["House Finch (male) · Front Porch"]
    assert len(await grid.visits("?feeder=nosuchfeeder")) == 2
    assert len(await grid.visits("?feeder=%3Cscript%3E")) == 2
    assert len(await grid.visits(f"?feeder={SERIAL}")) == 2  # a serial is not an id


async def test_species_filter_covers_named_not_identified_and_not_a_bird(grid):
    add_visit(grid.svc, "fi", T0, labels=("House Finch (male)",))
    add_visit(grid.svc, "nc", T0 + 60, labels=("Northern Cardinal (male)",))
    add_visit(grid.svc, "no", T0 + 120, labels=("Bird",), ai_status="auto_success")
    add_visit(grid.svc, "sq", T0 + 180, labels=("House Finch (male)",))
    store.set_not_bird(grid.svc.db, (SERIAL, "sq"))
    assert [v for _, v in await grid.visits("?species=House+Finch")] == ["House Finch (male) · Back Yard"]
    assert [v for _, v in await grid.visits("?species=_none")] == ["Not identified · Back Yard"]
    assert [v for _, v in await grid.visits("?species=_notbird")] == ["Not a bird · Back Yard"]
    assert await grid.visits("?species=Blue+Jay") == []
    page = species_select(await grid.get())
    assert '<option value="Northern Cardinal">' in page and '<option value="House Finch">' in page
    assert page.count('<option value="House Finch"') == 1  # the not-a-bird visit adds no entry


async def test_species_filter_follows_a_correction_not_birdfys_answer(grid):
    add_visit(grid.svc, "fi", T0, labels=("House Finch (male)",))
    store.set_species(grid.svc.db, (SERIAL, "fi"), [("Purple Finch", "male")])
    assert len(await grid.visits("?species=Purple+Finch")) == 1
    assert await grid.visits("?species=House+Finch") == []
    assert [v for _, v in await grid.visits()] == ["Purple Finch (male) · Back Yard"]
    assert 'value="House Finch"' not in species_select(await grid.get())


async def test_sex_filter_matches_the_sex_of_the_species_asked_for(grid):
    add_visit(grid.svc, "m", T0, labels=("House Finch (male)", "Northern Cardinal (female)"))
    add_visit(grid.svc, "f", T0 + 60, labels=("House Finch (female)",))
    add_visit(grid.svc, "u", T0 + 120, labels=("House Finch",))  # no sex stated, yet told apart
    add_visit(grid.svc, "n", T0 + 180, labels=("Bird",), ai_status="auto_success")
    m, f = local(T0), local(T0 + 60)
    assert grid.times(await grid.visits("?sex=male")) == [m]
    assert grid.times(await grid.visits("?sex=female")) == [f, m]
    assert grid.times(await grid.visits("?species=House+Finch&sex=female")) == [f]
    assert len(await grid.visits("?sex=other")) == 4  # a bad value is ignored
    page = await grid.get("/?sex=male")
    assert '<option value="male" selected>' in page and "Clear filters" in page
    assert "told apart" not in page
    store.set_species(grid.svc.db, (SERIAL, "f"), [("House Finch", "male")])
    assert grid.times(await grid.visits("?species=House+Finch&sex=male")) == [f, m]


async def test_a_species_without_sexes_passes_the_sex_filter_and_says_so(grid):
    add_visit(grid.svc, "c", T0, labels=("Carolina Wren",))
    add_visit(grid.svc, "both", T0 + 60, labels=("Carolina Wren", "House Finch (male)"))
    add_visit(grid.svc, "n", T0 + 120, labels=("Bird",), ai_status="auto_success")
    note = "Male/female not told apart: Carolina Wren"
    page = await grid.get("/?sex=male")
    assert page.count("<article") == 2 and page.count(note) == 1  # the male finch needs no note
    assert (await grid.get("/?sex=female")).count(note) == 2
    page = await grid.get("/?species=Carolina+Wren&sex=male")
    assert page.count("<article") == 2 and "not told apart for Carolina Wren, so all" in page
    page = await grid.get("/?species=_none&sex=male")
    assert page.count("<article") == 1 and "does not apply" in page
    assert "told apart" not in await grid.get("/?species=Carolina+Wren")


async def test_the_sex_filter_stays_in_the_page_links(grid):
    for n in range(61):
        add_visit(grid.svc, f"p{n:03d}", T0 + n * 60, shots=1)
    page = await grid.get("/?sex=male")
    link = html.unescape(re.search(r'href="(\./\?[^"]*)">Older', page).group(1))
    assert parse_qs(urlsplit(link).query) == {"sex": ["male"], "page": ["2"]}


async def test_kept_filter_shows_only_the_matching_photos(grid):
    a, b = add_visit(grid.svc, "v1", T0)
    add_visit(grid.svc, "v2", T0 + 60)
    keep.keep_photos(grid.svc.db, grid.svc.settings.data_dir, [a])
    kept = await grid.get("/?kept=kept")
    assert kept.count("<article") == 1 and kept.count("<img") == 1 and f"thumb/{a}" in kept
    unmarked = await grid.get("/?kept=unmarked")
    assert unmarked.count("<article") == 2 and unmarked.count("<img") == 3 and f"thumb/{a}\"" not in unmarked
    assert f"thumb/{b}" in unmarked
    assert (await grid.get("/?kept=whatever")).count("<img") == 4  # a bad value is ignored


async def test_date_range_uses_the_configured_zone_across_a_clock_change(aiohttp_client, tmp_path):
    zone = "America/New_York"  # clocks went forward on 2026-03-08, a 23-hour day
    svc = make_service(tmp_path, "proxy-header", tz=zone)
    svc.clock.t = stamp("2026-03-12 12:00", zone)
    grid = Grid(await aiohttp_client(create_app(svc)), svc)
    early = stamp("2026-03-08 00:30", zone)  # EST
    late = stamp("2026-03-08 23:30", zone)  # EDT; already 2026-03-09 in UTC
    next_day = stamp("2026-03-09 00:30", zone)
    before = stamp("2026-03-07 23:30", zone)
    for n, ts in enumerate((before, early, late, next_day)):
        add_visit(svc, f"d{n}", ts)
    assert late > stamp("2026-03-09 00:00", "UTC")
    day = [local(early, zone), local(late, zone)]
    assert grid.times(await grid.visits("?from=2026-03-08&to=2026-03-08")) == day[::-1]
    assert grid.times(await grid.visits("?from=2026-03-09&to=2026-03-09")) == [local(next_day, zone)]
    assert len(await grid.visits("?from=2026-03-08")) == 3
    assert len(await grid.visits("?to=2026-03-07")) == 1
    assert len(await grid.visits("?from=not-a-date&to=2026-13-45")) == 4  # bad dates are ignored
    page = await grid.get("/?from=2026-03-08&to=2026-03-08")
    assert 'name="from" value="2026-03-08"' in page and 'name="to" value="2026-03-08"' in page
    svc.db.close()


async def test_days_left_come_from_the_expiry_and_kept_photos_show_kept(grid):
    now = grid.svc.clock.t
    add_visit(grid.svc, "a", now - 10 * DAY, shots=1)  # 80 days left
    add_visit(grid.svc, "b", now - 89 * DAY - 3600, shots=1)  # 23 hours left: 1 day
    add_visit(grid.svc, "c", now - 90 * DAY - 60, shots=1)  # due, not yet deleted
    k, = add_visit(grid.svc, "d", now - 5 * DAY, shots=1)
    keep.keep_photos(grid.svc.db, grid.svc.settings.data_dir, [k])
    add_visit(grid.svc, "g", now - 20 * DAY, shots=1)  # 70 days left
    page = await grid.get("/?sort=expiring")
    tags = re.findall(r'<span class="tag[^"]*">(.*?)</span>', page)
    assert tags == ["Expires today", "1 day left", "70 days left", "80 days left", "Kept"]
    assert (await grid.get()).count("Kept</span>") == 1


async def test_grace_after_unkeep_extends_the_days_left(grid):
    now = grid.svc.clock.t
    (a,) = add_visit(grid.svc, "old", now - 200 * DAY, shots=1)
    keep.keep_photos(grid.svc.db, grid.svc.settings.data_dir, [a])
    keep.unkeep_photos(grid.svc.db, grid.svc.settings.data_dir, [a], now=now - DAY)
    assert "6 days left" in await grid.get()


async def test_with_expiry_off_unmarked_photos_say_unmarked(aiohttp_client, tmp_path):
    svc = make_service(tmp_path, "proxy-header", keep_unmarked_days=0)
    add_visit(svc, shots=1)
    grid = Grid(await aiohttp_client(create_app(svc)), svc)
    page = await grid.get()
    assert ">Unmarked</span>" in page and "days left" not in page
    svc.db.close()


async def test_visits_are_paged_sixty_at_a_time_and_filters_stay_in_the_links(grid):
    for n in range(61):
        add_visit(grid.svc, f"p{n:03d}", T0 + n * 60, shots=1)
    first = await grid.get()
    assert first.count("<article") == 60 and "Page 1 of 2" in first and "61 visits" in first
    link = re.search(r'href="(\./\?[^"]*)">Older', first).group(1)
    assert parse_qs(urlsplit(link).query) == {"page": ["2"]}
    second = await grid.get("/?page=2")
    assert second.count("<article") == 1 and local(T0) in second
    filtered = await grid.get("/?species=House+Finch&sort=expiring&page=1")
    link = html.unescape(re.search(r'href="(\./\?[^"]*)">Older', filtered).group(1))
    assert parse_qs(urlsplit(link).query) == {"species": ["House Finch"], "sort": ["expiring"],
                                              "page": ["2"]}
    assert (await grid.get("/?page=999")).count("<article") == 1  # clamped to the last page
    for bad in ("0", "-3", "x", "1.5", "99999999999999999999"):
        assert (await grid.get(f"/?page={bad}")).count("<article") == 60


async def test_empty_states_say_what_to_do(grid):
    page = await grid.get()
    assert "No photos yet" in page and "<article" not in page
    add_visit(grid.svc)
    page = await grid.get("/?species=Blue+Jay")
    assert "Nothing matches" in page and "Clear filters" in page and "No photos yet" not in page


async def test_a_visit_whose_photos_are_gone_is_not_in_the_grid(grid):
    a, b = add_visit(grid.svc)
    grid.svc.db.execute("UPDATE photo SET deleted_at = ? WHERE id = ?", (T0, a))
    page = await grid.get()
    assert page.count("<img") == 1 and f"thumb/{b}" in page
    grid.svc.db.execute("UPDATE photo SET deleted_at = ? WHERE id = ?", (T0, b))
    assert "No photos yet" in await grid.get()


async def test_banner_shows_the_last_collection_and_the_last_error(grid):
    add_visit(grid.svc)
    assert "No collection has finished yet" in await grid.get()
    grid.svc.db.execute("INSERT INTO run (job, started, finished) VALUES ('collect', ?, ?)",
                        (T0 - 100, T0 - 50))
    page = await grid.get()
    assert f"Last collection: {local(T0 - 50)}" in page and "Last error" not in page
    grid.svc.db.execute("INSERT INTO run (job, started, finished, error) VALUES ('collect', ?, ?, ?)",
                        (T0, T0 + 5, "disk <b>full</b>"))
    page = await grid.get()
    assert "Last error: collect: disk &lt;b&gt;full&lt;/b&gt;" in page  # escaped
    assert f"Last collection: {local(T0 - 50)}" in page  # the failed run does not move it


async def test_no_serial_or_file_path_appears_in_any_page(grid, tmp_path):
    ids = add_visit(grid.svc)
    add_visit(grid.svc, "b1", T0 + 1, serial=OTHER)
    pages = [await grid.get(), await grid.get(f"/view/{ids[0]}"), await grid.get("/?kept=kept")]
    for page in pages:
        for secret in (SERIAL, OTHER, str(tmp_path), "photos/unkept", "photos/kept", ".jpeg",
                       "alarm-0001", "alarm_id"):
            assert secret not in page, secret


async def test_the_page_and_dynamic_text_are_escaped(grid):
    add_visit(grid.svc, labels=("<img src=x onerror=alert(1)>",), feeder_name="<b>Yard</b>")
    page = await grid.get()
    assert "<b>Yard" not in page and "&lt;b&gt;Yard" in page
    assert "<img src=x" not in page and "&lt;img src=x" in page


# --- photos and thumbnails ---


async def test_photo_and_thumbnail_are_served_by_database_id(grid):
    a, b = add_visit(grid.svc)
    resp = await grid.client.get(f"/photo/{a}", headers=READ)
    assert resp.status == 200 and resp.headers["Content-Type"] == "image/jpeg"
    assert await resp.read() == jpeg_bytes()
    resp = await grid.client.get(f"/thumb/{b}", headers=READ)
    assert resp.status == 200 and resp.headers["Content-Type"] == "image/jpeg"
    with Image.open(io.BytesIO(await resp.read())) as img:
        assert img.width == files.THUMB_WIDTH
    assert files.thumb_path(grid.svc.settings.data_dir, b).is_file()


async def test_unknown_unsaved_expired_and_malformed_ids_are_404(grid):
    a, b = add_visit(grid.svc)
    store.add_photo_names(grid.svc.db, SERIAL, "alarm-0001", ["pending_1_2_3_4_5.jpeg"])
    (pending,) = [r[0] for r in grid.svc.db.execute("SELECT id FROM photo WHERE status = 'pending'")]
    grid.svc.db.execute("UPDATE photo SET deleted_at = ? WHERE id = ?", (T0, b))
    store.photo_failed(grid.svc.db, SERIAL, "alarm-0001", "pending_1_2_3_4_5.jpeg")
    for kind in ("photo", "thumb", "view"):
        for bad in (9999, pending, b, "abc", "1.5", "-1", "0x1", "%2e%2e%2fetc", "1%00", "٣",
                    "9" * 30, f"{a}/x", f"{a}%2f..%2f{a}"):
            resp = await grid.client.get(f"/{kind}/{bad}", headers=READ)
            assert resp.status == 404, (kind, bad)
        assert (await grid.client.get(f"/{kind}/{a}", headers=READ)).status == 200


async def test_a_missing_file_is_404_and_a_file_left_by_an_interrupted_move_is_served(grid):
    a, b = add_visit(grid.svc)
    data = grid.svc.settings.data_dir
    row = grid.svc.db.execute(keep.ROWS + "WHERE p.id = ?", (a,)).fetchone()
    args = (data, row["public_id"], row["alarm_id"], row["filename"])
    grid.svc.db.execute("UPDATE photo SET kept = 1 WHERE id = ?", (a,))  # flagged, file not moved
    assert (await grid.client.get(f"/photo/{a}", headers=READ)).status == 200
    files.photo_path(*args, False).unlink()
    assert (await grid.client.get(f"/photo/{a}", headers=READ)).status == 404
    assert (await grid.client.get(f"/thumb/{a}", headers=READ)).status == 404
    assert (await grid.client.get(f"/photo/{b}", headers=READ)).status == 200


async def test_opening_a_thumbnail_shows_the_full_photo_with_previous_and_next(grid):
    a, b, c = add_visit(grid.svc, shots=3)
    add_visit(grid.svc, "other", T0 + 60, shots=1)
    first = await grid.get(f"/view/{a}")
    assert f'src="../photo/{a}"' in first and "photo 1 of 3" in first
    assert 'rel="prev"' not in first and f'rel="next" href="../view/{b}"' in first
    middle = await grid.get(f"/view/{b}")
    assert f'rel="prev" href="../view/{a}"' in middle and f'rel="next" href="../view/{c}"' in middle
    last = await grid.get(f"/view/{c}")
    assert 'rel="next"' not in last and f'rel="prev" href="../view/{b}"' in last
    assert "House Finch (male)" in middle and "60 days left" in middle
    page = await grid.get()
    assert f'href="./view/{a}"' in page  # a thumbnail opens the view


async def test_expired_neighbors_are_skipped_in_the_view(grid):
    a, b, c = add_visit(grid.svc, shots=3)
    grid.svc.db.execute("UPDATE photo SET deleted_at = ? WHERE id = ?", (T0, b))
    page = await grid.get(f"/view/{a}")
    assert f'rel="next" href="../view/{c}"' in page and "photo 1 of 2" in page


# --- AC12: through a proxy under a path prefix ---


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name in ("href", "src", "action") and value:
                self.found.append((tag, name, value))


@pytest.fixture(params=["proxy-header", "ingress"])
async def proxied(request, aiohttp_client, tmp_path, monkeypatch):
    """The page behind a proxy that serves it under /birds/ and strips that prefix."""
    mode = request.param
    svc = make_service(tmp_path, mode)
    svc.clock.t = T0 + DAY
    ids = add_visit(svc, shots=3)
    add_visit(svc, "b1", T0 + 60, labels=("Bird",), shots=1, ai_status="auto_success")
    if mode == "ingress":
        monkeypatch.setattr(access, "INGRESS_PEER", "127.0.0.1")
    upstream = await aiohttp_client(create_app(svc))
    seen = []

    async def forward(request):
        path = "/" + request.match_info["tail"]
        seen.append(path)
        headers = {HEADER: SECRET} if mode == "proxy-header" else {}
        resp = await upstream.get(path, params=request.query, headers=headers, allow_redirects=False)
        out = web.Response(body=await resp.read(), status=resp.status,
                           content_type=resp.content_type)
        if "Location" in resp.headers:
            out.headers["Location"] = resp.headers["Location"]
        return out

    app = web.Application()
    app.router.add_get("/birds/{tail:.*}", forward)
    yield await aiohttp_client(app), ids, seen
    svc.db.close()


async def test_every_link_on_the_page_loads_under_a_path_prefix(proxied):
    client, ids, seen = proxied
    origin = str(client.make_url("/"))
    queue, done, kinds = [origin + "birds/", origin + f"birds/view/{ids[1]}",
                          origin + "birds/?species=Blue+Jay"], set(), set()
    while queue:
        url = queue.pop()
        if url in done:
            continue
        done.add(url)
        resp = await client.get(url[len(origin) - 1:], allow_redirects=False)
        assert resp.status == 200, url
        if "html" not in resp.content_type:
            continue
        links = Links()
        links.feed(await resp.text())
        for tag, name, value in links.found:
            assert not value.startswith(("/", "http:", "https:", "//")), (url, value)
            target = urljoin(url, value)
            assert urlsplit(target).path.startswith("/birds/"), (url, value, target)
            kinds.add((tag, urlsplit(target).path.split("/")[2]))
            queue.append(target)
    # The crawl met every kind of link the page has: the stylesheet, scripts, photos, thumbnails
    # and the view with its neighbors.
    assert {("link", "static"), ("script", "static"), ("img", "thumb"), ("img", "photo"),
            ("a", "view"), ("a", "species")} <= kinds
    assert all(path.startswith("/") and not path.startswith("/birds") for path in seen)
    assert len(done) >= 12
