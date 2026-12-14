import asyncio
import time

from birdfy_collector import db, files
from birdfy_collector.commands.collect import open_api
from birdfy_collector.service import Service

NAME = "serve"
HELP = "Run the collector: collection, maintenance and the parts, until stopped."
NEED_PAGE = True  # refuses to start without a page access mode


def add_arguments(parser):
    pass


async def main(settings) -> int:
    files.ensure_dirs(settings.data_dir)
    conn = db.connect(settings.data_dir)
    try:
        async with open_api(settings) as api:
            return await Service(settings, conn, time.time, api).run()
    finally:
        conn.close()


def run(args, settings) -> int:
    return asyncio.run(main(settings))
