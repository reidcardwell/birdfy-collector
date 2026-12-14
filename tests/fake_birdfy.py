"""A fake Birdfy cloud (and AWS IoT) for tests. Synthetic data only.

One local server answers for every host name; `LocalResolver` sends real host names
(`localweb.nvts.co`, `us-east-1-api2.nvts.co`, ...) to it. Request signatures are
recomputed here, independently of the client, and a wrong one is refused.
"""

import hashlib
import hmac
import json
import socket
from datetime import UTC, datetime
from urllib.parse import quote

from aiohttp import web
from aiohttp.abc import AbstractResolver
from factories import jpeg_bytes, photo_name, raw_event

UCID = "b3cf543b57"
EMAIL = "owner@example.com"
PASSWORD_HASH = "0123456789abcdef0123456789abcdef"
AWS_HOST = "data-ats.iot.us-east-1.amazonaws.com"


class LocalResolver(AbstractResolver):
    """Resolves everything to 127.0.0.1, except hosts ending in one of `failing`."""

    def __init__(self):
        self.failing: set[str] = set()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if any(host.endswith(suffix) for suffix in self.failing):
            raise OSError(f"cannot resolve {host}")
        return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET,
                 "proto": 0, "flags": 0}]

    async def close(self):
        pass


def _hmac(key: str, msg: str) -> str:
    return hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()


def expected_signature(token, udid, user_id, ts):
    key = "nvs1" + token
    for msg in (UCID, udid, user_id, ts):
        key = _hmac(key, msg)
    return _hmac(key, "nvs1_request")


