"""Home Assistant over MQTT: discovery, state and the Keep command.

This module knows nothing about paho. It talks to a client that has `publish`, `subscribe` and
`is_connected`, and is told about connections, messages and changes by parts/mqtt.py.

A home broker may have no access control, so the only command is Keep (C7). Topics use the
feeder's public id; no serial, link or secret is ever published.
"""

import json
import logging
import re
from datetime import datetime

from . import collect, history, keep_requests, redact, status
from .ids import valid_alarm_id

log = logging.getLogger(__name__)

BASE = "birdfy_collector"
STATUS = f"{BASE}/status"
STATE = f"{BASE}/state"
DISCOVERY = "homeassistant"
MAX_COMMAND = 256
LIMIT = 255  # the longest state Home Assistant accepts
COMMAND = re.compile(rf"{BASE}/([0-9a-f]{{8}})/keep/set")
COMMAND_FILTER = f"{BASE}/+/keep/set"
LINK = re.compile(r"https?://\S*")
MALFORMED = "Malformed command"
NONE = "{{ 'None' if value_json.%s is none else value_json.%s }}"


def topic(pid, leaf) -> str:
    return f"{BASE}/{pid}/{leaf}"


def _tpl(key) -> str:
    return NONE % (key, key)


def _flag(key) -> str:
    return (f"{{{{ 'ON' if value_json.{key} == 1 else 'OFF' if value_json.{key} == 0 "
            "else 'None' }}")


def _cut(text) -> str:
    return str(text)[:LIMIT]


def feeders(db) -> list:
    return db.execute(
        "SELECT serial, public_id, name, slug, status_state FROM feeder ORDER BY public_id"
    ).fetchall()


def _slug(feeder) -> str:
    return (feeder["slug"] or feeder["public_id"]).replace("-", "_")


# --- discovery ---------------------------------------------------------------------------


def _config(component, uid, entity, name, device, **extra) -> tuple:
    cfg = {"name": name, "unique_id": uid, "default_entity_id": f"{component}.{entity}",
           "has_entity_name": True, "device": device, **extra}
    return f"{DISCOVERY}/{component}/{uid}/config", cfg


def discovery(db, serials=()) -> list:
    """(topic, config) for every entity: one device for the collector, one per feeder."""
    me = {"identifiers": [BASE], "name": "Birdfy Collector", "manufacturer": "Birdfy Collector"}
    out = [
        _config("sensor", f"{BASE}_last_collection", f"{BASE}_last_collection", "Last collection",
                me, state_topic=STATE, value_template=_tpl("last_collection"),
                device_class="timestamp"),
        _config("sensor", f"{BASE}_last_error", f"{BASE}_last_error", "Last error", me,
                state_topic=STATE, value_template=_tpl("last_error")),
        _config("binary_sensor", f"{BASE}_photo_page", f"{BASE}_photo_page", "Photo page", me,
                state_topic=STATUS, payload_on="online", payload_off="offline",
                device_class="connectivity"),
    ]
    for f in feeders(db):
        pid, slug = f["public_id"], _slug(f)
        name = _hide(f["name"] or slug, serials)
        device = {"identifiers": [f"{BASE}_{pid}"], "name": name, "via_device": BASE,
                  "manufacturer": "Birdfy"}

        def one(component, leaf, label, pid=pid, slug=slug, device=device, **extra):
            return _config(component, f"{BASE}_{pid}_{leaf}", f"{BASE}_{slug}_{leaf}", label,
                           device, **extra)

        live = {"state_topic": topic(pid, "feeder"),
                "availability_topic": topic(pid, "feeder/available"),
                "payload_available": "online", "payload_not_available": "offline"}
        out += [
            one("sensor", "history", "History", state_topic=topic(pid, "history"),
                value_template="{{ value_json.total }}",
                json_attributes_topic=topic(pid, "history"), unit_of_measurement="visits"),
            one("sensor", "last_keep", "Last keep", state_topic=topic(pid, "last_keep"),
                value_template="{{ value_json.message }}",
                json_attributes_topic=topic(pid, "last_keep")),
            one("sensor", "battery", "Battery", device_class="battery",
                unit_of_measurement="%", value_template=_tpl("battery"), **live),
            one("sensor", "wifi_signal", "Wi-Fi signal", device_class="signal_strength",
                unit_of_measurement="dBm", value_template=_tpl("wifi_signal"), **live),
            one("binary_sensor", "charging", "Charging", device_class="battery_charging",
                value_template=_flag("charging"), **live),
            one("binary_sensor", "connected", "Connected", device_class="connectivity",
                value_template=_flag("connected"), **live),
            one("button", "keep_latest", "Keep latest", command_topic=topic(pid, "keep/set"),
                payload_press="latest", availability_topic=STATUS,
                payload_available="online", payload_not_available="offline"),
        ]
    return out


def _hide(text, serials) -> str:
    text = LINK.sub("[link]", redact.redact(text))
    for serial in serials:
        text = text.replace(serial, "feeder")
    return text


# --- state -------------------------------------------------------------------------------


def _iso(ts, tz):
    return None if ts is None else datetime.fromtimestamp(ts, tz).isoformat(timespec="seconds")


