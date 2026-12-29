"""Read-only client for Birdfy's undocumented cloud API.

The login, the request signing, the domain fallback, the response shapes and the AWS IoT
status read are taken from adkulik/ha-birdfy (MIT, Copyright (c) 2026 Adam Kulik); see
THIRD_PARTY.md. Live view, video and VicoHome are left out.

Nothing here writes to Birdfy. Tokens, serials and links are never put in an error message.
"""

import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

import aiohttp
from yarl import URL

from . import redact
from .ids import file_name, valid_alarm_id, valid_photo_name
from .session import SessionStore

log = logging.getLogger(__name__)

UCID = "b3cf543b57"
USER_AGENT = "Birdfy/1.19.2 (build 123960) NetvueSDK/1.6.1 Android/12"
LOGIN_HOST = "localweb.nvts.co"
CENTRAL_HOST = "centralapi.nvts.co"
DEFAULT_REGION = "eu-central-1"
VICOHOME_PRODUCTS = frozenset({"O01"})  # models whose status runs on VicoHome, not AWS IoT
PRIMARY_DOMAIN = ".nvts.co"
FALLBACK_DOMAIN = ".netvue.co"
API_TIMEOUT = aiohttp.ClientTimeout(total=30)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=60)
MAX_PHOTO_BYTES = 25 * 1024 * 1024
EVENT_PAGE_SIZE = 1000
LINK_BATCH = 20
# Seconds between logins while Birdfy keeps refusing new sessions: before the second login,
# then before each later one. A login made as the old session expires is refused, and one
# an hour later has worked, so the second comes with the next hourly collection.
RELOGIN_WAITS = (50 * 60, 6 * 3600)

_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d{1,2}")
_BIRDFY_HOST = re.compile(r"(?:[a-z0-9-]+\.)+(?:nvts|netvue)\.co")


class BirdfyError(Exception):
    """Any failure talking to Birdfy. Messages never hold a URL, token or serial."""


class BirdfyAuthError(BirdfyError):
    """Login failed or the session was rejected."""


class BirdfyReplyError(BirdfyError):
    """Birdfy answered with something this client does not recognize."""


class StatusError(BirdfyError):
    """The feeder status could not be read."""


class StatusNotAllowed(StatusError):
    """Birdfy or AWS refused the read (401 or 403), as for an account the feeder is shared with."""


class StatusUnavailable(StatusError):
    """The read failed for any other reason."""


class StatusUnsupported(StatusError):
    """The feeder's model reports its status another way, which is not supported."""


@dataclass(frozen=True)
class FeederStatus:
    """Each field is None when the reply lacks it, never 0 or False in its place."""

    battery: int | None  # percent
    charging: bool | None
    wifi_signal: int | None  # dBm
    connected: bool | None

    @classmethod
    def from_shadow(cls, shadow) -> "FeederStatus":
        state = shadow.get("state") if isinstance(shadow, dict) else None
        reported = state.get("reported") if isinstance(state, dict) else None
        if not isinstance(reported, dict):
            raise StatusUnavailable("The shadow has no state.reported")

        def sub(key):
            return reported[key] if isinstance(reported.get(key), dict) else {}

        def num(value):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            return value if ok else None

        def flag(value):
            return value if isinstance(value, bool) else None

        battery, net = sub("battery"), sub("netStatus")
        current, full = num(battery.get("capCur")), num(battery.get("capMax"))
        level = num(battery.get("level"))
        if current is not None and full:
            percent = round(current / full * 100)
        else:
            percent = None if level is None else round(level)
        wifi = num(net.get("wifiSignalStrength"))
        return cls(
            battery=None if percent is None else max(0, min(100, percent)),
            charging=flag(battery.get("charging")),
            wifi_signal=None if wifi is None else int(wifi),
            connected=flag(reported.get("connected")),
        )


