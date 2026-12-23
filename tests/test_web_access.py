"""Who may reach the page: each access mode, the write checks, the login limits and the
headers. Every test sends real requests to the aiohttp app and looks at what comes back."""

import asyncio
import re
import socket

import aiohttp
import pytest
from factories import SERIAL, jpeg_bytes, photo_name, raw_event

from birdfy_collector import db, files, store
from birdfy_collector import settings as settings_mod
from birdfy_collector.parts import web as web_part
from birdfy_collector.service import Service
from birdfy_collector.web import access
from birdfy_collector.web.app import create_app

T0 = 1_700_000_000
PASSWORD = "correct-horse-test"
HEADER, SECRET = "X-Test-Auth", "proxy-secret-for-tests"
ORIGIN = "https://photos.example.test"
MODES = ["ingress", "proxy-header", "password"]


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def make_service(tmp_path, mode, tz="UTC", clock=None, **env):
    values = {
        "BIRDFY_COLLECTOR_BIRDFY_EMAIL": "owner@example.com",
        "BIRDFY_COLLECTOR_BIRDFY_PASSWORD": "birdfy-password-for-tests",
        "BIRDFY_COLLECTOR_DATA_DIR": str(tmp_path),
        "BIRDFY_COLLECTOR_MIN_FREE_GB": "0",
        "BIRDFY_COLLECTOR_TIME_ZONE": tz,
    }
    if mode:
        values["BIRDFY_COLLECTOR_PAGE_ACCESS"] = mode
    if mode == "password":
        values["BIRDFY_COLLECTOR_PAGE_PASSWORD"] = PASSWORD
    if mode == "proxy-header":
        values.update({"BIRDFY_COLLECTOR_PROXY_HEADER_NAME": HEADER,
                       "BIRDFY_COLLECTOR_PROXY_HEADER_VALUE": SECRET,
                       "BIRDFY_COLLECTOR_PAGE_ORIGIN": ORIGIN})
    values.update({f"BIRDFY_COLLECTOR_{k.upper()}": str(v) for k, v in env.items()})
    settings = settings_mod.load(values)
    assert not settings.errors, settings.errors
    files.ensure_dirs(tmp_path)
    conn = db.connect(tmp_path)
    store.upsert_feeder(conn, SERIAL, "Back Yard")
    return Service(settings, conn, clock or Clock())


def add_visit(svc, alarm="alarm-0001", ts=T0, labels=("House Finch (male)",), shots=2,
              serial=SERIAL, feeder_name="Back Yard", ai_status=2):
    """A visit with saved photos on disk. Returns the photo ids."""
    store.upsert_feeder(svc.db, serial, feeder_name)
    names = [photo_name(ts * 1000, ts * 1000 + 1000 * n, prefix=alarm) for n in range(shots)]
    store.store_event(svc.db, serial, raw_event(alarm, ts * 1000, labels=labels, pic=names[0],
                                                ai_status=ai_status))
    store.add_photo_names(svc.db, serial, alarm, names)
    for name in names:
        store.save_photo(svc.db, svc.settings.data_dir, serial, alarm, name, jpeg_bytes())
    return [r[0] for r in svc.db.execute(
        "SELECT id FROM photo WHERE serial = ? AND alarm_id = ? ORDER BY id", (serial, alarm))]


class Site:
    """An app under test, and what a client must present to be let in."""

    def __init__(self, client, svc, mode, monkeypatch):
        self.client, self.svc, self.mode, self.monkeypatch = client, svc, mode, monkeypatch
        self.token = None
        self.probes = 0

    @property
    def origin(self):
        return ORIGIN if self.mode == "proxy-header" else f"http://{self.client.host}:{self.client.port}"

    def reader(self):
        return {HEADER: SECRET} if self.mode == "proxy-header" else {}

    async def enter(self):
        """Do what a legitimate visitor does, so the next requests are let in."""
        if self.mode == "ingress":
            self.monkeypatch.setattr(access, "INGRESS_PEER", "127.0.0.1")
            page = await (await self.client.get("/")).text()
            self.token = re.search(r'name="page-token" content="([^"]+)"', page).group(1)
        elif self.mode == "password":
            resp = await self.client.post("/login", data={"password": PASSWORD},
                                          headers={"Origin": self.origin}, allow_redirects=False)
            assert resp.status == 303

    def writer(self, origin="good", token="good"):
        headers = self.reader()
        if origin == "good" and self.mode != "ingress":
            headers["Origin"] = self.origin
        elif origin not in ("good", None):
            headers["Origin"] = origin
        if self.mode == "ingress" and token:
            headers["X-Page-Token"] = self.token if token == "good" else token
        return headers


