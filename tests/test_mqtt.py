# ruff: noqa: F811, F401
"""Discovery, state and the Keep command, with a fake in place of the paho client.
Assertions are on topics, payloads and the database."""

import asyncio
import json
import socket
from types import SimpleNamespace

import pytest
from factories import raw_event
from fake_birdfy import PASSWORD_HASH
from test_service import HOUR, S1, T0, WINDOW, fake, rig

from birdfy_collector import collect, store
from birdfy_collector import mqtt as bridge
from birdfy_collector.ids import public_id
from birdfy_collector.parts import mqtt as part
from birdfy_collector.service import Service

PID = public_id(S1)
FIRST = "0001-alarm-0000"
CMD = f"birdfy_collector/{PID}/keep/set"
LAST_KEEP = f"birdfy_collector/{PID}/last_keep"


class FakeClient:
    """Stands in for paho. `connect()` and `receive()` play the broker."""

    def __init__(self):
        self.up, self.will, self.subscribed, self.log = False, None, [], []
        self.sent: dict[str, tuple] = {}

    def will_set(self, topic, payload, qos=0, retain=False):
        self.will = (topic, payload, retain)

    def connect_async(self, host, port):
        self.address = (host, port)

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        self.up = False

    def is_connected(self):
        return self.up

    def subscribe(self, topic, qos=0):
        self.subscribed.append(topic)

    def publish(self, topic, payload, qos=0, retain=False):
        self.log.append((topic, payload, retain))
        self.sent[topic] = (payload, retain)
        return SimpleNamespace(wait_for_publish=lambda timeout=None: None)

    def connect(self):
        self.up = True
        self.on_connect(self, None, {}, SimpleNamespace(is_failure=False), None)

    def receive(self, topic, payload, retain=False):
        if isinstance(payload, str):
            payload = payload.encode()
        self.on_message(self, None, SimpleNamespace(topic=topic, payload=payload, retain=retain))

    def json(self, topic):
        return json.loads(self.sent[topic][0])


async def until(check, timeout=5.0):
    for _ in range(int(timeout / 0.01)):
        try:
            if check():
                return
        except KeyError:  # nothing published there yet
            pass
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


@pytest.fixture
async def linked(fake, rig, monkeypatch):
    """A running service with the MQTT part on a fake client, broker connected."""
    client = FakeClient()
    monkeypatch.setattr(part, "make_client", lambda broker: client)
    rig.settings.values.update(mqtt_host="broker.test", mqtt_port=1883)
    fake.add_feeder(S1, events=3, photos_per_event=2)
    svc = Service(rig.settings, rig.db, rig.clock, api=None, parts=[part])
    task = asyncio.create_task(svc.run())
    await svc.started.wait()
    await until(lambda: hasattr(client, "on_connect"))
    client.connect()
    await until(lambda: STATE in client.sent)
    svc.api = rig.api
    yield SimpleNamespace(svc=svc, client=client, rig=rig, fake=fake)
    svc.stop()
    await asyncio.wait_for(task, 10)


STATE = "birdfy_collector/state"


async def collected(env):
    await env.svc.tick()
    await until(lambda: env.client.json(STATE)["last_collection"] is not None)


def rows(rig):
    return rig.db.execute("SELECT * FROM keep_request ORDER BY id").fetchall()


# --- discovery and topics ---


