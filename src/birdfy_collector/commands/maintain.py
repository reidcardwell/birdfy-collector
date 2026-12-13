import time

from birdfy_collector import db, maintain

NAME = "maintain"
HELP = "Finish interrupted moves, delete expired photos, write the snapshot."


def add_arguments(parser):
    parser.add_argument("--force", action="store_true",
                        help="delete expired, unmarked photos even if the safety stop applies")


def run(args, settings) -> int:
    conn = db.connect(settings.data_dir)
    with db.tx(conn):
        run_id = conn.execute("INSERT INTO run (job, started) VALUES ('maintain', ?)",
                              (int(time.time()),)).lastrowid
    errors = maintain.run_maintenance(
        conn, settings.data_dir, settings.keep_unmarked_days, force=args.force
    ).errors
    with db.tx(conn):
        conn.execute("UPDATE run SET finished = ?, error = ? WHERE id = ?",
                     (int(time.time()), "; ".join(errors) or None, run_id))
    conn.close()
    for e in errors:
        print("error: " + e)
    return 1 if errors else 0