def expected_sigv4(secret, token, netloc, path, region, amz_date):
    day = amz_date[:8]
    canonical = (f"GET\n{path}\n\nhost:{netloc}\nx-amz-date:{amz_date}\n"
                 f"x-amz-security-token:{token}\n\nhost;x-amz-date;x-amz-security-token\n"
                 f"{hashlib.sha256(b'').hexdigest()}")
    scope = f"{day}/{region}/iotdata/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = ("AWS4" + secret).encode()
    for part in (day, region, "iotdata", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()


def default_shadow():
    return {"state": {"reported": {
        "battery": {"capCur": 80, "capMax": 100, "charging": True},
        "netStatus": {"wifiSignalStrength": -61},
        "connected": True,
    }}}


class FakeBirdfy:
    def __init__(self):
        self.email, self.password_hash = EMAIL, PASSWORD_HASH
        self.user_id = "1001"
        self.region = "us-east-1"
        self.login_extra: dict = {}          # replaces fields in the login reply
        self.token = "valid-token-0"
        self.known_tokens = {self.token}
        self.feeders: dict[str, dict] = {}
        # switches
        self.page_size: int | None = None    # events per page; None = the client's limit
        self.fail_pages: dict[str, int] = {}  # startKey ("" = first page) -> HTTP status
        self.always_401 = False              # every signed request is answered 401
        self.odd: dict[str, str] = {}        # "devices"|"events"|"links" -> odd reply mode
        self.omit_links: set[str] = set()    # alarm ids left out of the link reply
        self.duplicate_main_link = False
        self.truncate_photos = False
        self.status = "ok"                   # see _shadow / _sts
        self.loop_keys = False               # paging goes back to the first key
        self.repeat_last_key = False         # the last page repeats the key it was sent
        # counters and records
        self.logins = 0
        self.bad_signatures = 0
        self.requests: list[tuple[str, str]] = []   # (method, path)
        self.hosts: list[str] = []
        self.event_params: list[dict] = []
        self.link_bodies: list[dict] = []
        self.photo_headers: list[dict] = []
        self.sts_requests = 0
        self.shadow_requests = 0
        self.sts_keys = {"accessKeyId": "AKIATESTKEY0001", "secretAccessKey": "secret-key-0001",
                         "sessionToken": "session-token-0001"}
        self._runner = None
        self.port = 0

    # --- data ---

    def add_feeder(self, serial, name="Test Feeder", events=3, photos_per_event=2, model="Q14",
                   vicohome=False, shadow=None):
        items = []
        photos = {}
        for i in range(events):
            alarm = f"{serial[-4:].lower()}-alarm-{i:04d}"
            ms = 1700000000000 + (events - i) * 60000
            names = [photo_name(ms, ms + n * 500, prefix=alarm) for n in range(photos_per_event)]
            photos[alarm] = names
            items.append(raw_event(alarm_id=alarm, alert_ms=ms, pic=names[0] if names else "",
                                   pictureList=",".join(names)))
        device = {"serialNumber": serial, "deviceName": name, "model": model,
                  "productCode": "O01" if vicohome else "Q14", "groupId": f"group-{serial[-4:]}",
                  "iotEndpoint": None if vicohome else AWS_HOST, "iotRegion": "us-east-1",
                  "onIot": not vicohome}
        if vicohome:
            device.update(addxSn=serial, onAddx=True)
        self.feeders[serial] = {"device": device, "events": items, "photos": photos,
                                "shadow": shadow if shadow is not None else default_shadow()}
        return items

    def expire_session(self):
        """The saved token stops working; the next login issues a new one."""
        self.token = None

    # --- server ---

    async def start(self):
        app = web.Application()
        app.router.add_post("/v1/users/login/v2", self._login)
        app.router.add_get("/v1/devices/v3", self._devices)
        app.router.add_get("/v1/sts/client", self._sts)
        app.router.add_get("/devices/{serial}/events", self._events)
        app.router.add_post("/event/downloadLink", self._links)
        app.router.add_get("/things/{serial}/shadow", self._shadow)
        app.router.add_get("/photo/{name}", self._photo)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    async def stop(self):
        await self._runner.cleanup()

    def photo_url(self, name):
        return f"http://127.0.0.1:{self.port}/photo/{name}?X-Amz-Signature=photo-query-secret"

    # --- handlers ---

    def _note(self, request):
        self.requests.append((request.method, request.path))
        self.hosts.append(request.host.split(":")[0])

    def _odd(self, kind):
        mode = self.odd.get(kind)
        if mode == "not_json":
            return web.Response(text="<html>maintenance</html>", content_type="text/html")
        if mode == "ret":
            return web.json_response({"ret": 5, "msg": "boom", "devices": [], "events": [],
                                      "eventList": []})
        if mode == "no_list":
            return web.json_response({"ret": 0, "something": "else"})
        if mode == "not_object":
            return web.json_response([1, 2, 3])
        return None

    def _signed(self, request):
        """None if the request is signed correctly with a live token, else the 401."""
        h = request.headers
        udid, user_id, ts = h.get("x-nvs-udid", ""), h.get("x-nvs-userid", ""), h.get("x-nvs-time", "")
        got = h.get("x-nvs-signature", "")
        match = next((t for t in self.known_tokens
                      if hmac.compare_digest(got, expected_signature(t, udid, user_id, ts))), None)
        if match is None or user_id != self.user_id or h.get("x-nvs-ucid") != UCID:
            self.bad_signatures += 1
            return web.json_response({"ret": 401}, status=401)
        if match != self.token or self.always_401:
            return web.json_response({"ret": 401}, status=401)
        return None

    async def _login(self, request):
        self._note(request)
        body = await request.json()
        if body.get("username") != self.email or body.get("password") != self.password_hash:
            return web.json_response({"ret": 1001, "msg": "bad credentials"}, status=401)
        self.logins += 1
        self.token = f"valid-token-{self.logins}"
        self.known_tokens.add(self.token)
        reply = {"ret": 0, "token": self.token, "userID": self.user_id, "region": self.region,
                 "localEndpoint": "https://localweb.nvts.co"}
        reply.update(self.login_extra)
        return web.json_response(reply)

    async def _devices(self, request):
        self._note(request)
        if (refused := self._signed(request)) is not None:
            return refused
        if (odd := self._odd("devices")) is not None:
            return odd
        return web.json_response(
            {"ret": 0, "devices": [f["device"] for f in self.feeders.values()]})

    async def _events(self, request):
        self._note(request)
        if (refused := self._signed(request)) is not None:
            return refused
        params = dict(request.query)
        self.event_params.append(params)
        if (odd := self._odd("events")) is not None:
            return odd
        key = params.get("startKey", "")
        if key in self.fail_pages:
            return web.json_response({"ret": 500}, status=self.fail_pages[key])
        feeder = self.feeders.get(request.match_info["serial"])
        if feeder is None:
            return web.json_response({"ret": 404}, status=404)
        size = self.page_size or int(params.get("limit", 100))
        start = int(key or 0)
        events = feeder["events"][start:start + size]
        reply = {"ret": 0, "events": events}
        if start + size < len(feeder["events"]):
            reply["startKey"] = str(start + size)
            if self.loop_keys and start >= 2 * size:
                reply["startKey"] = str(start - size)  # an older key than the one just sent
        elif self.repeat_last_key and key:
            reply["startKey"] = key
        return web.json_response(reply)

    async def _links(self, request):
        self._note(request)
        if (refused := self._signed(request)) is not None:
            return refused
        body = await request.json()
        self.link_bodies.append(body)
        if (odd := self._odd("links")) is not None:
            return odd
        out = []
        for item in body["eventList"]:
            feeder = self.feeders.get(item["serialnumber"])
            alarm = item["alarmId"]
            if feeder is None or alarm in self.omit_links or alarm not in feeder["photos"]:
                continue
            names = feeder["photos"][alarm]
            # Like the real service: without these the visit is named but has no photos.
            located = item.get("recordDir") and item.get("aiRecordDir")
            urls = [self.photo_url(n) for n in names] if located else []
            if self.duplicate_main_link and urls:
                urls.insert(0, urls[0])
            out.append({"alarmId": alarm, "picList": urls})
        return web.json_response({"ret": 0, "eventList": out})

    async def _photo(self, request):
        self._note(request)
        self.photo_headers.append(dict(request.headers))
        data = jpeg_bytes(size=(64, 36))
        if self.truncate_photos:
            resp = web.StreamResponse(headers={"Content-Length": str(len(data))})
            await resp.prepare(request)
            await resp.write(data[: len(data) // 2])
            request.transport.close()
            return resp
        return web.Response(body=data, content_type="image/jpeg")

    async def _sts(self, request):
        self._note(request)
        if (refused := self._signed(request)) is not None:
            return refused
        self.sts_requests += 1
        if self.status in ("sts_401", "sts_403", "sts_500"):
            return web.json_response({"ret": 1}, status=int(self.status[-3:]))
        return web.json_response({"ret": 0, **self.sts_keys, "expireTime": 3600})

    async def _shadow(self, request):
        self._note(request)
        self.shadow_requests += 1
        netloc = request.host
        path = request.raw_path
        auth = request.headers.get("Authorization", "")
        keys = self.sts_keys
        region = "us-east-1"
        amz_date = request.headers.get("x-amz-date", "")
        want = expected_sigv4(keys["secretAccessKey"], keys["sessionToken"], netloc, path, region,
                              amz_date)
        fresh = abs((datetime.now(UTC) - datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ")
                     .replace(tzinfo=UTC)).total_seconds()) < 300 if amz_date else False
        if (not auth.startswith(f"AWS4-HMAC-SHA256 Credential={keys['accessKeyId']}/")
                or not auth.endswith(f"Signature={want}")
                or request.headers.get("x-amz-security-token") != keys["sessionToken"]
                or not fresh):
            self.bad_signatures += 1
            return web.json_response({"message": "bad signature"}, status=403)
        if self.status in ("shadow_401", "shadow_403", "shadow_500"):
            return web.json_response({"message": "no"}, status=int(self.status[-3:]))
        if self.status == "shadow_not_json":
            return web.Response(text="nope")
        serial = request.match_info["serial"]
        feeder = self.feeders.get(serial)
        if feeder is None or quote(serial, safe="") != serial:
            return web.json_response({"message": "no such thing"}, status=404)
        return web.Response(text=json.dumps(feeder["shadow"]), content_type="application/json")
