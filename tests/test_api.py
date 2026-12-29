import io
import json
import logging
import time
import traceback
import types

import aiohttp
import pytest
from fake_birdfy import EMAIL, PASSWORD_HASH, FakeBirdfy, LocalResolver
from PIL import Image

from birdfy_collector import api as api_module
from birdfy_collector import redact
from birdfy_collector.api import (
    BirdfyApi,
    BirdfyAuthError,
    BirdfyError,
    BirdfyReplyError,
    Endpoints,
    Feeder,
    FeederStatus,
    StatusNotAllowed,
    StatusUnavailable,
    StatusUnsupported,
    _cloud_host,
)
from birdfy_collector.session import SessionStore

SERIAL = "TESTSERIAL0001"
SERIAL2 = "TESTSERIAL0002"


@pytest.fixture
async def fake():
    server = await FakeBirdfy().start()
    server.add_feeder(SERIAL, "Feeder One", events=5)
    yield server
    await server.stop()


@pytest.fixture
async def resolver():
    return LocalResolver()


@pytest.fixture
async def http(resolver):
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=resolver)) as s:
        yield s


@pytest.fixture
def make_api(fake, http, tmp_path):
    def make(saved_token=False):
        store = SessionStore(tmp_path, EMAIL)
        if saved_token:
            store.set_login(fake.token, fake.user_id, "us-east-1", "https://localweb.nvts.co")
        return BirdfyApi(http, EMAIL, PASSWORD_HASH, store, Endpoints("http", fake.port))

    return make


async def pages(client, serial=SERIAL):
    return [page async for page in client.event_pages(serial)]


# --- login and the saved session ---


async def test_fresh_client_logs_in_once_and_saves_the_token(fake, make_api, tmp_path):
    client = make_api()
    assert [f.name for f in await client.feeders()] == ["Feeder One"]
    await client.feeders()
    assert fake.logins == 1 and fake.bad_signatures == 0
    saved = json.loads((tmp_path / "session.json").read_text())
    assert saved["token"] == fake.token and saved["user_id"] == "1001"
    assert (tmp_path / "session.json").stat().st_mode & 0o777 == 0o600


async def test_saved_session_means_no_login(fake, make_api):
    assert len(await make_api(saved_token=True).feeders()) == 1
    assert fake.logins == 0 and fake.bad_signatures == 0


async def test_wrong_password_raises_auth_error(fake, http, tmp_path):
    store = SessionStore(tmp_path, EMAIL)
    client = BirdfyApi(http, EMAIL, "f" * 32, store, Endpoints("http", fake.port))
    with pytest.raises(BirdfyAuthError):
        await client.feeders()
    assert store.token is None and fake.requests == [("POST", "/v1/users/login/v2")]


async def test_one_401_causes_exactly_one_login(fake, make_api):
    client = make_api(saved_token=True)
    fake.expire_session()
    assert len(await client.feeders()) == 1
    assert fake.logins == 1


async def test_second_401_raises_after_one_login(fake, make_api):
    client = make_api(saved_token=True)
    fake.always_401 = True
    with pytest.raises(BirdfyAuthError):
        await client.feeders()
    assert fake.logins == 1
    with pytest.raises(BirdfyAuthError):  # not once per call
        await client.feeders()
    assert fake.logins == 1


async def test_a_refused_new_session_is_replaced_after_the_wait(fake, make_api, monkeypatch):
    client = make_api(saved_token=True)
    fake.always_401 = True
    with pytest.raises(BirdfyAuthError):
        await client.feeders()
    fake.always_401 = False
    fake.expire_session()  # the token from that login stays refused
    with pytest.raises(BirdfyAuthError):
        await client.feeders()
    assert fake.logins == 1
    monkeypatch.setattr(api_module, "RELOGIN_WAITS", (0, 6 * 3600))
    assert len(await client.feeders()) == 1
    assert fake.logins == 2


