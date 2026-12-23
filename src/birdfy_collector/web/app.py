"""The web app: its security headers, templates and routes."""

import asyncio
from pathlib import Path

from aiohttp import web
from jinja2 import Environment, FileSystemLoader

from ..settings import PAGE_ACCESS
from . import access as access_mod
from . import actions, grid, panels, photos, species
from . import ai as ai_routes
from .page import render

HERE = Path(__file__).parent
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'"
)


def security_headers(mode):
    """Headers for every response. Only ingress may be framed (Home Assistant shows the page in
    a frame), so no X-Frame-Options is ever sent and the frame limit lives in the CSP."""
    csp = CSP if mode == "ingress" else CSP + "; frame-ancestors 'none'"
    return {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "Cache-Control": "private",
    }


async def index(request):
    service = request.app["service"]
    return render(request, "grid.html", **grid.build(service, request.query),
                  **panels.build(request.app, service))


async def login_form(request):
    return render(request, "login.html")


async def login(request):
    gate, address = request.app["access"], access_mod.peer(request)
    form = await request.post()  # read the body first: no await between the limit and the check
    wait = gate.retry_after(address)
    if wait:
        response = render(request, "login.html", status=429,
                          message="Too many attempts. Try again later.")
        response.headers["Retry-After"] = str(wait)
        return response
    given = form.get("password", "")
    if not isinstance(given, str) or not gate.password_ok(address, given):
        return render(request, "login.html", status=401, message="That password is not right.")
    response = web.HTTPSeeOther("./")
    gate.new_session(response)
    raise response


async def logout(request):
    response = web.HTTPSeeOther("login")
    request.app["access"].end_session(request, response)
    raise response


def create_app(service) -> web.Application:
    s = service.settings
    mode = s.page_access
    if mode not in PAGE_ACCESS:
        raise ValueError("page_access is required: set it to one of " + ", ".join(PAGE_ACCESS))
    gate = access_mod.Access(s, service.clock)
    app = web.Application(middlewares=[gate.middleware])
    app.update({"access": gate, "service": service, "mode": mode, "thumb_lock": asyncio.Lock(),
                "templates": Environment(loader=FileSystemLoader(HERE / "templates"),
                                         autoescape=True)})
    headers = security_headers(mode)

    async def add_headers(request, response):
        response.headers.update(headers)

    app.on_response_prepare.append(add_headers)
    app.router.add_static("/static/", HERE / "static", name="static")
    app.router.add_get("/", index)
    app.router.add_get("/species", species.page)
    for name, handler in (("view", photos.view), ("photo", photos.photo), ("thumb", photos.thumb)):
        app.router.add_get(f"/{name}/{{id:[0-9]+}}", handler)
    actions.add_routes(app)
    ai_routes.add_routes(app)
    if mode == "password":
        app.router.add_get("/login", login_form)
        app.router.add_post("/login", login)
        app.router.add_post("/logout", logout)
    return app
