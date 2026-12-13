"""The photo page, served inside the service. Without it the program has no page, so it
is critical: if it cannot start, the program stops."""

import asyncio

from aiohttp import web

from ..web.app import create_app

CRITICAL = True


async def run(service) -> None:
    app = create_app(service)  # raises without an access mode
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        s = service.settings
        await web.TCPSite(runner, s.listen_address, s.listen_port).start()
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
