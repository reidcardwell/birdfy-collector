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

_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d{1,2}")
_BIRDFY_HOST = re.compile(r"(?:[a-z0-9-]+\.)+(?:nvts|netvue)\.co")


class BirdfyError(Exception):
    """Any failure talking to Birdfy. Messages never hold a URL, token or serial."""


class BirdfyAuthError(BirdfyError):
    """Login failed or the session was rejected."""


class BirdfyReplyError(BirdfyError):
    """Birdfy answered with something this client does not recognize."""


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
        self._relogged = False
        self._fallback = False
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
        used for the rest of this client's life. HTTP errors never trigger that.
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
        """A signed request. Logs in if there is no token; after a 401, logs in again once
        per client instance, then raises BirdfyAuthError."""
        while True:
            if self._store.token is None:
                await self.login()
            status, body = await self._transport(
                method, kind, path, self._auth_headers, params, json_body
            )
            if status == 401:
                if self._relogged:
                    raise BirdfyAuthError("Birdfy rejected the session")
                self._relogged = True
                self._store.clear_token()
                continue
            if status >= 400:
                raise BirdfyError(f"HTTP {status} from Birdfy API")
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
