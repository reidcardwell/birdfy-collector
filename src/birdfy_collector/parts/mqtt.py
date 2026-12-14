"""The MQTT link to Home Assistant. Not critical: with no broker it logs once and finishes,
and a broker that is down never stops collection; paho reconnects in the background."""

import asyncio
import logging
import os
from dataclasses import dataclass

import aiohttp
import paho.mqtt.client as paho

from .. import redact
from ..db import tx
from ..mqtt import STATUS, Bridge

log = logging.getLogger(__name__)

CRITICAL = False
SUPERVISOR_URL = "http://supervisor/services/mqtt"
CHANGES = ("collected", "kept", "corrected", "maintained")
CLIENT_ID = "birdfy_collector"


@dataclass
class Broker:
    host: str
    port: int = 1883
    username: str | None = None
    password: str | None = None
    tls: bool = False


async def supervisor_broker(token) -> Broker:
    """The broker Home Assistant offers the App. Raises when the lookup fails, so the
    supervisor's backoff retries it (the broker App may register later)."""
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http,
            http.get(SUPERVISOR_URL, headers={"Authorization": f"Bearer {token}"}) as resp,
        ):
            body = await resp.json(content_type=None)
            if resp.status != 200 or not isinstance(body, dict) or body.get("result") == "error":
                raise RuntimeError(f"the Supervisor has no MQTT service (HTTP {resp.status})")
        data = body["data"]
        broker = Broker(data["host"], int(data.get("port", 1883)), data.get("username"),
                        data.get("password"), bool(data.get("ssl")))
    except (aiohttp.ClientError, TimeoutError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"the Supervisor MQTT lookup failed: {exc!r}") from exc
    redact.register(broker.password)
    return broker


async def find_broker(settings) -> Broker | None:
    if settings.mqtt_host:
        return Broker(settings.mqtt_host, settings.mqtt_port, settings.mqtt_username,
                      settings.mqtt_password, settings.mqtt_tls)
    token = os.environ.get("SUPERVISOR_TOKEN")
    if settings.app_mode and token:
        return await supervisor_broker(token)
    return None


def make_client(broker):
    """The one place that builds a paho client; tests replace it."""
    client = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id=CLIENT_ID)
    if broker.username:
        client.username_pw_set(broker.username, broker.password)
    if broker.tls:
        client.tls_set()
    client.reconnect_delay_set(min_delay=1, max_delay=60)
    return client


LINK_KEY = "mqtt_connected"


def mark_link(service, up: bool) -> None:
    """Record whether the broker is connected, for the diagnostics command to read."""
    try:
        with tx(service.db):
            service.db.execute(
                "INSERT INTO setting (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (LINK_KEY, "1" if up else "0"))
    except Exception:
        log.debug("the MQTT state could not be stored", exc_info=True)


async def run(service) -> None:
    broker = await find_broker(service.settings)
    if broker is None:
        log.info("MQTT is off: no broker is configured")
        return
    mark_link(service, False)
    loop = asyncio.get_running_loop()
    inbox: asyncio.Queue = asyncio.Queue()
    state = {"down": False}

    def post(*item) -> None:  # paho calls back on its own thread
        try:
            loop.call_soon_threadsafe(inbox.put_nowait, item)
        except RuntimeError:
            pass  # the loop is closed: the program is stopping

    def on_connect(client, userdata, flags, reason, properties=None) -> None:
        if reason.is_failure:
            on_fail(client, userdata)
            return
        state["down"] = False
        post("connected")

    def on_fail(client, userdata, *args) -> None:
        post("down")
        if not state["down"]:
            state["down"] = True
            log.warning("MQTT broker %s:%s is not reachable; will keep trying",
                        broker.host, broker.port)

    def on_message(client, userdata, msg) -> None:
        post("message", msg.topic, bytes(msg.payload), bool(msg.retain))

    client = make_client(broker)
    client.will_set(STATUS, "offline", qos=1, retain=True)
    client.on_connect, client.on_connect_fail, client.on_message = on_connect, on_fail, on_message
    client.on_disconnect = on_fail
    bridge = Bridge(service, client)
    changes = service.subscribe()

    async def forward() -> None:
        while True:
            change = await changes.get()
            if change in CHANGES:
                post("change", change)

    forwarder = asyncio.create_task(forward())
    client.connect_async(broker.host, broker.port)
    client.loop_start()
    try:
        while True:
            kind, *rest = await inbox.get()
            try:
                if kind == "down":
                    mark_link(service, False)
                elif kind == "connected":
                    mark_link(service, True)
                    log.info("MQTT connected to %s:%s", broker.host, broker.port)
                    bridge.connected()
                elif kind == "message":
                    bridge.on_message(*rest)
                else:
                    bridge.on_change(*rest)
            except Exception:
                log.exception("MQTT %s could not be handled", kind)
    finally:
        forwarder.cancel()
        service.unsubscribe(changes)
        mark_link(service, False)
        try:
            if client.is_connected():  # a clean disconnect does not fire the Last Will
                client.publish(STATUS, "offline", qos=1, retain=True).wait_for_publish(2)
            client.disconnect()
        except Exception:
            log.debug("MQTT shutdown was not clean", exc_info=True)
        client.loop_stop()