async def test_discovery_is_retained_and_pins_ids_with_the_slug(linked):
    await collected(linked)
    c = linked.client
    assert c.will == ("birdfy_collector/status", "offline", True)
    assert c.subscribed == ["birdfy_collector/+/keep/set"]
    assert c.sent["birdfy_collector/status"] == ("online", True)
    expected = {
        "sensor/birdfy_collector_last_collection": "sensor.birdfy_collector_last_collection",
        "sensor/birdfy_collector_last_error": "sensor.birdfy_collector_last_error",
        "binary_sensor/birdfy_collector_photo_page": "binary_sensor.birdfy_collector_photo_page",
    }
    for leaf, comp in (("history", "sensor"), ("last_keep", "sensor"), ("battery", "sensor"),
                       ("wifi_signal", "sensor"), ("charging", "binary_sensor"),
                       ("connected", "binary_sensor"), ("keep_latest", "button")):
        expected[f"{comp}/birdfy_collector_{PID}_{leaf}"] = (
            f"{comp}.birdfy_collector_test_feeder_{leaf}")
    for name, entity_id in expected.items():
        payload, retained = c.sent[f"homeassistant/{name}/config"]
        cfg = json.loads(payload)
        assert retained and cfg["default_entity_id"] == entity_id
        assert cfg["unique_id"] == name.split("/")[1]
    devices = {json.loads(p)["device"]["identifiers"][0]
               for t, (p, _) in c.sent.items() if t.startswith("homeassistant/")}
    assert devices == {"birdfy_collector", f"birdfy_collector_{PID}"}
    button = json.loads(c.sent[f"homeassistant/button/birdfy_collector_{PID}_keep_latest/config"][0])
    assert (button["command_topic"], button["payload_press"]) == (CMD, "latest")
    # no sensor with a value that must survive a stop has an availability topic
    for leaf in ("history", "last_keep"):
        cfg = json.loads(c.sent[f"homeassistant/sensor/birdfy_collector_{PID}_{leaf}/config"][0])
        assert "availability_topic" not in cfg
    for leaf, comp in (("battery", "sensor"), ("charging", "binary_sensor")):
        cfg = json.loads(c.sent[f"homeassistant/{comp}/birdfy_collector_{PID}_{leaf}/config"][0])
        assert cfg["availability_topic"] == f"birdfy_collector/{PID}/feeder/available"
    assert all(retained for _, retained in c.sent.values())


async def test_state_history_and_feeder_topics(linked):
    await collected(linked)
    c = linked.client
    history = c.json(f"birdfy_collector/{PID}/history")
    assert history["total"] == 3 and len(history["days"]) == 90 and len(history["hours"]) == 24
    assert history["species"][0]["species"] == "House Finch"
    assert c.json(STATE)["last_error"] == "none"
    feeder = c.json(f"birdfy_collector/{PID}/feeder")
    assert set(feeder) >= {"battery", "charging", "wifi_signal", "connected"}
    assert c.sent[f"birdfy_collector/{PID}/feeder/available"] == ("online", True)
    assert c.json(LAST_KEEP)["status"] is None
    assert c.json(LAST_KEEP)["command_topic"] == CMD


async def test_a_second_connection_publishes_everything_again(linked):
    await collected(linked)
    c = linked.client
    first = {t: p for t, (p, _) in c.sent.items()}
    c.sent.clear()
    c.up = False  # the broker went away
    c.connect()  # and came back
    await until(lambda: len(c.sent) >= len(first))
    assert {t: p for t, (p, _) in c.sent.items()} == first
    assert c.subscribed == ["birdfy_collector/+/keep/set"] * 2


async def test_a_long_error_is_cut_for_the_state(linked):
    await collected(linked)
    linked.rig.db.execute("INSERT INTO run (job, started, finished, error) "
                          "VALUES ('maintain', 1, 2, ?)", ("e" * 400,))
    linked.svc.publish("maintained")
    await until(lambda: linked.client.json(STATE)["last_error"] != "none")
    assert len(linked.client.json(STATE)["last_error"]) == 255


# --- commands ---


async def test_latest_waits_then_is_settled_and_published_again(linked):
    await collected(linked)
    linked.client.receive(CMD, "latest")
    await until(lambda: linked.client.json(LAST_KEEP)["status"] == "waiting")
    waiting = linked.client.json(LAST_KEEP)
    assert waiting["message"] == "Saved, photos kept when they arrive"
    assert waiting["event_id"] is None and waiting["command_topic"] == CMD
    assert [r["status"] for r in rows(linked.rig)] == ["waiting"]
    linked.rig.clock.t = T0 + WINDOW + 1
    await linked.svc.tick()
    await until(lambda: linked.client.json(LAST_KEEP)["status"] == "done")
    assert linked.client.json(LAST_KEEP)["message"].startswith("Kept 2 photos, House Finch")
    assert [r["status"] for r in rows(linked.rig)] == ["done"]


async def test_a_stored_id_is_kept_at_once(linked):
    await collected(linked)
    linked.client.receive(CMD, json.dumps({"event_id": FIRST}))
    await until(lambda: linked.client.json(LAST_KEEP)["status"] == "done")
    got = linked.client.json(LAST_KEEP)
    assert got["event_id"] == FIRST and got["message"].startswith("Kept 2 photos")
    assert linked.rig.one("SELECT keep_all FROM visit WHERE alarm_id = ?", FIRST) == 1


