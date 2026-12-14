"""SQLite database: connection, schema and migrations."""

import contextlib
import sqlite3
from pathlib import Path

DB_NAME = "birdfy.db"

V1 = [
    """CREATE TABLE feeder (
        serial TEXT PRIMARY KEY,
        public_id TEXT NOT NULL UNIQUE,
        name TEXT,
        slug TEXT UNIQUE,
        backfilled_at INTEGER,
        status_state TEXT CHECK (status_state IN ('ok','not_allowed','unavailable','unsupported')),
        status_checked_at INTEGER
    )""",
    """CREATE TABLE visit (
        serial TEXT NOT NULL REFERENCES feeder(serial),
        alarm_id TEXT NOT NULL,
        ts_utc INTEGER NOT NULL,
        is_bird INTEGER NOT NULL DEFAULT 0,
        keep_all INTEGER NOT NULL DEFAULT 0,
        verdict TEXT CHECK (verdict IN ('species','not_bird')),
        links_checked_at INTEGER,
        raw_json TEXT,
        PRIMARY KEY (serial, alarm_id)
    )""",
    """CREATE TABLE photo (
        id INTEGER PRIMARY KEY,
        serial TEXT NOT NULL,
        alarm_id TEXT NOT NULL,
        filename TEXT NOT NULL,
        shot_ts INTEGER,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending','saved','failed','unavailable')),
        kept INTEGER NOT NULL DEFAULT 0,
        unkept_at INTEGER,
        deleted_at INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        first_failed_at INTEGER,
        last_attempt_at INTEGER,
        FOREIGN KEY (serial, alarm_id) REFERENCES visit(serial, alarm_id),
        UNIQUE (serial, alarm_id, filename)
    )""",
    """CREATE TABLE visit_species (
        serial TEXT NOT NULL,
        alarm_id TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('birdfy','user')),
        species TEXT NOT NULL,
        sex TEXT NOT NULL DEFAULT '',
        FOREIGN KEY (serial, alarm_id) REFERENCES visit(serial, alarm_id),
        UNIQUE (serial, alarm_id, source, species, sex)
    )""",
    """CREATE TABLE ai_check (
        id INTEGER PRIMARY KEY,
        serial TEXT NOT NULL,
        alarm_id TEXT NOT NULL,
        trigger TEXT NOT NULL CHECK (trigger IN ('asked','auto')),
        provider TEXT,
        model TEXT,
        status TEXT,
        result_json TEXT,
        error TEXT,
        created_at INTEGER,
        finished_at INTEGER,
        FOREIGN KEY (serial, alarm_id) REFERENCES visit(serial, alarm_id)
    )""",
    """CREATE TABLE unreadable_event (
        serial TEXT NOT NULL REFERENCES feeder(serial),
        digest TEXT NOT NULL,
        raw_json TEXT NOT NULL,
        reason TEXT NOT NULL,
        first_seen INTEGER NOT NULL,
        PRIMARY KEY (serial, digest)
    )""",
    "CREATE INDEX visit_by_time ON visit(ts_utc)",
    (
        "CREATE INDEX photo_saved ON photo(serial, alarm_id) "
        "WHERE status = 'saved' AND deleted_at IS NULL"
    ),
    "CREATE UNIQUE INDEX ai_check_one_auto ON ai_check(serial, alarm_id) WHERE trigger = 'auto'",
    """CREATE TABLE feeder_status (
        serial TEXT NOT NULL REFERENCES feeder(serial),
        ts_utc INTEGER NOT NULL,
        battery INTEGER,
        charging INTEGER,
        wifi_signal INTEGER,
        connected INTEGER,
        PRIMARY KEY (serial, ts_utc)
    )""",
    "CREATE TABLE setting (key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE run (
        id INTEGER PRIMARY KEY,
        job TEXT NOT NULL,
        started INTEGER,
        finished INTEGER,
        error TEXT
    )""",
    """CREATE TABLE keep_request (
        id INTEGER PRIMARY KEY,
        serial TEXT NOT NULL,
        alarm_id TEXT,
        requested_at INTEGER,
        status TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting','done','refused')),
        message TEXT,
        finished_at INTEGER
    )""",
    """CREATE TRIGGER visit_no_delete BEFORE DELETE ON visit
        BEGIN SELECT RAISE(ABORT, 'visit rows are never deleted'); END""",
    """CREATE TRIGGER feeder_status_no_delete BEFORE DELETE ON feeder_status
        BEGIN SELECT RAISE(ABORT, 'feeder_status rows are never deleted'); END""",
]

# Each migration is a list of SQL statements; MIGRATIONS[i] upgrades version i to i + 1.
MIGRATIONS = [V1]


class MigrationError(Exception):
    pass


def connect(data_dir, migrations=None) -> sqlite3.Connection:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / DB_NAME, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        migrate(conn, MIGRATIONS if migrations is None else migrations)
    except BaseException:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def tx(conn):
    """One transaction; joins the caller's if one is already open."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _db_path(conn) -> Path:
    return Path(conn.execute("PRAGMA database_list").fetchone()[2])


def migrate(conn, migrations=MIGRATIONS):
    """Apply migrations past PRAGMA user_version. An existing database is copied first
    to birdfy-before-v<N>.db, where N is the version it is being upgraded to."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    target = len(migrations)
    if current > target:
        raise MigrationError(
            f"database is version {current}, newer than this program (version {target})"
        )
    if current == target:
        return
    if current > 0:
        backup = _db_path(conn).with_name(f"birdfy-before-v{target}.db")
        dest = sqlite3.connect(backup)
        try:
            conn.backup(dest)
        finally:
            dest.close()
    for version in range(current + 1, target + 1):
        try:
            with tx(conn):
                for statement in migrations[version - 1]:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {version}")
        except sqlite3.Error as e:
            raise MigrationError(f"migration to version {version} failed: {e}") from e
