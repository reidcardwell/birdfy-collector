import pytest
from factories import SERIAL, jpeg_bytes, photo_name, raw_event

from birdfy_collector import db, files, keep, store

DAY = 86400
T0 = 1_700_000_000


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path)
    files.ensure_dirs(tmp_path)
    store.upsert_feeder(c, SERIAL, "Back Yard")
    return c


def add_visit(conn, data_dir, alarm="alarm-0001", ts=T0, shots=2):
    """A visit with saved photos on disk. Returns the photo ids."""
    store.store_event(conn, SERIAL, raw_event(alarm, ts * 1000))
    names = [photo_name(ts * 1000, ts * 1000 + 1000 * n) for n in range(shots)]
    store.add_photo_names(conn, SERIAL, alarm, names)
    for n in names:
        store.save_photo(conn, data_dir, SERIAL, alarm, n, jpeg_bytes())
    return [r[0] for r in conn.execute(
        "SELECT id FROM photo WHERE alarm_id = ? ORDER BY id", (alarm,))]


def where(conn, data_dir, pid):
    row = conn.execute(keep.ROWS + "WHERE p.id = ?", (pid,)).fetchone()
    return [k for k in (True, False) if files.photo_path(
        data_dir, row["public_id"], row["alarm_id"], row["filename"], k).exists()]


def photo(conn, pid):
    return conn.execute("SELECT * FROM photo WHERE id = ?", (pid,)).fetchone()


def test_keep_photos_sets_flag_and_moves_only_those_files(conn, tmp_path):
    a, b = add_visit(conn, tmp_path)
    res = keep.keep_photos(conn, tmp_path, [a])
    assert (res.kept, res.refused) == ([a], [])
    assert photo(conn, a)["kept"] == 1 and photo(conn, b)["kept"] == 0
    assert where(conn, tmp_path, a) == [True]
    assert where(conn, tmp_path, b) == [False]


def test_keeping_an_expired_photo_is_refused_and_nothing_changes(conn, tmp_path):
    a, b = add_visit(conn, tmp_path)
    conn.execute("UPDATE photo SET deleted_at = ? WHERE id = ?", (T0, a))
    res = keep.keep_photos(conn, tmp_path, [a, b])
    assert (res.kept, res.refused) == ([b], [a])
    assert photo(conn, a)["kept"] == 0


def test_keeping_a_kept_photo_succeeds_and_changes_nothing(conn, tmp_path):
    (a, _) = add_visit(conn, tmp_path)
    keep.keep_photos(conn, tmp_path, [a])
    before = dict(photo(conn, a))
    res = keep.keep_photos(conn, tmp_path, [a])
    assert res.kept == [a] and dict(photo(conn, a)) == before
    assert where(conn, tmp_path, a) == [True]


def test_keep_visit_covers_photos_that_arrive_later(conn, tmp_path):
    a, b = add_visit(conn, tmp_path)
    res = keep.keep_visit(conn, tmp_path, SERIAL, "alarm-0001")
    assert sorted(res.kept) == [a, b]
    assert conn.execute("SELECT keep_all FROM visit").fetchone()[0] == 1
    late = photo_name(T0 * 1000, T0 * 1000 + 99000)
    path = store.save_photo(conn, tmp_path, SERIAL, "alarm-0001", late, jpeg_bytes())
    assert path.parent.parent.parent.name == "kept" and path.exists()
    assert conn.execute("SELECT kept FROM photo WHERE filename = ?", (late,)).fetchone()[0] == 1


def test_keep_visit_refuses_the_expired_photos_of_the_visit(conn, tmp_path):
    a, b = add_visit(conn, tmp_path)
    conn.execute("UPDATE photo SET deleted_at = ? WHERE id = ?", (T0, a))
    res = keep.keep_visit(conn, tmp_path, SERIAL, "alarm-0001")
    assert (res.kept, res.refused) == ([b], [a])


def test_unkeep_clears_flag_stamps_time_and_moves_back(conn, tmp_path):
    a, b = add_visit(conn, tmp_path)
    keep.keep_photos(conn, tmp_path, [a, b])
    assert keep.unkeep_photos(conn, tmp_path, [a], now=T0 + 5) == [a]
    row = photo(conn, a)
    assert (row["kept"], row["unkept_at"]) == (0, T0 + 5)
    assert where(conn, tmp_path, a) == [False]
    assert where(conn, tmp_path, b) == [True]
    assert keep.unkeep_photos(conn, tmp_path, [a], now=T0 + 9) == []  # already unmarked
    assert photo(conn, a)["unkept_at"] == T0 + 5


def test_unkeep_visit_also_clears_keep_all(conn, tmp_path):
    a, b = add_visit(conn, tmp_path)
    keep.keep_visit(conn, tmp_path, SERIAL, "alarm-0001")
    assert sorted(keep.unkeep_visit(conn, tmp_path, SERIAL, "alarm-0001", now=T0 + 1)) == [a, b]
    assert conn.execute("SELECT keep_all FROM visit").fetchone()[0] == 0
    assert where(conn, tmp_path, a) == [False] and where(conn, tmp_path, b) == [False]


def test_expires_at_rule():
    p = {"status": "saved", "kept": 0, "unkept_at": None, "deleted_at": None}
    assert keep.expires_at(T0, p, 90) == T0 + 90 * DAY
    assert keep.expires_at(T0, {**p, "unkept_at": T0 + 100 * DAY}, 90) == T0 + 107 * DAY
    assert keep.expires_at(T0, {**p, "unkept_at": T0 + 1 * DAY}, 90) == T0 + 90 * DAY
    assert keep.expires_at(T0, {**p, "kept": 1}, 90) is None
    assert keep.expires_at(T0, p, 0) is None
    assert keep.expires_at(T0, {**p, "unkept_at": T0}, 0) is None
    assert keep.expires_at(T0, {**p, "status": "pending"}, 90) is None
    assert keep.expires_at(T0, {**p, "deleted_at": T0}, 90) is None