async def test_logins_that_stay_refused_are_spaced_by_the_short_then_the_long_wait(
    fake, make_api, monkeypatch
):
    clock = [1000.0]
    monkeypatch.setattr(api_module, "time", types.SimpleNamespace(
        monotonic=lambda: clock[0], time=time.time))
    client = make_api(saved_token=True)
    fake.always_401 = True
    short, long = api_module.RELOGIN_WAITS
    # (seconds since the last login, logins expected afterwards)
    for step, logins in ((0, 1), (short - 1, 1), (1, 2), (short, 2), (long - short - 1, 2),
                         (1, 3), (long - 1, 3), (1, 4)):
        clock[0] += step
        with pytest.raises(BirdfyAuthError):
            await client.feeders()
        assert fake.logins == logins
    fake.always_401 = False  # a call that works starts the short wait again
    clock[0] += long
    assert len(await client.feeders()) == 1
    fake.always_401 = True
    for step, logins in ((0, 5), (short, 6)):
        clock[0] += step
        with pytest.raises(BirdfyAuthError):
            await client.feeders()
        assert fake.logins == logins


async def test_later_expiry_logs_in_again_after_a_successful_call(fake, make_api):
    client = make_api(saved_token=True)
    for expected in (1, 2):
        fake.expire_session()
        assert len(await client.feeders()) == 1
        assert fake.logins == expected


@pytest.mark.parametrize("extra", [
    {"region": "evil.example.com"},
    {"region": "us-east-1.evil.com"},
    {"localEndpoint": "https://evil.example.com"},
    {"localEndpoint": "http://localweb.nvts.co"},
    {"localEndpoint": "https://localweb.nvts.co.evil.com"},
    {"localEndpoint": "https://user@localweb.nvts.co"},
    {"localEndpoint": "https://localweb.nvts.co/x"},
])
async def test_cloud_cannot_redirect_signed_requests(fake, make_api, extra):
    fake.login_extra = extra
    with pytest.raises(BirdfyReplyError):
        await make_api().feeders()
    assert fake.requests == [("POST", "/v1/users/login/v2")]


async def test_region_and_endpoint_from_the_cloud_are_used(fake, make_api, tmp_path):
    fake.login_extra = {"region": "eu-west-1", "localEndpoint": "https://localweb2.netvue.co"}
    client = make_api()
    await client.feeders()
    await pages(client)
    assert fake.hosts == ["localweb.nvts.co", "localweb2.netvue.co", "eu-west-1-api2.nvts.co"]
    assert json.loads((tmp_path / "session.json").read_text())["region"] == "eu-west-1"


@pytest.mark.parametrize("value,host", [
    ("https://localweb.nvts.co", "localweb.nvts.co"),
    ("https://localweb.netvue.co/", "localweb.netvue.co"),
    ("https://nvts.co", None),
    ("https://evilnvts.co", None),
    ("ftp://localweb.nvts.co", None),
    ("https://localweb.nvts.co:8443", None),
    (None, None),
])
def test_cloud_host_rule(value, host):
    assert _cloud_host(value) == host


# --- host fallback ---


async def test_unresolvable_nvts_host_falls_back_to_netvue(fake, make_api, resolver):
    resolver.failing = {".nvts.co"}
    client = make_api()
    assert len(await client.feeders()) == 1
    assert fake.hosts == ["localweb.netvue.co", "localweb.netvue.co"]
    await pages(client)
    assert fake.hosts[-1] == "us-east-1-api2.netvue.co"  # stays switched for the client's life
    assert fake.logins == 1


async def test_failed_fallback_returns_to_the_primary_domain(fake, make_api, resolver):
    resolver.failing = {".nvts.co", ".netvue.co"}
    client = make_api()
    with pytest.raises(BirdfyError):
        await client.feeders()
    resolver.failing = set()
    assert len(await client.feeders()) == 1
    assert fake.hosts[-1] == "localweb.nvts.co"


async def test_both_domains_down_raises_without_url(fake, make_api, resolver):
    resolver.failing = {".nvts.co", ".netvue.co"}
    with pytest.raises(BirdfyError) as err:
        await make_api().feeders()
    assert "nvts" not in str(err.value) and "netvue" not in str(err.value)
    assert fake.requests == []