def collector_state(service, serials) -> dict:
    error = _hide(status.last_error(service.db), serials)
    last = collect.last_success(service.db)
    return {"last_collection": _iso(last, service.tz), "last_error": _cut(error)}


def feeder_state(db, serial, tz) -> dict:
    row = db.execute(
        "SELECT ts_utc, battery, charging, wifi_signal, connected FROM feeder_status "
        "WHERE serial = ? ORDER BY ts_utc DESC LIMIT 1", (serial,)
    ).fetchone()
    keys = ("battery", "charging", "wifi_signal", "connected")
    out = {k: (row[k] if row else None) for k in keys}
    out["read_at"] = _iso(row["ts_utc"], tz) if row else None
    return out


def keep_state(service, feeder) -> dict:
    """The newest keep request of the feeder, as stored."""
    row = service.db.execute(
        "SELECT id, alarm_id, requested_at, status, message FROM keep_request "
        "WHERE serial = ? ORDER BY id DESC LIMIT 1", (feeder["serial"],)
    ).fetchone()
    command = topic(feeder["public_id"], "keep/set")
    if row is None:
        return {"message": "No keep requests yet", "status": None, "event_id": None,
                "requested_at": None, "command_topic": command, "_id": 0}
    message = row["message"] or (keep_requests.SAVED if row["status"] == "waiting" else "")
    return {"message": _cut(message), "status": row["status"], "event_id": row["alarm_id"],
            "requested_at": _iso(row["requested_at"], service.tz), "command_topic": command,
            "_id": row["id"]}


def parse_command(payload: bytes):
    """("latest", None), ("event", id) or ("refused", reason)."""
    try:
        text = payload.decode("utf-8").strip()
    except UnicodeDecodeError:
        return "refused", MALFORMED
    if text == "latest":
        return "latest", None
    try:
        body = json.loads(text)
    except ValueError:
        return "refused", MALFORMED
    if not isinstance(body, dict) or set(body) != {"event_id"}:
        return "refused", MALFORMED
    if not valid_alarm_id(body["event_id"]):
        return "refused", "Malformed event id"
    return "event", body["event_id"]


class Bridge:
    def __init__(self, service, client):
        self.service, self.client = service, client
        self.local: dict[str, dict] = {}  # refusals that left no row, until a newer row exists

    # --- publishing ---

    def _put(self, name, payload, retain=True) -> None:
        if not self.client.is_connected():
            return  # everything is published again on the next connection
        text = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
        self.client.publish(name, text, qos=1, retain=retain)

    def _serials(self) -> list:
        return [f["serial"] for f in feeders(self.service.db)]

    def publish_discovery(self) -> None:
        for name, cfg in discovery(self.service.db, self._serials()):
            self._put(name, cfg)

    def publish_collector(self) -> None:
        self._put(STATE, collector_state(self.service, self._serials()))

    def publish_history(self, feeder) -> None:
        self._put(topic(feeder["public_id"], "history"), history.feeder_history(
            self.service.db, feeder["serial"], self.service.tz, self.service.clock()))

    def publish_feeder(self, feeder) -> None:
        pid = feeder["public_id"]
        self._put(topic(pid, "feeder"),
                  feeder_state(self.service.db, feeder["serial"], self.service.tz))
        self._put(topic(pid, "feeder/available"),
                  "online" if feeder["status_state"] == "ok" else "offline")

    def publish_keep(self, feeder) -> None:
        state = keep_state(self.service, feeder)
        local = self.local.get(feeder["public_id"])
        if local and local["_id"] >= state["_id"]:
            state = local
        self._put(topic(feeder["public_id"], "last_keep"),
                  {k: v for k, v in state.items() if k != "_id"})

    def publish_all(self) -> None:
        self.publish_discovery()
        self.publish_collector()
        for f in feeders(self.service.db):
            self.publish_history(f)
            self.publish_feeder(f)
            self.publish_keep(f)

    # --- events ---

    def connected(self) -> None:
        self.client.subscribe(COMMAND_FILTER, qos=1)
        self._put(STATUS, "online")
        self.publish_all()

    def on_change(self, change) -> None:
        if change == "collected":
            self.publish_all()
        elif change == "maintained":
            self.publish_collector()
        elif change in ("kept", "corrected"):
            for f in feeders(self.service.db):
                (self.publish_keep if change == "kept" else self.publish_history)(f)

    def on_message(self, name, payload: bytes, retained=False) -> None:
        """Only the command topic of a known feeder, and never a retained or large message."""
        match = COMMAND.fullmatch(name)
        if retained or len(payload) > MAX_COMMAND or not match:
            return
        feeder = next((f for f in feeders(self.service.db) if f["public_id"] == match[1]), None)
        if feeder is None:
            log.info("keep command for an unknown feeder ignored")
            return
        kind, value = parse_command(payload)
        if kind == "refused":
            self.local[match[1]] = {
                "message": value, "status": "refused", "event_id": None,
                "requested_at": _iso(self.service.clock(), self.service.tz),
                "command_topic": name, "_id": keep_state(self.service, feeder)["_id"] + 0.5}
        else:
            self.local.pop(match[1], None)
            self.service.request_keep(match[1], value)
        self.publish_keep(feeder)
