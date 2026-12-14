"""Rendering a template into a response."""

from aiohttp import web


def base_path(request) -> str:
    """The way back to the page's own root, so every link is relative."""
    return "../" * (request.path.count("/") - 1) or "./"


def render(request, template, status=200, **context) -> web.Response:
    app = request.app
    gate = app["access"]
    context.update(
        base=base_path(request),
        page_token=gate.token if app["mode"] == "ingress" else "",
        logout=app["mode"] == "password" and gate.session_ok(request),
    )
    html = app["templates"].get_template(template).render(**context)
    return web.Response(text=html, status=status, content_type="text/html")
