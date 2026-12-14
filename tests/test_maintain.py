import os
import sqlite3
from argparse import Namespace
from types import SimpleNamespace

import pytest
from factories import SERIAL, jpeg_bytes, photo_name, raw_event

from birdfy_collector import db, files, keep, maintain, store
from birdfy_collector.commands import maintain as cmd

DAY = 86400
T0 = 1_700_000_000  # the visit time of the photos under test
DAYS = 10  # keep_unmarked_days in most tests
LIMIT = T0 + DAYS * DAY


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path)
    files.ensure_dirs(tmp_path)
    store.upsert_feeder(c, SERIAL, "Back Yard")
    return c


def add(conn, data_dir, alarm, ts=T0):
    """One visit with one saved photo on disk. Returns the photo id."""
    store.store_event(conn, SERIAL, raw_event(alarm, ts * 1000))
    store.save_photo(conn, data_dir, SERIAL, alarm, photo_name(ts * 1000, ts * 1000), jpeg_bytes())
    return conn.execute("SELECT id FROM photo WHERE alarm_id = ?", (alarm,)).fetchone()[0]


def pad(conn, data_dir, n=7, ts=LIMIT):
    """Recent photos that never expire in these tests; keeps one expiry under 25%."""
    return [add(conn, data_dir, f"pad-{i}", ts) for i in range(n)]


def photo(conn, pid):
    return conn.execute("SELECT * FROM photo WHERE id = ?", (pid,)).fetchone()


def path(conn, data_dir, pid, kept=False):
    row = conn.execute(keep.ROWS + "WHERE p.id = ?", (pid,)).fetchone()
    return files.photo_path(data_dir, row["public_id"], row["alarm_id"], row["filename"], kept)


def count(conn, table, where="1"):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


def run(conn, data_dir, now, days=DAYS, force=False):
    return maintain.run_maintenance(conn, data_dir, days, now=now, force=force)


def test_photo_survives_a_second_before_the_limit_and_goes_a_second_after(conn, tmp_path):
    pid = add(conn, tmp_path, "old")
    pad(conn, tmp_path)
    files.thumbnail(tmp_path, pid, path(conn, tmp_path, pid))
    assert run(conn, tmp_path, LIMIT - 1).errors == []
    assert photo(conn, pid)["deleted_at"] is None and path(conn, tmp_path, pid).exists()
    assert run(conn, tmp_path, LIMIT).errors == []  # exactly at the limit is not older than it
    assert photo(conn, pid)["deleted_at"] is None
    assert run(conn, tmp_path, LIMIT + 1).errors == []
    assert photo(conn, pid)["deleted_at"] == LIMIT + 1
    assert not path(conn, tmp_path, pid).exists()
    assert not files.thumb_path(tmp_path, pid).exists()
    assert count(conn, "photo", "deleted_at IS NULL") == 7  # the padding is untouched


def test_unkeeping_an_old_photo_gives_seven_days(conn, tmp_path):
    pid = add(conn, tmp_path, "old")
    pad(conn, tmp_path, ts=LIMIT + 100 * DAY)
    keep.keep_photos(conn, tmp_path, [pid])
    now = LIMIT + 50 * DAY  # long past its original expiry
    keep.unkeep_photos(conn, tmp_path, [pid], now=now)
    assert run(conn, tmp_path, now + 7 * DAY - 1).errors == []
    assert photo(conn, pid)["deleted_at"] is None and path(conn, tmp_path, pid).exists()
    assert run(conn, tmp_path, now + 7 * DAY + 1).errors == []
    assert photo(conn, pid)["deleted_at"] is not None and not path(conn, tmp_path, pid).exists()


def test_kept_photos_and_every_visit_row_survive_a_forced_run(conn, tmp_path):
    kept = add(conn, tmp_path, "kept")
    gone = add(conn, tmp_path, "gone")
    keep.keep_photos(conn, tmp_path, [kept])
    visits = count(conn, "visit")
    res = run(conn, tmp_path, LIMIT + 400 * DAY, force=True)
    assert res.errors == []
    assert path(conn, tmp_path, kept, kept=True).exists() and photo(conn, kept)["deleted_at"] is None
    assert photo(conn, gone)["deleted_at"] is not None and not path(conn, tmp_path, gone).exists()
    assert count(conn, "visit") == visits == 2
    with pytest.raises(sqlite3.IntegrityError):  # and the schema refuses to lose one
        conn.execute("DELETE FROM visit")


