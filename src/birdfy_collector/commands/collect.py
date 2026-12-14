import asyncio
import contextlib
import sys
import time
from datetime import UTC, datetime

import aiohttp

from birdfy_collector import collect, db, files
from birdfy_collector.api import BirdfyApi, hash_password
from birdfy_collector.session import SessionStore

NAME = "collect"
HELP = "Collect new visits and photos from Birdfy once."


def add_arguments(parser):
    pass


def _now() -> int:
    return int(time.time())


def _stamp(ts) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


@contextlib.asynccontextmanager
async def open_api(settings):
    store = SessionStore(settings.data_dir, settings.birdfy_email)
    async with aiohttp.ClientSession() as http:
        yield BirdfyApi(
            http, settings.birdfy_email, hash_password(settings.birdfy_password), store
        )


async def main(settings) -> int:
    files.ensure_dirs(settings.data_dir)
    conn = db.connect(settings.data_dir)
    try:
        now, allowed = _now(), collect.next_allowed(conn)
        if now < allowed:
            print(f"Not collecting: the last collection was less than 15 minutes ago. "
                  f"Next allowed at {_stamp(allowed)}.")
            return 0
        async with open_api(settings) as api:
            result = await collect.run_collection(settings, conn, api, _now)
    finally:
        conn.close()
    if result.status == "busy":
        print("Not collecting: another collection is running.")
        return 0
    print(f"Collected {result.feeders} feeder(s): {result.new_visits} new visit(s), "
          f"{result.photos_saved} photo(s) saved, {result.photos_failed} photo failure(s).")
    if result.error:
        print(f"error: {result.error}", file=sys.stderr)
        return 1
    return 0


def run(args, settings) -> int:
    return asyncio.run(main(settings))
