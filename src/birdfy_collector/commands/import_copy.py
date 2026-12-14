import asyncio
import sys
import time
from pathlib import Path

import aiohttp

from birdfy_collector import api, db, importer
from birdfy_collector import store as store_mod
from birdfy_collector.session import SessionStore

NAME = "import"
HELP = "Import a saved copy: events.jsonl and photos/<alarm id>/<file name>."


def add_arguments(parser):
    parser.add_argument("folder", help="The folder holding events.jsonl and photos/.")
    parser.add_argument("--feeder", help="Feeder name or public id the events belong to.")


def make_api(http, settings, session_store):
    return api.BirdfyApi(http, settings.birdfy_email, api.hash_password(settings.birdfy_password),
                         session_store)


def _fetch_devices(settings):
    """One call for the device list, reusing the saved session."""

    async def go():
        async with aiohttp.ClientSession() as http:
            session = SessionStore(settings.data_dir, settings.birdfy_email)
            return await make_api(http, settings, session).feeders()

    return lambda: asyncio.run(go())


def _fail(message) -> int:
    print(message, file=sys.stderr)
    return 2


def _print(rep):
    print(f"Events read: {rep.events_read}\nVisits added: {rep.visits_added}\n"
          f"Photos added: {rep.photos_added}\nPhotos already present: {rep.photos_present}\n"
          f"Photos expired and skipped: {rep.photos_expired}\nProblems: {len(rep.problems)}")
    for p in rep.problems:
        print("  " + p)
    if rep.out_of_space:
        print("Stopped copying photos: free space is below the min_free_gb setting. "
              "Run the import again to continue.")


def run(args, settings) -> int:
    folder = Path(args.folder)
    if not (folder / importer.EVENTS_FILE).is_file():
        return _fail(f"{importer.EVENTS_FILE} not found in {folder}")
    data_dir = settings.data_dir
    try:
        with importer.collection_lock(data_dir):
            conn = db.connect(data_dir)
            try:
                serial, name, in_db = importer.choose_feeder(
                    conn, folder, args.feeder, _fetch_devices(settings))
                if not in_db:
                    store_mod.upsert_feeder(conn, serial, name)
                started = int(time.time())
                run_id = conn.execute("INSERT INTO run (job, started) VALUES ('import', ?)",
                                      (started,)).lastrowid
                rep = importer.import_folder(conn, data_dir, folder, serial,
                                             settings.min_free_gb * 10**9)
                error = "; ".join(
                    (["free space below the limit"] if rep.out_of_space else [])
                    + ([f"{len(rep.problems)} problems"] if rep.problems else [])) or None
                conn.execute("UPDATE run SET finished = ?, error = ? WHERE id = ?",
                             (int(time.time()), error, run_id))
            finally:
                conn.close()
    except (importer.ImportAbort, api.BirdfyError) as e:
        return _fail(str(e))
    _print(rep)
    return 1 if error else 0