async def test_an_unknown_id_waits_and_is_refused_after_a_full_collection(linked):
    await collected(linked)
    linked.client.receive(CMD, '{"event_id": "no-such-visit"}')
    await until(lambda: linked.client.json(LAST_KEEP)["status"] == "waiting")
    assert linked.client.json(LAST_KEEP)["event_id"] == "no-such-visit"
    linked.rig.clock.t = T0 + WINDOW + 1
    await linked.svc.tick()
    await until(lambda: linked.client.json(LAST_KEEP)["status"] == "refused")
    assert linked.client.json(LAST_KEEP)["message"] == "Birdfy does not know that visit"


@pytest.mark.parametrize("payload", [
    "{not json", "[1]", '{"event_id": 5}', '{"event_id": "../x"}', "{}", "keep", "LATEST",
    '{"event_id": "' + "a" * 65 + '"}', b"\xff\xfe",
    f'{{"event_id": "{FIRST}", "extra": 1}}',  # an extra key
    f'{{"event_id": "{FIRST}", "latest": true}}',
])
async def test_malformed_commands_are_refused_without_a_stored_request(linked, payload):
    await collected(linked)
    linked.client.receive(CMD, payload)
    await until(lambda: linked.client.json(LAST_KEEP)["status"] == "refused")
    assert linked.client.json(LAST_KEEP)["message"] in ("Malformed command", "Malformed event id")
    assert rows(linked.rig) == []
    assert linked.rig.one("SELECT keep_all FROM visit WHERE alarm_id = ?", FIRST) == 0
    # and the next good command works
    linked.client.receive(CMD, json.dumps({"event_id": FIRST}))
    await until(lambda: linked.client.json(LAST_KEEP)["status"] == "done")


async def test_retained_oversized_and_misaddressed_commands_do_nothing(linked):
    await collected(linked)
    c = linked.client
    before = list(c.log)
    c.receive(CMD, "latest", retain=True)  # a broker replays these
    c.receive(CMD, '{"event_id": "' + "a" * 300 + '"}')  # over 256 bytes
    c.receive("birdfy_collector/deadbeef/keep/set", "latest")  # a feeder that does not exist
    c.receive(f"birdfy_collector/{PID.upper()}/keep/set", "latest")
    c.receive(f"birdfy_collector/{PID}/keep/set/extra", "latest")
    for leaf in ("delete", "correct", "settings", "ai", "unkeep"):  # C7: no other command exists
        c.receive(f"birdfy_collector/{PID}/{leaf}/set", "latest")
    await asyncio.sleep(0.1)
    assert c.log == before and rows(linked.rig) == []


async def test_a_command_before_any_collection_still_answers(linked):
    store.upsert_feeder(linked.rig.db, S1, "Test Feeder")
    linked.client.receive(CMD, "latest")
    await until(lambda: linked.client.json(LAST_KEEP)["status"] == "waiting")


# --- feeder status ---


async def test_a_refused_status_read_makes_the_feeder_entities_unavailable_only(linked):
    await collected(linked)
    c = linked.client
    avail = f"birdfy_collector/{PID}/feeder/available"
    history, state = c.sent[f"birdfy_collector/{PID}/history"][0], c.json(STATE)
    assert c.sent[avail][0] == "online"
    linked.fake.status = "shadow_403"
    linked.rig.clock.t = T0 + HOUR
    await linked.svc.tick()
    await until(lambda: c.sent[avail][0] == "offline")
    assert linked.rig.one("SELECT status_state FROM feeder") == "not_allowed"
    assert c.json(STATE)["last_collection"] is not None
    assert c.sent[f"birdfy_collector/{PID}/history"][0] == history  # nothing changed
    assert c.json(STATE)["last_collection"] != state["last_collection"]  # a newer collection
    assert collect.last_success(linked.rig.db) == T0 + HOUR