def test_expiry_claiming_first_refuses_a_later_keep(conn, tmp_path):
    pid = add(conn, tmp_path, "old")
    pad(conn, tmp_path)
    assert maintain.delete_expired(conn, tmp_path, DAYS, now=LIMIT + 1).deleted == 1
    res = keep.keep_photos(conn, tmp_path, [pid])
    assert (res.kept, res.refused) == ([], [pid])
    assert photo(conn, pid)["kept"] == 0 and not path(conn, tmp_path, pid).exists()
    assert not path(conn, tmp_path, pid, kept=True).exists()


def test_a_keep_that_wins_the_race_leaves_the_photo_kept_with_its_file(conn, tmp_path, monkeypatch):
    pid = add(conn, tmp_path, "old")
    pad(conn, tmp_path)
    real = maintain._expired

    def stale(conn_, now, days):  # the Keep lands after expiry chose its candidates
        out = real(conn_, now, days)
        keep.keep_photos(conn_, tmp_path, [pid])
        return out

    monkeypatch.setattr(maintain, "_expired", stale)
    res = maintain.delete_expired(conn, tmp_path, DAYS, now=LIMIT + 1)
    assert (res.expired, res.deleted) == (1, 0)
    row = photo(conn, pid)
    assert (row["kept"], row["deleted_at"]) == (1, None)
    assert path(conn, tmp_path, pid, kept=True).exists()


def test_a_keep_that_committed_before_expiry_is_never_deleted(conn, tmp_path):
    pid = add(conn, tmp_path, "old")
    pad(conn, tmp_path)
    keep.keep_photos(conn, tmp_path, [pid])
    assert maintain.delete_expired(conn, tmp_path, DAYS, now=LIMIT + 1).deleted == 0
    assert photo(conn, pid)["deleted_at"] is None and path(conn, tmp_path, pid, kept=True).exists()


def test_a_keep_interrupted_before_the_move_is_finished_by_maintenance(conn, tmp_path, monkeypatch):
    pid = add(conn, tmp_path, "old")
    pad(conn, tmp_path)

    def die(*a, **k):
        raise OSError("interrupted")

    monkeypatch.setattr(files, "move_photo", die)
    assert keep.keep_photos(conn, tmp_path, [pid]).kept == [pid]
    monkeypatch.undo()
    assert photo(conn, pid)["kept"] == 1 and path(conn, tmp_path, pid).exists()  # still in unkept
    res = run(conn, tmp_path, LIMIT + 1)  # long past expiry
    assert res.errors == []
    row = photo(conn, pid)
    assert (row["kept"], row["deleted_at"]) == (1, None)
    assert path(conn, tmp_path, pid, kept=True).exists() and not path(conn, tmp_path, pid).exists()