async def test_http_error_does_not_trigger_fallback(fake, make_api):
    fake.fail_pages = {"": 500}
    client = make_api()
    with pytest.raises(BirdfyError):
        await pages(client)
    assert all(h.endswith(".nvts.co") for h in fake.hosts)


# --- events ---


async def test_paging_follows_startkey_to_the_end(fake, make_api):
    fake.page_size = 2
    result = await pages(make_api())
    assert [len(p) for p in result] == [2, 2, 1]
    assert [e["alarmId"] for p in result for e in p] == [e["alarmId"] for e in
                                                         fake.feeders[SERIAL]["events"]]
    first, second = fake.event_params[:2]
    assert (first["limit"], first["ignoreAiLabels"], first["reverse"]) == ("1000", "false", "1")
    assert "startKey" not in first and second["startKey"] == "2"


async def test_one_page_without_startkey(fake, make_api):
    assert [len(p) for p in await pages(make_api())] == [5]
    assert len(fake.event_params) == 1


async def test_repeated_startkey_ends_paging(fake, make_api):
    fake.page_size, fake.repeat_last_key = 2, True
    assert [len(p) for p in await pages(make_api())] == [2, 2, 1]


async def test_older_startkey_is_a_loop(fake, make_api):
    fake.add_feeder(SERIAL2, events=8)
    fake.page_size, fake.loop_keys = 2, True
    client = make_api()
    got = []
    with pytest.raises(BirdfyReplyError):
        async for page in client.event_pages(SERIAL2):
            got.append(page)
    assert len(got) == 3 and len(fake.event_params) == 3


async def test_failing_page_raises_after_the_pages_before_it(fake, make_api):
    fake.page_size, fake.fail_pages = 2, {"4": 500}
    got = []
    with pytest.raises(BirdfyError):
        async for page in make_api().event_pages(SERIAL):
            got.append(page)
    assert [len(p) for p in got] == [2, 2]


async def test_two_feeders_are_both_returned(fake, make_api):
    fake.add_feeder(SERIAL2, "Feeder Two", model="Q14")
    feeders = await make_api().feeders()
    assert [(f.serial, f.name, f.model) for f in feeders] == [
        (SERIAL, "Feeder One", "Q14"), (SERIAL2, "Feeder Two", "Q14")]


# --- photo links and downloads ---


async def test_every_piclist_link_is_returned_without_duplicates(fake, make_api):
    fake.duplicate_main_link = True
    events = fake.feeders[SERIAL]["events"][:3]
    links = await make_api().photo_links(SERIAL, events)
    assert set(links) == {e["alarmId"] for e in events}
    for event in events:
        names = fake.feeders[SERIAL]["photos"][event["alarmId"]]
        assert list(links[event["alarmId"]]) == names
        assert all(url == fake.photo_url(name) for name, url in links[event["alarmId"]].items())
    sent = fake.link_bodies[0]["eventList"]
    assert [i["dataGroup"] for i in sent] == [["pic"]] * 3
    assert sent[0]["serialnumber"] == SERIAL and sent[0]["pictureList"]


async def test_visits_missing_from_the_link_reply_are_absent(fake, make_api):
    events = fake.feeders[SERIAL]["events"][:3]
    fake.omit_links = {events[1]["alarmId"]}
    links = await make_api().photo_links(SERIAL, events)
    assert set(links) == {events[0]["alarmId"], events[2]["alarmId"]}


async def test_more_than_twenty_visits_is_refused(fake, make_api):
    fake.add_feeder(SERIAL2, events=21)
    with pytest.raises(ValueError):
        await make_api().photo_links(SERIAL2, fake.feeders[SERIAL2]["events"])
    assert fake.link_bodies == []
    links = await make_api().photo_links(SERIAL2, fake.feeders[SERIAL2]["events"][:20])
    assert len(links) == 20


async def test_download_returns_the_photo_and_sends_no_birdfy_headers(fake, make_api):
    client = make_api()
    event = fake.feeders[SERIAL]["events"][0]
    url = next(iter((await client.photo_links(SERIAL, [event]))[event["alarmId"]].values()))
    data = await client.download(url)
    assert Image.open(io.BytesIO(data)).size == (64, 36)
    assert not [h for h in fake.photo_headers[0] if h.lower().startswith("x-nvs")]
    assert "Authorization" not in fake.photo_headers[0]