async def test_a_single_missing_value_is_published_as_unknown(linked):
    await collected(linked)
    store.save_feeder_status(linked.rig.db, S1, T0 + 5, battery=None, charging=1,
                             wifi_signal=-60, connected=1, now=T0 + 5)
    linked.svc.publish("collected")
    await until(lambda: linked.client.json(f"birdfy_collector/{PID}/feeder")["battery"] is None)
    feeder = linked.client.json(f"birdfy_collector/{PID}/feeder")
    assert (feeder["charging"], feeder["wifi_signal"]) == (1, -60)
    assert linked.client.sent[f"birdfy_collector/{PID}/feeder/available"][0] == "online"
    cfg = json.loads(linked.client.sent[
        f"homeassistant/sensor/birdfy_collector_{PID}_battery/config"][0])
    assert "None" in cfg["value_template"] and "is none" in cfg["value_template"]


# --- secrets ---


async def test_no_serial_password_or_link_is_ever_published(linked):
    canaries = [S1, "password-for-tests", PASSWORD_HASH, "X-Amz-Signature", "photo-query-secret",
                "http://", "https://"]
    link = f"https://cdn.test/{S1}.jpeg?X-Amz-Signature=photo-query-secret"
    await collected(linked)
    linked.rig.db.execute(  # the newest maintenance run, after the real one
        "INSERT INTO run (job, started, finished, error) VALUES ('maintain', ?, ?, ?)",
        (T0 + 1, T0 + 2, f"failed for {S1} with password-for-tests {PASSWORD_HASH} at {link}"))
    store.upsert_feeder(linked.rig.db, S1, f"Feeder {S1}")  # a name that holds the serial
    linked.client.receive(CMD, S1)
    linked.client.receive(CMD, json.dumps({"event_id": FIRST}))
    linked.svc.publish("collected")
    await until(lambda: '"name":"Feeder ' in linked.client.sent[
        f"homeassistant/sensor/birdfy_collector_{PID}_battery/config"][0])
    await asyncio.sleep(0.1)
    for topic, payload, _ in linked.client.log:
        for canary in canaries:
            assert canary not in topic, (canary, topic)
            assert canary not in str(payload), (canary, topic)
    assert linked.client.json(STATE)["last_error"] != "none"


# --- no broker, and a broker that is down ---


async def test_with_no_broker_the_part_logs_once_and_finishes(fake, rig, caplog):
    caplog.set_level("INFO")
    svc = Service(rig.settings, rig.db, rig.clock, api=None)
    await asyncio.wait_for(part.run(svc), 2)
    assert [r.getMessage() for r in caplog.records if r.name == part.log.name] == [
        "MQTT is off: no broker is configured"]


async def test_app_mode_asks_the_supervisor_for_the_broker(rig, aiohttp_server, monkeypatch):
    from aiohttp import web

    seen = {}

    async def answer(request):
        seen["auth"] = request.headers.get("Authorization")
        return web.json_response({"result": "ok", "data": {
            "host": "core-mosquitto", "port": 8883, "username": "u", "password": "p", "ssl": True}})

    async def error(request):
        return web.json_response({"result": "error", "message": "no"}, status=400)

    app = web.Application()
    app.router.add_get("/ok", answer)
    app.router.add_get("/error", error)
    server = await aiohttp_server(app)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "token-for-tests")
    rig.settings.app_mode = True
    monkeypatch.setattr(part, "SUPERVISOR_URL", f"http://127.0.0.1:{server.port}/ok")
    assert await part.find_broker(rig.settings) == part.Broker("core-mosquitto", 8883, "u", "p", True)
    assert seen["auth"] == "Bearer token-for-tests"
    monkeypatch.setattr(part, "SUPERVISOR_URL", f"http://127.0.0.1:{server.port}/error")
    with pytest.raises(RuntimeError):
        await part.find_broker(rig.settings)
    rig.settings.values["mqtt_host"] = "mine.test"  # an explicit host wins over the supervisor
    assert (await part.find_broker(rig.settings)).host == "mine.test"


async def test_a_closed_port_leaves_collection_working(fake, rig):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # nothing listens here once the socket is closed
    rig.settings.values.update(mqtt_host="127.0.0.1", mqtt_port=port)
    fake.add_feeder(S1, events=3, photos_per_event=1)
    svc = rig.service(parts=[part])
    task = asyncio.create_task(svc.run())
    await svc.started.wait()
    await until(lambda: collect.last_success(rig.db) is not None)
    assert rig.one("SELECT COUNT(*) FROM visit") == 3
    svc.stop()
    assert await asyncio.wait_for(task, 10) == 0