@dataclass(frozen=True)
class Endpoints:
    """Scheme and port for every Birdfy and AWS host. Tests point real host names at a
    local server by changing these (and the resolver)."""

    scheme: str = "https"
    port: int | None = None

    def url(self, host: str, path: str) -> str:
        return f"{self.scheme}://{host if self.port is None else f'{host}:{self.port}'}{path}"


def hash_password(password: str) -> str:
    """The password form the Birdfy login expects (MD5 hex)."""
    return hashlib.md5(password.encode()).hexdigest()


def _hmac_hex(key: str, msg: str) -> str:
    return hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()


def signature(token: str, udid: str, user_id: str, ts: str) -> str:
    """Chained HMAC-SHA256 behind the x-nvs-signature header."""
    key = "nvs1" + token
    for msg in (UCID, udid, user_id, ts):
        key = _hmac_hex(key, msg)
    return _hmac_hex(key, "nvs1_request")


def _cloud_host(value) -> str | None:
    """The host of an `https` URL under nvts.co or netvue.co; anything else is None."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except (ValueError, AttributeError):
        return None
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or port not in (None, 443)
        or parts.username
        or parts.password
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or not _BIRDFY_HOST.fullmatch(host)
    ):
        return None
    return host


def _unwrap(data):
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        return {"ret": data.get("ret"), **data["data"]}
    return data


def _fields(data) -> str:
    return ", ".join(sorted(map(str, data))[:30]) if isinstance(data, dict) else type(data).__name__


_AWS_HOST = re.compile(r"(?:[a-z0-9-]+\.)+amazonaws\.com")
IOT_SERVICE = "iotdata"
STS_MARGIN = 300  # seconds before the keys expire


def _aws_host(value) -> str | None:
    """A bare host under amazonaws.com, or None."""
    try:
        parts = urlsplit(f"https://{value}")
        host = parts.hostname or ""
        ok = parts.netloc == host and parts.path == "" and not parts.query
    except (ValueError, AttributeError):
        return None
    return host if ok and _AWS_HOST.fullmatch(host) else None


def _sigv4_headers(netloc, path, region, keys, now=None) -> dict[str, str]:
    """AWS Signature V4 for a body-less GET to AWS IoT data."""
    now = now or datetime.now(UTC)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    signed = "host;x-amz-date;x-amz-security-token"
    canonical = "\n".join([
        "GET", path, "",
        f"host:{netloc}\nx-amz-date:{amz_date}\nx-amz-security-token:{keys['sessionToken']}\n",
        signed, hashlib.sha256(b"").hexdigest(),
    ])
    scope = f"{day}/{region}/{IOT_SERVICE}/aws4_request"
    to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    key = ("AWS4" + keys["secretAccessKey"]).encode()
    for msg in (day, region, IOT_SERVICE, "aws4_request"):
        key = hmac.new(key, msg.encode(), hashlib.sha256).digest()
    sig = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "x-amz-date": amz_date,
        "x-amz-security-token": keys["sessionToken"],
        "Authorization": f"AWS4-HMAC-SHA256 Credential={keys['accessKeyId']}/{scope}, "
        f"SignedHeaders={signed}, Signature={sig}",
    }


def _record_fields(event) -> dict[str, str]:
    """Where the visit's recording is stored, from its description. Without these the link
    reply names the visit but carries no photos."""
    description = event.get("description")
    if isinstance(description, str):
        try:
            description = json.loads(description)
        except ValueError:
            return {}
    if not isinstance(description, dict):
        return {}
    return {k: description[k] for k in ("recordDir", "recordUrl", "aiRecordDir")
            if isinstance(description.get(k), str) and description[k]}


def _picture_keys(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    return [p for p in value or [] if isinstance(p, str) and p]


@dataclass(frozen=True)
class Feeder:
    """One device on the account. The serial and the AWS details stay out of repr()."""

    serial: str = field(repr=False)
    name: str
    model: str | None
    product_code: str | None = None
    group_id: str | None = field(default=None, repr=False)
    iot_endpoint: str | None = field(default=None, repr=False)
    iot_region: str = DEFAULT_REGION
    on_iot: bool = True
    addx_serial: str | None = field(default=None, repr=False)
    on_addx: bool = False

    @property
    def is_vicohome(self) -> bool:
        """Models on the VicoHome platform, whose status is read another way."""
        return bool(self.addx_serial) and (
            self.on_addx or self.product_code in VICOHOME_PRODUCTS or not self.iot_endpoint
        )

    @classmethod
    def from_api(cls, data) -> "Feeder":
        if not isinstance(data, dict):
            raise BirdfyReplyError("devices: an entry is not an object")
        serial = data.get("serialNumber") or data.get("deviceSn") or data.get("sn")
        addx = data.get("addxSn")
        serial = serial or addx
        if not isinstance(serial, (str, int)) or not str(serial):
            raise BirdfyReplyError(f"devices: an entry has no serial; fields: {_fields(data)}")

        def text(*keys):
            value = next((data[k] for k in keys if data.get(k) not in (None, "")), None)
            return str(value) if isinstance(value, (str, int)) else None

        return cls(
            serial=str(serial),
            name=text("deviceName", "name") or "Birdfy",
            model=text("model", "modelNo", "deviceModel", "productCode"),
            product_code=text("productCode"),
            group_id=text("groupId"),
            iot_endpoint=text("iotEndpoint"),
            iot_region=text("iotRegion", "region") or DEFAULT_REGION,
            on_iot=data.get("onIot", True) is not False,
            addx_serial=text("addxSn"),
            on_addx=data.get("onAddx") is True,
        )


class BirdfyApi:
    def __init__(
        self,
        http_session: aiohttp.ClientSession,
        email: str,
        password_hash: str,
        session_store: SessionStore,
        endpoints: Endpoints = Endpoints(),
    ):
        self._http = http_session
        self._email = email.strip().lower()
        self._password_hash = password_hash
        self._store = session_store
        self._endpoints = endpoints
        self._relogged_at: float | None = None  # monotonic; None once a call has succeeded
        self._relogins = 0  # logins after a 401 since a call last succeeded
        self._fallback = False
        self._aws_keys: dict[str, tuple[dict[str, str], float]] = {}
        redact.register(password_hash)
        redact.register(session_store.token)
        redact.register(session_store.user_id)
        self._local_host = _cloud_host(session_store.local_endpoint) or LOGIN_HOST
        self._region = (
            session_store.region
            if session_store.region and _REGION.fullmatch(session_store.region)
            else DEFAULT_REGION
        )

    # --- transport ---

    def _host(self, kind: str, swapped: bool = True) -> str:
        host = {
            "login": LOGIN_HOST,
            "local": self._local_host,
            "api": f"{self._region}-api2{PRIMARY_DOMAIN}",
            "central": CENTRAL_HOST,
        }[kind]
        if swapped and self._fallback and host.endswith(PRIMARY_DOMAIN):
            host = host[: -len(PRIMARY_DOMAIN)] + FALLBACK_DOMAIN
        return host

    async def _transport(self, method, kind, path, headers_fn, params=None, json_body=None):
        """One request to a Birdfy host: returns (status, body bytes).

        When an nvts.co host does not resolve or connect, the same host under netvue.co is
        used from then on, once it has answered. HTTP errors never trigger that, and a failed
        request on the fallback sends the next one back to the primary domain.
        """
        for attempt in (1, 2):
            try:
                async with self._http.request(
                    method,
                    self._endpoints.url(self._host(kind), path),
                    headers=headers_fn(),
                    params=params,
                    json=json_body,
                    timeout=API_TIMEOUT,
                ) as resp:
                    return resp.status, await resp.read()
            except (aiohttp.ClientError, TimeoutError) as err:
                unreachable = isinstance(
                    err, (aiohttp.ClientConnectorError, aiohttp.ServerDisconnectedError)
                )
                if (
                    attempt == 1
                    and unreachable
                    and not self._fallback
                    and self._host(kind, False).endswith(PRIMARY_DOMAIN)
                ):
                    log.warning("A Birdfy host is unreachable; using %s from now on",
                                FALLBACK_DOMAIN)
                    self._fallback = True
                    continue
                self._fallback = False  # not shown to work: try the primary domain again
                raise BirdfyError(f"Request failed: {type(err).__name__}") from None

    def _auth_headers(self) -> dict[str, str]:
        ts = str(int(time.time() * 1000))
        token, user_id, udid = self._store.token, self._store.user_id, self._store.udid
        return {
            "Accept": "application/json",
            "Accept-Charset": "UTF-8",
            "User-Agent": USER_AGENT,
            "x-nvs-signature": signature(token, udid, user_id, ts),
            "x-nvs-time": ts,
            "x-nvs-ucid": UCID,
            "x-nvs-udid": udid,
            "x-nvs-userid": user_id,
            "x-nvs-version": '{"signature":2}',
        }

    async def login(self) -> None:
        payload = {
            "username": self._email,
            "password": self._password_hash,
            "locale": "en-US",
            "platform": 0,
        }
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "x-nvs-ucid": UCID,
            "x-nvs-udid": self._store.udid,
        }
        status, body = await self._transport(
            "POST", "login", "/v1/users/login/v2", lambda: headers, json_body=payload
        )
        try:
            data = _unwrap(json.loads(body))
        except ValueError:
            data = None
        if status >= 500:
            raise BirdfyError(f"HTTP {status} from Birdfy login")
        if not isinstance(data, dict):
            if status in (401, 403):
                raise BirdfyAuthError("Birdfy refused the login")
            raise BirdfyReplyError("login: reply is not a JSON object")
        token = data.get("token") or data.get("accessToken")
        user_id = data.get("userID") or data.get("userId") or data.get("userid")
        if status in (401, 403) or data.get("ret") not in (0, None) or not token or user_id is None:
            raise BirdfyAuthError("Birdfy refused the login")
        region = data.get("region") or DEFAULT_REGION
        local = data.get("localEndpoint")
        local_host = _cloud_host(local) if local else LOGIN_HOST
        if not isinstance(region, str) or not _REGION.fullmatch(region) or not local_host:
            raise BirdfyReplyError(
                f"login: region or localEndpoint not accepted; fields: {_fields(data)}"
            )
        token, user_id = str(token), str(user_id)
        redact.register(token)
        redact.register(user_id)
        self._region, self._local_host = region, local_host
        self._store.set_login(token, user_id, region, f"https://{local_host}")
        log.debug("Birdfy login ok")

    async def _call(self, method, kind, path, params=None, json_body=None) -> bytes:
        """A signed request. Logs in if there is no token; after a 401, logs in again.
        Until a call succeeds the logins are spaced by RELOGIN_WAITS, as every login
        sends an email; in between a 401 raises BirdfyAuthError."""
        while True:
            if self._store.token is None:
                await self.login()
            status, body = await self._transport(
                method, kind, path, self._auth_headers, params, json_body
            )
            if status == 401:
                now = time.monotonic()
                if self._relogged_at is not None:
                    wait = RELOGIN_WAITS[min(self._relogins, len(RELOGIN_WAITS)) - 1]
                    if now - self._relogged_at < wait:
                        raise BirdfyAuthError("Birdfy rejected the session")
                self._relogged_at = now
                self._relogins += 1
                self._store.clear_token()
                continue
            if status >= 400:
                raise BirdfyError(f"HTTP {status} from Birdfy API")
            self._relogged_at, self._relogins = None, 0  # works: the next expiry may log in
            return body

    @staticmethod
    def _reply(body: bytes, what: str) -> dict:
        try:
            data = json.loads(body)
        except ValueError:
            raise BirdfyReplyError(f"{what}: reply is not JSON") from None
        data = _unwrap(data)
        if not isinstance(data, dict):
            raise BirdfyReplyError(f"{what}: reply is a {_fields(data)}, not an object")
        if data.get("ret") not in (0, None):
            raise BirdfyReplyError(f"{what}: ret is not zero; fields: {_fields(data)}")
        return data

    @staticmethod
    def _need_list(data: dict, what: str, *keys: str) -> list:
        for key in keys:
            if isinstance(data.get(key), list):
                return data[key]
        raise BirdfyReplyError(f"{what}: no {' or '.join(keys)} list; fields: {_fields(data)}")

    # --- read calls ---

    async def feeders(self) -> list[Feeder]:
        body = await self._call("GET", "local", "/v1/devices/v3")
        data = self._reply(body, "devices")
        items = self._need_list(data, "devices", "devices", "deviceList")
        feeders = [Feeder.from_api(item) for item in items]
        for feeder in feeders:
            redact.register(feeder.serial)
        return feeders

    async def event_pages(self, serial: str):
        """Pages of raw events, newest first, following `startKey` to the end."""
        redact.register(serial)
        sent: list[str] = []
        while True:
            params = {"limit": EVENT_PAGE_SIZE, "ignoreAiLabels": "false", "reverse": 1}
            if sent:
                params["startKey"] = sent[-1]
            body = await self._call("GET", "api", f"/devices/{quote(serial, safe='')}/events",
                                    params)
            data = self._reply(body, "events")
            events = self._need_list(data, "events", "events")
            if not all(isinstance(e, dict) for e in events):
                raise BirdfyReplyError("events: an entry is not an object")
            yield events
            key = data.get("startKey")
            if key in (None, ""):
                return
            if not isinstance(key, (str, int)) or isinstance(key, bool):
                raise BirdfyReplyError("events: startKey is not text or a number")
            key = str(key)
            if sent and key == sent[-1]:
                return
            if key in sent:
                raise BirdfyReplyError("events: startKey went back to an older page")
            sent.append(key)

    async def photo_links(self, serial: str, raw_events: list[dict]) -> dict[str, dict[str, str]]:
        """Links for up to 20 visits: {alarm_id: {file_name: url}}. Never store or log them."""
        if len(raw_events) > LINK_BATCH:
            raise ValueError(f"at most {LINK_BATCH} visits per call")
        redact.register(serial)
        if not all(valid_alarm_id(e.get("alarmId")) for e in raw_events):
            raise ValueError("every visit needs a valid alarmId")
        wanted = {e["alarmId"] for e in raw_events}
        request = {
            "eventList": [
                {
                    "serialnumber": serial,
                    "alarmId": e["alarmId"],
                    "dataGroup": ["pic"],
                    "pic": e.get("pic") or "",
                    "pictureList": _picture_keys(e.get("pictureList")),
                    "type": e.get("type", 50),
                    **({"labelMask": e["labelMask"]} if e.get("labelMask") is not None else {}),
                    **_record_fields(e),
                }
                for e in raw_events
            ]
        }
        body = await self._call("POST", "central", "/event/downloadLink", json_body=request)
        data = self._reply(body, "downloadLink")
        links: dict[str, dict[str, str]] = {}
        for item in self._need_list(data, "downloadLink", "eventList"):
            alarm_id = str(item.get("alarmId")) if isinstance(item, dict) else ""
            if not valid_alarm_id(alarm_id):
                raise BirdfyReplyError("downloadLink: an entry has no usable alarmId")
            if alarm_id not in wanted:
                continue
            pics = item.get("picList") or []
            if not isinstance(pics, list):
                raise BirdfyReplyError("downloadLink: picList is not a list")
            names = links.setdefault(alarm_id, {})
            for url in pics:
                if not isinstance(url, str) or not url:
                    raise BirdfyReplyError("downloadLink: a picList entry is not a link")
                name = file_name(url)
                if not valid_photo_name(name):
                    raise BirdfyReplyError("downloadLink: a picList entry has an unusable name")
                names.setdefault(name, url)
        return links

    async def download(self, url: str) -> bytes:
        """One photo. No Birdfy headers go with it; the link itself is the credential."""
        try:
            async with self._http.get(URL(url, encoded=True), timeout=DOWNLOAD_TIMEOUT) as resp:
                if resp.status != 200:
                    raise BirdfyError(f"HTTP {resp.status} from the photo host")
                if (resp.content_length or 0) > MAX_PHOTO_BYTES:
                    raise BirdfyError("Photo is larger than the limit")
                chunks, size = [], 0
                async for chunk in resp.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > MAX_PHOTO_BYTES:
                        raise BirdfyError("Photo is larger than the limit")
                    chunks.append(chunk)
                return b"".join(chunks)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise BirdfyError(f"Photo download failed: {type(err).__name__}") from None

    # --- feeder status, from the feeder's AWS IoT shadow ---

    async def _sts_keys(self, group_id: str) -> dict[str, str]:
        cached = self._aws_keys.get(group_id)
        if cached and cached[1] - STS_MARGIN > time.time():
            return cached[0]
        try:
            status, body = await self._transport(
                "GET", "local", "/v1/sts/client", self._auth_headers,
                {"type": 1, "area": "global", "groupId": group_id},
            )
        except BirdfyError as err:
            raise StatusUnavailable(str(err)) from None
        if status in (401, 403):
            raise StatusNotAllowed(f"HTTP {status} from Birdfy for the AWS keys")
        if status != 200:
            raise StatusUnavailable(f"HTTP {status} from Birdfy for the AWS keys")
        try:
            data = self._reply(body, "sts")
        except BirdfyReplyError as err:
            raise StatusUnavailable(str(err)) from None
        keys = {k: data.get(k) for k in ("accessKeyId", "secretAccessKey", "sessionToken")}
        if not all(isinstance(v, str) and v for v in keys.values()):
            raise StatusUnavailable(f"sts: no AWS keys; fields: {_fields(data)}")
        for value in keys.values():
            redact.register(value)
        life = data.get("expireTime")
        life = float(life) if isinstance(life, (int, float)) and life > 0 else 3600.0
        if life > 10**9:  # an absolute time rather than a lifetime
            life = (life / 1000 if life > 10**12 else life) - time.time()
        self._aws_keys[group_id] = (keys, time.time() + life)
        return keys

    async def feeder_status(self, feeder: Feeder) -> FeederStatus:
        """Battery, charging, Wi-Fi and connection. Never logs in: an account the feeder is
        only shared with is refused every time, and each login sends an email."""
        if feeder.is_vicohome:
            raise StatusUnsupported("This model reports its status through VicoHome")
        host = _aws_host(feeder.iot_endpoint)
        if not (feeder.on_iot and feeder.group_id and host):
            raise StatusUnavailable("The device list gives no usable AWS IoT endpoint")
        if not _REGION.fullmatch(feeder.iot_region):
            raise StatusUnavailable("The device list gives an unusable AWS region")
        if self._store.token is None:
            raise StatusUnavailable("No Birdfy session to read the status with")
        keys = await self._sts_keys(feeder.group_id)
        netloc = host if self._endpoints.port is None else f"{host}:{self._endpoints.port}"
        path = f"/things/{quote(feeder.serial, safe='')}/shadow"
        headers = _sigv4_headers(netloc, path, feeder.iot_region, keys)
        try:
            async with self._http.get(
                f"{self._endpoints.scheme}://{netloc}{path}",
                headers=headers, timeout=API_TIMEOUT, allow_redirects=False,
            ) as resp:
                status, body = resp.status, await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StatusUnavailable(f"Status request failed: {type(err).__name__}") from None
        if status in (401, 403):
            self._aws_keys.pop(feeder.group_id, None)
            raise StatusNotAllowed(f"HTTP {status} from AWS IoT")
        if status != 200:
            raise StatusUnavailable(f"HTTP {status} from AWS IoT")
        try:
            shadow = json.loads(body)
        except ValueError:
            raise StatusUnavailable("The shadow reply is not JSON") from None
        return FeederStatus.from_shadow(shadow)
