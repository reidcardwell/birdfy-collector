import sqlite3

import pytest
from factories import SERIAL, raw_event

from birdfy_collector import db, store


def test_connect_settings(tmp_path):
    conn = db.connect(tmp_path)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1


def test_visit_and_feeder_status_rows_cannot_be_deleted(tmp_path):
    conn = db.connect(tmp_path)
    store.upsert_feeder(conn, SERIAL, "Yard")
    store.store_event(conn, SERIAL, raw_event())
    store.save_feeder_status(conn, SERIAL, 1700000000, battery=80)
    with pytest.raises(sqlite3.DatabaseError, match="never deleted"):
        conn.execute("DELETE FROM visit")
    with pytest.raises(sqlite3.DatabaseError, match="never deleted"):
        conn.execute("DELETE FROM feeder_status")
    assert conn.execute("SELECT COUNT(*) FROM visit").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM feeder_status").fetchone()[0] == 1


def test_only_one_auto_ai_check_per_visit(tmp_path):
    conn = db.connect(tmp_path)
    store.upsert_feeder(conn, SERIAL, "Yard")
    serial, alarm = store.store_event(conn, SERIAL, raw_event())
    sql = "INSERT INTO ai_check (serial, alarm_id, trigger) VALUES (?, ?, ?)"
    conn.execute(sql, (serial, alarm, "auto"))
    conn.execute(sql, (serial, alarm, "asked"))
    conn.execute(sql, (serial, alarm, "asked"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, (serial, alarm, "auto"))


V2 = [
    "ALTER TABLE visit ADD COLUMN note TEXT",
    "UPDATE visit SET note = 'migrated'",
]


def _seed(conn):
    store.upsert_feeder(conn, SERIAL, "Yard")
    visit = store.store_event(conn, SERIAL, raw_event(labels=("House Finch (male)",)))
    store.set_species(conn, visit, [("Blue Jay", "")])
    conn.execute("UPDATE visit SET keep_all = 1")
    conn.execute("UPDATE photo SET kept = 1")
    return visit


def test_upgrade_keeps_data_and_writes_a_backup(tmp_path):
    conn = db.connect(tmp_path)
    visit = _seed(conn)
    conn.close()

    conn = db.connect(tmp_path, [db.V1, V2])
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    row = conn.execute("SELECT keep_all, note FROM visit").fetchone()
    assert (row["keep_all"], row["note"]) == (1, "migrated")
    assert conn.execute("SELECT kept FROM photo").fetchone()[0] == 1
    assert store.effective_species(conn, visit) == [("Blue Jay", "")]
    assert store.is_counted(conn, visit)

    backup = sqlite3.connect(tmp_path / "birdfy-before-v2.db")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 1
    assert backup.execute("SELECT COUNT(*) FROM visit").fetchone()[0] == 1
    backup.close()


def test_failing_migration_leaves_old_data_and_names_version(tmp_path):
    conn = db.connect(tmp_path)
    visit = _seed(conn)
    conn.close()

    bad = ["ALTER TABLE visit ADD COLUMN half_done TEXT", "THIS IS NOT SQL"]
    with pytest.raises(db.MigrationError, match="version 2"):
        db.connect(tmp_path, [db.V1, bad])

    conn = db.connect(tmp_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    columns = [r["name"] for r in conn.execute("PRAGMA table_info(visit)")]
    assert "half_done" not in columns
    assert conn.execute("SELECT keep_all FROM visit").fetchone()[0] == 1
    assert store.effective_species(conn, visit) == [("Blue Jay", "")]


def test_database_newer_than_program_is_refused(tmp_path):
    db.connect(tmp_path, [db.V1, V2]).close()
    with pytest.raises(db.MigrationError, match="newer"):
        db.connect(tmp_path)