def test_unkeep_interrupted_before_the_move_is_finished_too(conn, tmp_path, monkeypatch):
    pid = add(conn, tmp_path, "old")
    keep.keep_photos(conn, tmp_path, [pid])
    monkeypatch.setattr(files, "move_photo", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    keep.unkeep_photos(conn, tmp_path, [pid], now=T0)
    monkeypatch.undo()
    assert run(conn, tmp_path, T0).errors == []
    assert path(conn, tmp_path, pid).exists() and not path(conn, tmp_path, pid, kept=True).exists()


def test_a_claim_whose_file_was_not_removed_is_finished_next_time(conn, tmp_path, monkeypatch):
    pid = add(conn, tmp_path, "old")
    pad(conn, tmp_path)
    files.thumbnail(tmp_path, pid, path(conn, tmp_path, pid))

    def fail(*a, **k):
        raise OSError("disk error")

    monkeypatch.setattr(maintain, "_remove_files", fail)
    res = run(conn, tmp_path, LIMIT + 1)
    assert any("expired photo" in e for e in res.errors)
    assert photo(conn, pid)["deleted_at"] is not None
    assert path(conn, tmp_path, pid).exists() and files.thumb_path(tmp_path, pid).exists()
    monkeypatch.undo()
    assert run(conn, tmp_path, LIMIT + 2).errors == []
    assert not path(conn, tmp_path, pid).exists() and not files.thumb_path(tmp_path, pid).exists()


def test_exactly_25_percent_deletes_but_just_over_deletes_nothing(conn, tmp_path):
    old = [add(conn, tmp_path, f"old-{i}") for i in range(4)]
    pad(conn, tmp_path, 12)  # 4 of 16
    res = run(conn, tmp_path, LIMIT + 1)
    assert res.errors == [] and res.delete.deleted == 4
    assert maintain.get_stop(conn) is None
    assert all(photo(conn, p)["deleted_at"] for p in old)


def test_just_over_25_percent_stops_and_force_then_deletes_only_the_expired(conn, tmp_path):
    old = [add(conn, tmp_path, f"old-{i}") for i in range(5)]
    recent = pad(conn, tmp_path, 11)  # 5 of 16
    res = run(conn, tmp_path, LIMIT + 1)
    assert res.delete.stopped and res.delete.deleted == 0
    assert count(conn, "photo", "deleted_at IS NOT NULL") == 0
    assert all(path(conn, tmp_path, p).exists() for p in old)
    (msg,) = res.errors
    assert "5 of 16" in msg and f"keep_unmarked_days set to {DAYS}" in msg
    stop = maintain.get_stop(conn)
    assert stop == {"count": 5, "total": 16, "at": LIMIT + 1}

    forced = maintain.delete_expired(conn, tmp_path, DAYS, now=LIMIT + 2, force=True)
    assert forced.deleted == 5
    assert maintain.get_stop(conn) is None
    assert all(photo(conn, p)["deleted_at"] for p in old)
    assert all(photo(conn, p)["deleted_at"] is None and path(conn, tmp_path, p).exists()
               for p in recent)


def test_force_spares_kept_unsaved_and_unexpired_photos(conn, tmp_path):
    expired = add(conn, tmp_path, "expired")
    kept = add(conn, tmp_path, "kept")
    fresh = add(conn, tmp_path, "fresh", LIMIT)
    keep.keep_photos(conn, tmp_path, [kept])
    store.store_event(conn, SERIAL, raw_event("pend", T0 * 1000))  # pending: never saved
    pending = conn.execute("SELECT id FROM photo WHERE alarm_id = 'pend'").fetchone()[0]
    assert run(conn, tmp_path, LIMIT + 1, force=True).errors == []
    assert photo(conn, expired)["deleted_at"] is not None
    for pid in (kept, fresh, pending):
        assert photo(conn, pid)["deleted_at"] is None
    assert path(conn, tmp_path, kept, kept=True).exists() and path(conn, tmp_path, fresh).exists()


def test_a_run_that_does_not_trip_clears_an_old_stop(conn, tmp_path):
    add(conn, tmp_path, "old")
    pad(conn, tmp_path, 1)
    assert run(conn, tmp_path, LIMIT + 1).delete.stopped
    assert maintain.get_stop(conn) is not None
    assert run(conn, tmp_path, T0).errors == []  # nothing expires now
    assert maintain.get_stop(conn) is None


def test_keep_zero_days_deletes_nothing_even_when_forced(conn, tmp_path):
    ids = [add(conn, tmp_path, f"v{i}") for i in range(4)]
    for force in (False, True):
        res = run(conn, tmp_path, T0 + 3000 * DAY, days=0, force=force)
        assert res.errors == [] and res.delete.deleted == 0
    assert all(photo(conn, p)["deleted_at"] is None and path(conn, tmp_path, p).exists()
               for p in ids)
    assert maintain.get_stop(conn) is None


def test_leftover_files_of_claimed_photos_are_removed(conn, tmp_path):
    pid = add(conn, tmp_path, "claimed")
    other = add(conn, tmp_path, "other")
    files.thumbnail(tmp_path, pid, path(conn, tmp_path, pid))
    conn.execute("UPDATE photo SET deleted_at = ? WHERE id = ?", (T0, pid))
    assert run(conn, tmp_path, T0).errors == []
    assert not path(conn, tmp_path, pid).exists() and not files.thumb_path(tmp_path, pid).exists()
    assert path(conn, tmp_path, other).exists()


def test_saved_photo_with_missing_file_goes_pending_or_unavailable(conn, tmp_path):
    now = T0 + 25 * DAY
    recent = add(conn, tmp_path, "recent", now - 19 * DAY)
    old = add(conn, tmp_path, "older", now - 21 * DAY)
    intact = add(conn, tmp_path, "intact", now - 21 * DAY)
    for pid in (recent, old):
        conn.execute("UPDATE photo SET attempts = 4, first_failed_at = 1 WHERE id = ?", (pid,))
        path(conn, tmp_path, pid).unlink()
    assert run(conn, tmp_path, now, days=0).errors == []
    r = photo(conn, recent)
    assert (r["status"], r["attempts"], r["first_failed_at"]) == ("pending", 0, None)
    assert photo(conn, old)["status"] == "unavailable"
    assert photo(conn, intact)["status"] == "saved"


def test_missing_kept_photo_is_an_error_and_not_reset(conn, tmp_path):
    pid = add(conn, tmp_path, "kept")
    keep.keep_photos(conn, tmp_path, [pid])
    path(conn, tmp_path, pid, kept=True).unlink()
    res = run(conn, tmp_path, T0 + DAY)
    assert any("kept photos have no file" in e for e in res.errors)
    assert photo(conn, pid)["status"] == "saved" and photo(conn, pid)["kept"] == 1
    assert (tmp_path / maintain.SNAPSHOT).exists()  # later steps still ran


def test_snapshot_opens_passes_the_check_and_holds_the_rows(conn, tmp_path):
    add(conn, tmp_path, "a")
    add(conn, tmp_path, "b")
    assert run(conn, tmp_path, T0, days=0).errors == []
    snap = sqlite3.connect(tmp_path / maintain.SNAPSHOT)
    try:
        assert snap.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert snap.execute("SELECT COUNT(*) FROM visit").fetchone()[0] == 2
        assert snap.execute("SELECT COUNT(*) FROM photo").fetchone()[0] == 2
    finally:
        snap.close()
    assert not (tmp_path / (maintain.SNAPSHOT + ".tmp")).exists()


def test_a_failed_integrity_check_keeps_the_previous_snapshot(conn, tmp_path, monkeypatch):
    add(conn, tmp_path, "a")
    maintain.snapshot(conn, tmp_path)
    before = (tmp_path / maintain.SNAPSHOT).read_bytes()
    add(conn, tmp_path, "b")

    real = sqlite3.connect

    class Bad(sqlite3.Connection):
        def execute(self, sql, *a):
            if sql == "PRAGMA integrity_check":
                return SimpleNamespace(fetchall=lambda: [("row 1 missing from index",)])
            return super().execute(sql, *a)

    monkeypatch.setattr(maintain.sqlite3, "connect", lambda t: real(t, factory=Bad))
    res = run(conn, tmp_path, T0, days=0)
    monkeypatch.undo()
    assert any("snapshot failed" in e and "integrity_check" in e for e in res.errors)
    assert (tmp_path / maintain.SNAPSHOT).read_bytes() == before
    assert not (tmp_path / (maintain.SNAPSHOT + ".tmp")).exists()


def test_a_failing_step_is_recorded_and_the_snapshot_still_runs(conn, tmp_path, monkeypatch):
    add(conn, tmp_path, "a")

    def boom(*a, **k):
        raise RuntimeError("step broke")

    monkeypatch.setattr(maintain, "finish_moves", boom)
    monkeypatch.setattr(maintain, "remove_leftovers", boom)
    res = run(conn, tmp_path, T0)
    assert any("finish moves failed: step broke" in e for e in res.errors)
    assert any("remove leftovers failed" in e for e in res.errors)
    assert (tmp_path / maintain.SNAPSHOT).exists()


def test_old_temporary_files_go_but_only_inside_unkept_and_thumbs(conn, tmp_path):
    now = T0 + 10 * DAY
    old_unkept = tmp_path / "photos/unkept/abc/x/.old.jpeg.tmp"
    new_unkept = tmp_path / "photos/unkept/abc/x/.new.jpeg.tmp"
    old_thumb = tmp_path / "thumbs/.7.jpg.tmp"
    old_kept = tmp_path / "photos/kept/abc/x/.old.jpeg.tmp"
    for p, age in ((old_unkept, 2 * DAY), (new_unkept, 100), (old_thumb, 2 * DAY),
                   (old_kept, 2 * DAY)):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        os.utime(p, (now - age, now - age))
    assert run(conn, tmp_path, now).errors == []
    assert not old_unkept.exists() and not old_thumb.exists()
    assert new_unkept.exists() and old_kept.exists()


def test_the_command_records_a_run_row_and_exits_one_on_error(conn, tmp_path, capsys):
    for i in range(3):
        add(conn, tmp_path, f"old-{i}", 1_000_000)  # every photo is long expired: over 25%
    conn.close()
    settings = SimpleNamespace(data_dir=str(tmp_path), keep_unmarked_days=DAYS)
    assert cmd.run(Namespace(force=False), settings) == 1
    assert "expiry stopped: 3 of 3" in capsys.readouterr().out
    c = db.connect(tmp_path)
    row = c.execute("SELECT * FROM run").fetchone()
    assert row["job"] == "maintain" and row["finished"] >= row["started"]
    assert "expiry stopped" in row["error"]
    assert count(c, "photo", "deleted_at IS NOT NULL") == 0
    c.close()
    assert cmd.run(Namespace(force=True), settings) == 0
    c = db.connect(tmp_path)
    assert count(c, "photo", "deleted_at IS NOT NULL") == 3
    assert c.execute("SELECT error FROM run ORDER BY id DESC").fetchone()[0] is None
    assert count(c, "visit") == 3
    c.close()