async def test_truncated_photo_raises(fake, make_api):
    fake.truncate_photos = True
    client = make_api()
    with pytest.raises(BirdfyError) as err:
        await client.download(fake.photo_url("abc.jpeg"))
    assert "photo-query-secret" not in str(err.value) and "127.0.0.1" not in str(err.value)


async def test_photo_over_the_limit_raises(fake, make_api, monkeypatch):
    monkeypatch.setattr(api_module, "MAX_PHOTO_BYTES", 100)
    with pytest.raises(BirdfyError):
        await make_api().download(fake.photo_url("abc.jpeg"))


# --- unrecognized replies ---


@pytest.mark.parametrize("kind", ["devices", "events", "links"])
@pytest.mark.parametrize("mode", ["no_list", "ret", "not_json", "not_object"])
async def test_odd_reply_raises_and_never_means_empty(fake, make_api, kind, mode):
    fake.odd[kind] = mode
    client = make_api()
    event = fake.feeders[SERIAL]["events"][:1]
    call = {"devices": lambda: client.feeders(),
            "events": lambda: pages(client),
            "links": lambda: client.photo_links(SERIAL, event)}[kind]
    with pytest.raises(BirdfyReplyError) as err:
        await call()
    text = str(err.value)
    assert {"devices": "devices", "events": "events", "links": "downloadLink"}[kind] in text
    assert "boom" not in text and SERIAL not in text
    if mode == "no_list":
        assert "something" in text  # field names are named


async def test_empty_device_list_is_a_real_answer(fake, make_api):
    fake.feeders.clear()
    assert await make_api().feeders() == []


# --- feeder status ---


async def status_of(fake, client, serial=SERIAL):
    feeder = next(f for f in await client.feeders() if f.serial == serial)
    return await client.feeder_status(feeder)


async def test_status_on_a_full_account(fake, make_api):
    status = await status_of(fake, make_api())
    assert status == FeederStatus(battery=80, charging=True, wifi_signal=-61, connected=True)
    assert fake.bad_signatures == 0 and fake.logins == 1
    assert fake.hosts[-1] == "data-ats.iot.us-east-1.amazonaws.com"


@pytest.mark.parametrize("mode", ["sts_403", "sts_401", "shadow_403", "shadow_401"])
async def test_refused_status_raises_not_allowed_and_never_logs_in_again(fake, make_api, mode):
    fake.status = mode
    with pytest.raises(StatusNotAllowed):
        await status_of(fake, make_api())
    assert fake.logins == 1  # the one from feeders()


async def test_expired_session_in_status_does_not_log_in(fake, make_api):
    client = make_api(saved_token=True)
    feeder = (await client.feeders())[0]
    fake.expire_session()
    with pytest.raises(StatusNotAllowed):
        await client.feeder_status(feeder)
    assert fake.logins == 0 and fake.shadow_requests == 0


@pytest.mark.parametrize("mode", ["sts_500", "shadow_500", "shadow_not_json"])
async def test_other_status_failures_are_unavailable(fake, make_api, mode):
    fake.status = mode
    with pytest.raises(StatusUnavailable):
        await status_of(fake, make_api())


async def test_missing_battery_is_none_not_zero(fake, make_api):
    fake.feeders[SERIAL]["shadow"] = {"state": {"reported": {
        "netStatus": {"wifiSignalStrength": -70}}}}
    status = await status_of(fake, make_api())
    assert status == FeederStatus(battery=None, charging=None, wifi_signal=-70, connected=None)


async def test_shadow_without_reported_state_is_unavailable(fake, make_api):
    fake.feeders[SERIAL]["shadow"] = {"state": {}}
    with pytest.raises(StatusUnavailable):
        await status_of(fake, make_api())