@pytest.fixture
async def make_site(aiohttp_client, tmp_path, monkeypatch):
    sites = []

    async def make(mode, **kwargs):
        svc = make_service(tmp_path, mode, **kwargs)
        sites.append(svc)
        app = create_app(svc)

        async def probe(request):
            site.probes += 1
            return aiohttp.web.Response(status=204)

        app.router.add_post("/probe", probe)
        site = Site(await aiohttp_client(app), svc, mode, monkeypatch)
        site.ids = add_visit(svc)
        return site

    yield make
    for svc in sites:
        svc.db.close()


@pytest.fixture(params=MODES)
async def site(request, make_site):
    return await make_site(request.param)


def paths(site):
    first = site.ids[0]
    return ["/", f"/view/{first}", f"/photo/{first}", f"/thumb/{first}", "/static/app.css", "/species"]


# --- starting ---


async def test_create_app_refuses_without_an_access_mode(tmp_path):
    svc = make_service(tmp_path, None)
    with pytest.raises(ValueError, match="page_access"):
        create_app(svc)
    svc.db.close()


async def test_the_program_stops_with_code_1_when_the_page_cannot_start(tmp_path):
    svc = make_service(tmp_path, None)
    svc._parts, svc._backoff = [web_part], (0,)
    assert await svc.run() == 1
    svc.db.close()


