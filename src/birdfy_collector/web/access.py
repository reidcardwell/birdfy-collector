"""Who may reach the page. One middleware around every route, static files included, so a
route added later is covered without anyone remembering to ask.

Only the address of the connection is trusted; X-Forwarded-For is never read.
"""

import hmac
import ipaddress
import secrets
from urllib.parse import urlsplit

from aiohttp import web

INGRESS_PEER = "172.30.32.2"  # Home Assistant's ingress proxy
SESSION_COOKIE = "birdfy_session"
SESSION_SECONDS = 7 * 86400
MAX_FAILURES = 10
WINDOW = 15 * 60
LOGIN = "/login"
# The login page needs its styles and icons before anyone is in.
PUBLIC_ASSETS = {"/static/theme.css", "/static/favicon.svg", "/static/touch-icon.png"}
SAFE = ("GET", "HEAD")


def same(a, b) -> bool:
    return hmac.compare_digest(str(a).encode(), str(b).encode())


def peer(request):
    info = request.transport.get_extra_info("peername") if request.transport else None
    if not info:
        return None
    try:
        addr = ipaddress.ip_address(info[0].split("%")[0])
    except ValueError:
        return info[0]
    return str(getattr(addr, "ipv4_mapped", None) or addr)


class Access:
    def __init__(self, settings, clock):
        self.s, self.clock, self.mode = settings, clock, settings.page_access
        self.token = secrets.token_urlsafe(32)  # ingress: must come back on every write
        self.sessions: dict[str, float] = {}
        self.failures: dict[str, list[float]] = {}
        self.secure = (settings.page_origin or "").lower().startswith("https:")

    # --- the check on every request ---

    @web.middleware
    async def middleware(self, request, handler):
        self.check_reader(request)
        if request.method not in SAFE:
            self.check_write(request)
        return await handler(request)

    def check_reader(self, request):
        if self.mode == "ingress":
            if peer(request) != INGRESS_PEER:
                raise web.HTTPForbidden(text="Forbidden")
        elif self.mode == "proxy-header":
            value = request.headers.get(self.s.proxy_header_name)
            if value is None or not same(value, self.s.proxy_header_value):
                raise web.HTTPForbidden(text="Forbidden")
        elif not self.public(request) and not self.session_ok(request):
            if request.method in SAFE and (request.path in ("/", "/species") or request.path.startswith("/view/")):
                depth = request.path.count("/") - 1
                raise web.HTTPSeeOther("../" * depth + LOGIN.lstrip("/"))
            raise web.HTTPUnauthorized(text="Log in first")

    def public(self, request) -> bool:
        return request.path == LOGIN or (request.path in PUBLIC_ASSETS and request.method in SAFE)

    def check_write(self, request):
        """Every request that is not a read needs proof that our own page sent it."""
        if self.mode == "ingress":  # Home Assistant's address is unknown: use a token
            ok = same(request.headers.get("X-Page-Token", ""), self.token)
        else:
            origin = (request.headers.get("Origin") or "").rstrip("/").lower()
            if self.s.page_origin:
                ok = origin == self.s.page_origin.rstrip("/").lower()
            else:
                host = (request.headers.get("Host") or "").lower()
                ok = bool(host) and urlsplit(origin).netloc == host
        if not ok:
            raise web.HTTPForbidden(text="Forbidden")

    # --- password mode: sessions and login limits ---

    def session_ok(self, request) -> bool:
        if self.mode != "password":
            return True
        expires = self.sessions.get(request.cookies.get(SESSION_COOKIE, ""))
        return expires is not None and expires > self.clock()

    def new_session(self, response) -> None:
        now = self.clock()
        self.sessions = {t: e for t, e in self.sessions.items() if e > now}
        token = secrets.token_urlsafe(32)
        self.sessions[token] = now + SESSION_SECONDS
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_SECONDS, path="/",
                            httponly=True, samesite="Strict", secure=self.secure)

    def end_session(self, request, response) -> None:
        self.sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
        response.del_cookie(SESSION_COOKIE, path="/")

    def retry_after(self, address) -> int:
        """Seconds until another attempt is allowed; 0 when one is."""
        now = self.clock()
        recent = [t for t in self.failures.get(address, []) if t > now - WINDOW]
        if len(self.failures) > 1000:
            self.failures = {a: [t for t in ts if t > now - WINDOW] for a, ts in self.failures.items()}
            self.failures = {a: ts for a, ts in self.failures.items() if ts}
        self.failures[address] = recent
        return int(recent[0] + WINDOW - now) + 1 if len(recent) >= MAX_FAILURES else 0

    def password_ok(self, address, given) -> bool:
        if same(given, self.s.page_password):
            return True
        self.failures.setdefault(address, []).append(self.clock())
        return False