async def test_battery_level_form_and_wrong_types(fake, make_api):
    fake.feeders[SERIAL]["shadow"] = {"state": {"reported": {
        "battery": {"level": 55, "charging": "yes"}, "connected": 1}}}
    status = await status_of(fake, make_api())
    assert (status.battery, status.charging, status.connected) == (55, None, None)


async def test_vicohome_model_is_unsupported(fake, make_api):
    fake.add_feeder(SERIAL2, "Bamboo", vicohome=True)
    with pytest.raises(StatusUnsupported):
        await status_of(fake, make_api(), SERIAL2)
    assert fake.sts_requests == 0 and fake.shadow_requests == 0


@pytest.mark.parametrize("endpoint", [
    "evil.example.com", "data.iot.amazonaws.com.evil.com", "https://data.iot.amazonaws.com",
    "data.iot.amazonaws.com/x", "data.iot.amazonaws.com:8443", None,
])
async def test_signed_status_request_goes_only_to_amazonaws(fake, make_api, endpoint):
    client = make_api()
    device = {**fake.feeders[SERIAL]["device"], "iotEndpoint": endpoint}
    with pytest.raises(StatusUnavailable):
        await client.feeder_status(Feeder.from_api(device))
    assert fake.sts_requests == 0 and fake.shadow_requests == 0


# --- nothing secret in errors or logs ---


async def test_no_secret_in_exceptions_or_logs(fake, make_api, resolver, caplog):
    caplog.set_level(logging.DEBUG)
    texts = []

    async def failing(coro):
        try:
            await coro
        except Exception as err:  # noqa: BLE001 - collecting every kind
            texts.append("".join(traceback.format_exception(err)))

    client = make_api()
    feeders = await client.feeders()
    events = fake.feeders[SERIAL]["events"][:2]
    links = await client.photo_links(SERIAL, events)
    url = next(iter(links[events[0]["alarmId"]].values()))
    await client.feeder_status(feeders[0])

    fake.truncate_photos = True
    await failing(client.download(url))
    fake.truncate_photos = False
    fake.fail_pages = {"": 500}
    await failing(pages(client))
    fake.fail_pages = {}
    for kind in ("devices", "events", "links"):
        fake.odd[kind] = "ret"
    await failing(client.feeders())
    await failing(pages(client))
    await failing(client.photo_links(SERIAL, events))
    fake.odd.clear()
    for mode in ("sts_403", "shadow_403", "shadow_500"):
        fake.status = mode
        client._aws_keys.clear()
        await failing(client.feeder_status(feeders[0]))
    fake.always_401 = True
    await failing(client.feeders())
    fake.always_401 = False
    resolver.failing = {".nvts.co", ".netvue.co"}
    await failing(make_api().feeders())

    secrets = [fake.token, "valid-token-1", PASSWORD_HASH, SERIAL, SERIAL[-4:], "photo-query-secret",
               *fake.sts_keys.values()]
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("birdfy_collector"))
    haystack = "\n".join(texts) + "\n" + ours
    assert len(texts) == 9
    for secret in secrets:
        assert secret not in haystack


async def test_secrets_are_registered_for_redaction(fake, make_api):
    client = make_api()
    feeders = await client.feeders()
    await client.feeder_status(feeders[0])
    line = redact.redact(
        f"{fake.token} {PASSWORD_HASH} {SERIAL} {fake.user_id} " + " ".join(fake.sts_keys.values()))
    for secret in (fake.token, PASSWORD_HASH, SERIAL, *fake.sts_keys.values()):
        assert secret not in line


async def test_link_request_says_where_the_recording_is(fake, make_api):
    """Birdfy answers without any photo when these fields are missing."""
    events = fake.add_feeder(SERIAL2, events=2, photos_per_event=3)
    events[1]["description"] = "not json"
    links = await make_api(saved_token=True).photo_links(SERIAL2, events)
    sent = fake.link_bodies[-1]["eventList"]
    details = json.loads(events[0]["description"])
    assert sent[0]["recordDir"] == details["recordDir"]
    assert sent[0]["aiRecordDir"] == details["aiRecordDir"]
    assert [len(links[e["alarmId"]]) for e in events] == [3, 0]