async def test_the_part_serves_the_page_on_its_port(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    svc = make_service(tmp_path, "proxy-header", listen_address="127.0.0.1", listen_port=port)
    svc._parts = [web_part]
    running = asyncio.create_task(svc.run())
    try:
        async with aiohttp.ClientSession() as http:
            for _ in range(100):
                try:
                    resp = await http.get(f"http://127.0.0.1:{port}/", headers={HEADER: SECRET})
                    break
                except aiohttp.ClientConnectionError:
                    await asyncio.sleep(0.05)
            assert resp.status == 200
            assert (await http.get(f"http://127.0.0.1:{port}/")).status == 403
    finally:
        svc.stop()
        assert await running == 0
        svc.db.close()


# --- readers (AC11) ---


async def test_a_valid_request_is_accepted_for_a_page_a_photo_and_a_static_file(site):
    await site.enter()
    for path in paths(site):
        resp = await site.client.get(path, headers=site.reader())
        assert resp.status == 200, path


async def test_a_request_that_fails_the_check_is_refused_everywhere(site):
    refused = {"ingress": 403, "proxy-header": 403, "password": 401}
    for path in paths(site):
        resp = await site.client.get(path, allow_redirects=False)
        want = 303 if site.mode == "password" and path in ("/", "/species", paths(site)[1]) else refused[site.mode]
        assert resp.status == want, path
        assert b"<img" not in await resp.read()


async def test_proxy_header_must_match_exactly(make_site):
    site = await make_site("proxy-header")
    for headers in ({}, {HEADER: ""}, {HEADER: SECRET + "x"}, {HEADER: SECRET[:-1]},
                    {"X-Other": SECRET}):
        assert (await site.client.get("/", headers=headers)).status == 403
    assert (await site.client.get("/", headers={HEADER: SECRET})).status == 200


async def test_ingress_accepts_only_the_home_assistant_address_and_ignores_forwarded_for(make_site):
    site = await make_site("ingress")
    for headers in ({}, {"X-Forwarded-For": access.INGRESS_PEER}, {"X-Real-IP": access.INGRESS_PEER},
                    {"Forwarded": f"for={access.INGRESS_PEER}"}):
        assert (await site.client.get("/", headers=headers)).status == 403
    site.monkeypatch.setattr(access, "INGRESS_PEER", "127.0.0.1")
    assert (await site.client.get("/")).status == 200


async def test_password_mode_redirects_pages_to_a_relative_login(make_site):
    site = await make_site("password")
    resp = await site.client.get("/", allow_redirects=False)
    assert (resp.status, resp.headers["Location"]) == (303, "login")
    resp = await site.client.get("/species", allow_redirects=False)
    assert (resp.status, resp.headers["Location"]) == (303, "login")
    resp = await site.client.get(f"/view/{site.ids[0]}", allow_redirects=False)
    assert (resp.status, resp.headers["Location"]) == (303, "../login")
    form = await site.client.get("/login")
    assert form.status == 200 and 'name="password"' in await form.text()
    for name in ("theme.css", "favicon.svg", "touch-icon.png"):  # the login page needs these
        assert (await site.client.get(f"/static/{name}")).status == 200, name
    assert (await site.client.get("/static/app.css")).status == 401


async def test_password_session_is_random_server_side_and_dies_on_logout(make_site):
    site = await make_site("password")
    bad = {"Cookie": f"{access.SESSION_COOKIE}=made-up-value"}
    assert (await site.client.get("/", headers=bad, allow_redirects=False)).status == 303
    await site.enter()
    assert (await site.client.get("/")).status == 200
    cookie = site.client.session.cookie_jar.filter_cookies(site.client.make_url("/"))
    token = cookie[access.SESSION_COOKIE].value
    assert len(token) >= 40 and PASSWORD not in token
    resp = await site.client.post("/logout", headers={"Origin": site.origin}, allow_redirects=False)
    assert (resp.status, resp.headers["Location"]) == (303, "login")
    stale = {"Cookie": f"{access.SESSION_COOKIE}={token}"}
    site.client.session.cookie_jar.clear()
    assert (await site.client.get("/", headers=stale, allow_redirects=False)).status == 303


async def test_login_cookie_flags(make_site):
    site = await make_site("password")
    resp = await site.client.post("/login", data={"password": PASSWORD},
                                  headers={"Origin": site.origin}, allow_redirects=False)
    header = resp.headers["Set-Cookie"]
    assert "HttpOnly" in header and "SameSite=Strict" in header and "Secure" not in header
    assert resp.headers["Location"] == "./"


async def test_login_cookie_is_secure_when_the_page_origin_is_https(make_site):
    site = await make_site("password", page_origin=ORIGIN)
    resp = await site.client.post("/login", data={"password": PASSWORD},
                                  headers={"Origin": ORIGIN}, allow_redirects=False)
    header = resp.headers["Set-Cookie"]
    assert "Secure" in header and "HttpOnly" in header and "SameSite=Strict" in header


# --- login limits ---


async def test_ten_failed_logins_in_fifteen_minutes_lock_the_address_out(make_site):
    site = await make_site("password")
    headers = {"Origin": site.origin}
    for n in range(10):
        resp = await site.client.post("/login", data={"password": f"wrong-{n}"}, headers=headers,
                                      allow_redirects=False)
        assert resp.status == 401
    # The right password is no use while locked, and a forged forwarding header changes nothing.
    for extra in ({}, {"X-Forwarded-For": "203.0.113.9"}):
        resp = await site.client.post("/login", data={"password": PASSWORD},
                                      headers={**headers, **extra}, allow_redirects=False)
        assert resp.status == 429 and int(resp.headers["Retry-After"]) > 0
        assert "Set-Cookie" not in resp.headers
    site.svc.clock.t += 15 * 60 + 1
    resp = await site.client.post("/login", data={"password": PASSWORD}, headers=headers,
                                  allow_redirects=False)
    assert resp.status == 303


async def test_login_bodies_held_open_cannot_dodge_the_limit(make_site):
    site = await make_site("password")
    release = asyncio.Event()

    async def slow_body():
        await release.wait()
        yield b"password=wrong"

    headers = {"Origin": site.origin, "Content-Type": "application/x-www-form-urlencoded"}
    held = [asyncio.ensure_future(site.client.post("/login", data=slow_body(), headers=headers,
                                                   allow_redirects=False)) for _ in range(15)]
    await asyncio.sleep(0.2)  # every handler is now waiting on its body
    release.set()
    statuses = sorted(r.status for r in await asyncio.gather(*held))
    assert statuses.count(401) == 10 and statuses.count(429) == 5


async def test_nine_failures_do_not_lock_out(make_site):
    site = await make_site("password")
    headers = {"Origin": site.origin}
    for n in range(9):
        await site.client.post("/login", data={"password": f"wrong-{n}"}, headers=headers)
    resp = await site.client.post("/login", data={"password": PASSWORD}, headers=headers,
                                  allow_redirects=False)
    assert resp.status == 303


async def test_failures_age_out_of_the_window(make_site):
    site = await make_site("password")
    headers = {"Origin": site.origin}
    for n in range(9):
        await site.client.post("/login", data={"password": f"wrong-{n}"}, headers=headers)
    site.svc.clock.t += 15 * 60 + 1
    for n in range(9):
        assert (await site.client.post("/login", data={"password": "no"}, headers=headers)).status == 401


# --- writes (every mode) ---


async def test_a_write_with_no_origin_another_origin_or_a_wrong_token_is_refused(site):
    await site.enter()
    bad = [site.writer(origin=None, token=None)]
    if site.mode == "ingress":
        bad += [site.writer(token="wrong"), site.writer(token="")]
    else:
        bad += [site.writer(origin="https://evil.example"), site.writer(origin="null"),
                site.writer(origin=site.origin + ".evil.example"), site.writer(origin="")]
    for headers in bad:
        resp = await site.client.post("/probe", headers=headers, data={"x": "1"})
        assert resp.status == 403, headers
    assert site.probes == 0  # refused before any handler ran
    # The same request with the right proof reaches the handler.
    assert (await site.client.post("/probe", headers=site.writer(), data={"x": "1"})).status == 204
    assert site.probes == 1


async def test_other_write_methods_and_unknown_paths_are_refused_too(site):
    await site.enter()
    for method in ("put", "delete", "patch", "post"):
        for path in ("/probe", "/", "/nowhere", f"/photo/{site.ids[0]}"):
            resp = await getattr(site.client, method)(path, headers=site.writer(origin=None, token=None))
            assert resp.status == 403, (method, path)


async def test_a_write_is_refused_when_the_reader_check_fails_too(site):
    # A good origin or token is not enough on its own.
    headers = site.writer()
    if site.mode == "ingress":
        headers["X-Page-Token"] = "anything"
    resp = await site.client.post("/probe", headers={k: v for k, v in headers.items() if k != HEADER})
    assert resp.status in (401, 403) and site.probes == 0


async def test_login_needs_the_pages_own_origin(make_site):
    site = await make_site("password")
    for headers in ({}, {"Origin": "https://evil.example"}, {"Origin": "null"}):
        resp = await site.client.post("/login", data={"password": PASSWORD}, headers=headers,
                                      allow_redirects=False)
        assert resp.status == 403 and "Set-Cookie" not in resp.headers
    assert (await site.client.get("/", allow_redirects=False)).status == 303  # still not in


async def test_password_mode_with_a_page_origin_wants_exactly_that_origin(make_site):
    site = await make_site("password", page_origin=ORIGIN)
    own_host = f"http://{site.client.host}:{site.client.port}"
    resp = await site.client.post("/login", data={"password": PASSWORD},
                                  headers={"Origin": own_host}, allow_redirects=False)
    assert resp.status == 403  # matches Host, but the configured origin is what counts
    resp = await site.client.post("/login", data={"password": PASSWORD},
                                  headers={"Origin": ORIGIN + "/"}, allow_redirects=False)
    assert resp.status == 303


async def test_the_ingress_token_changes_per_process_and_is_not_in_other_modes(make_site):
    first, second = await make_site("ingress"), None
    first.monkeypatch.setattr(access, "INGRESS_PEER", "127.0.0.1")
    page = await (await first.client.get("/")).text()
    assert re.search(r'name="page-token" content="[\w-]{40,}"', page)
    second = create_app(first.svc)
    assert second["access"].token != first.client.server.app["access"].token
    other = await make_site("proxy-header")
    assert "page-token" not in await (await other.client.get("/", headers=other.reader())).text()


# --- headers ---


async def test_security_headers_on_every_response_and_framing_only_in_ingress(site):
    await site.enter()
    responses = [await site.client.get(p, headers=site.reader()) for p in paths(site)]
    responses.append(await site.client.get("/photo/99999", headers=site.reader()))  # 404
    responses.append(await site.client.post("/probe"))  # 403
    for resp in responses:
        h = resp.headers
        csp = h["Content-Security-Policy"]
        assert "default-src 'self'" in csp and "script-src 'self'" in csp
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
        assert ("frame-ancestors" not in csp) == (site.mode == "ingress")
        assert h["X-Content-Type-Options"] == "nosniff"
        # "no-referrer" would make the login and logout form POSTs send Origin: null
        assert h["Referrer-Policy"] == "same-origin"
        assert h["Cache-Control"] == "private"
        assert "X-Frame-Options" not in h


async def test_the_page_loads_nothing_from_outside_and_has_no_inline_script_or_style(site):
    await site.enter()
    page = await (await site.client.get("/", headers=site.reader())).text()
    for url in re.findall(r'(?:href|src|action)="([^"]*)"', page):
        assert not re.match(r"(?:[a-z]+:)?//|/", url), url
    assert not re.search(r"<script(?![^>]*\bsrc=)", page)
    assert " style=" not in page and "<style" not in page and " onclick=" not in page
