import pytest
from factories import SERIAL, jpeg_bytes, photo_name, raw_event
from PIL import Image

from birdfy_collector import db, files, store


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path)
    files.ensure_dirs(tmp_path)
    store.upsert_feeder(c, SERIAL, "Back Yard")
    return c


def count(conn, table, where="1"):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


def test_feeder_slug_set_once_and_made_unique(conn):
    pid = store.upsert_feeder(conn, SERIAL, "Renamed")
    row = conn.execute("SELECT * FROM feeder WHERE serial = ?", (SERIAL,)).fetchone()
    assert (row["public_id"], row["name"], row["slug"]) == (pid, "Renamed", "back-yard")
    other = store.upsert_feeder(conn, "OTHERSERIAL", "Back Yard")
    slug = conn.execute("SELECT slug FROM feeder WHERE serial = 'OTHERSERIAL'").fetchone()[0]
    assert slug == f"back-yard-{other}"


def test_storing_an_event_twice_gives_one_visit_and_one_photo(conn):
    raw = raw_event()
    v1 = store.store_event(conn, SERIAL, raw)
    v2 = store.store_event(conn, SERIAL, raw)
    assert v1 == v2
    assert count(conn, "visit") == 1
    assert count(conn, "visit_species") == 1
    photo = conn.execute("SELECT * FROM photo").fetchone()
    assert (photo["status"], photo["filename"]) == ("pending", photo_name(1700000000000, 1700000000000))
    assert photo["shot_ts"] == 1700000000


def test_store_event_without_replace_keeps_existing_visit(conn):
    visit = store.store_event(conn, SERIAL, raw_event(labels=("House Finch",)))
    store.store_event(conn, SERIAL, raw_event(labels=("Blue Jay",)), replace=False)
    assert store.effective_species(conn, visit) == [("House Finch", "")]


def test_later_species_replaces_earlier_birdfy_answer(conn):
    visit = store.store_event(conn, SERIAL, raw_event(labels=("Bird",)))
    assert store.effective_species(conn, visit) == []
    store.store_event(conn, SERIAL, raw_event(labels=("Blue Jay",)))
    assert store.effective_species(conn, visit) == [("Blue Jay", "")]
    store.store_event(conn, SERIAL, raw_event(labels=("House Finch (male)",)))
    assert store.effective_species(conn, visit) == [("House Finch", "male")]
    assert count(conn, "visit_species") == 1


def test_two_sexes_of_one_species_are_two_rows_but_one_count(conn):
    visit = store.store_event(
        conn, SERIAL, raw_event(labels=("House Finch (male)", "House Finch (female)")))
    assert count(conn, "visit_species") == 2
    assert store.effective_species(conn, visit) == [("House Finch", "female"), ("House Finch", "male")]
    assert store.is_counted(conn, visit)


def test_correction_survives_restore_and_can_be_undone(conn):
    raw = raw_event(labels=("House Finch (male)",))
    visit = store.store_event(conn, SERIAL, raw)
    store.set_species(conn, visit, [("Purple Finch", "male")])
    assert store.effective_species(conn, visit) == [("Purple Finch", "male")]
    store.store_event(conn, SERIAL, raw)
    store.store_event(conn, SERIAL, raw_event(labels=("Blue Jay",)))
    assert store.effective_species(conn, visit) == [("Purple Finch", "male")]
    assert count(conn, "visit_species", "source = 'birdfy'") == 1
    store.clear_correction(conn, visit)
    assert store.effective_species(conn, visit) == [("Blue Jay", "")]
    assert count(conn, "visit_species", "source = 'user'") == 0


def test_not_bird_verdict_removes_the_visit_from_counts_and_can_be_undone(conn):
    visit = store.store_event(conn, SERIAL, raw_event())
    assert store.is_counted(conn, visit)
    store.set_not_bird(conn, visit)
    assert not store.is_counted(conn, visit)
    assert store.effective_species(conn, visit) == []
    store.store_event(conn, SERIAL, raw_event())
    assert not store.is_counted(conn, visit)
    store.clear_correction(conn, visit)
    assert store.is_counted(conn, visit)


def test_user_can_count_a_visit_birdfy_called_not_a_bird(conn):
    visit = store.store_event(conn, SERIAL, raw_event(labels=("Bird",)))
    assert not store.is_counted(conn, visit)
    store.set_species(conn, visit, [("Blue Jay", "")])
    assert store.is_counted(conn, visit)


def test_save_photo_goes_to_unkept_then_kept_with_keep_all(conn, tmp_path):
    visit = store.store_event(conn, SERIAL, raw_event())
    name = photo_name(1700000000000, 1700000000000)
    path = store.save_photo(conn, tmp_path, *visit, name, jpeg_bytes())
    assert path.is_file() and "photos/unkept" in path.as_posix()
    row = conn.execute("SELECT * FROM photo").fetchone()
    assert (row["status"], row["kept"]) == ("saved", 0)

    conn.execute("UPDATE visit SET keep_all = 1")
    later = photo_name(1700000000000, 1700000005000, "def")
    path2 = store.save_photo(conn, tmp_path, *visit, later, jpeg_bytes())
    assert path2.is_file() and "photos/kept" in path2.as_posix()
    assert conn.execute("SELECT kept FROM photo WHERE filename = ?", (later,)).fetchone()[0] == 1
    assert not list((tmp_path / "photos/unkept").rglob("def_*"))


def test_truncated_jpeg_raises_and_leaves_no_file(conn, tmp_path):
    visit = store.store_event(conn, SERIAL, raw_event())
    name = photo_name(1700000000000, 1700000000000)
    with pytest.raises(files.CorruptImage):
        store.save_photo(conn, tmp_path, *visit, name, jpeg_bytes(size=(200, 200))[:-300][:400])
    assert [p for p in (tmp_path / "photos").rglob("*") if p.is_file() and p.name != "CACHEDIR.TAG"] == []
    assert conn.execute("SELECT status FROM photo").fetchone()[0] == "pending"


def test_deleted_photo_is_never_brought_back(conn, tmp_path):
    visit = store.store_event(conn, SERIAL, raw_event())
    name = photo_name(1700000000000, 1700000000000)
    conn.execute("UPDATE photo SET deleted_at = 1700000000")
    assert store.save_photo(conn, tmp_path, *visit, name, jpeg_bytes()) is None
    assert [p for p in (tmp_path / "photos").rglob("*") if p.is_file() and p.name != "CACHEDIR.TAG"] == []
    assert conn.execute("SELECT status FROM photo").fetchone()[0] == "pending"


def test_add_photo_names_never_duplicates(conn):
    visit = store.store_event(conn, SERIAL, raw_event())
    main = photo_name(1700000000000, 1700000000000)
    extra = [photo_name(1700000000000, 1700000002000, "b"), photo_name(1700000000000, 1700000003000, "c")]
    assert store.add_photo_names(conn, *visit, [main, *extra]) == 2
    assert store.add_photo_names(conn, *visit, extra) == 0
    assert count(conn, "photo") == 3
    with pytest.raises(ValueError):
        store.add_photo_names(conn, *visit, ["../evil.jpeg"])


def test_photo_failures_count_and_a_success_clears_them(conn, tmp_path):
    visit = store.store_event(conn, SERIAL, raw_event())
    name = photo_name(1700000000000, 1700000000000)
    assert store.photo_failed(conn, *visit, name, now=100) == "failed"
    store.photo_failed(conn, *visit, name, now=200)
    row = conn.execute("SELECT * FROM photo").fetchone()
    assert (row["attempts"], row["first_failed_at"], row["last_attempt_at"]) == (2, 100, 200)
    store.save_photo(conn, tmp_path, *visit, name, jpeg_bytes())
    row = conn.execute("SELECT * FROM photo").fetchone()
    assert (row["status"], row["attempts"], row["first_failed_at"], row["last_attempt_at"]) == (
        "saved", 0, None, None)


def test_tenth_failed_attempt_makes_photo_unavailable(conn):
    visit = store.store_event(conn, SERIAL, raw_event())
    name = photo_name(1700000000000, 1700000000000)
    statuses = [store.photo_failed(conn, *visit, name, now=i) for i in range(10)]
    assert statuses[:9] == ["failed"] * 9
    assert statuses[9] == "unavailable"


def test_feeder_status_row_and_failure(conn):
    store.save_feeder_status(conn, SERIAL, 1700000000, battery=80, charging=0, wifi_signal=-50,
                             connected=1, now=5)
    store.save_feeder_status(conn, SERIAL, 1700000000, battery=10)
    row = conn.execute("SELECT * FROM feeder_status").fetchone()
    assert (row["battery"], row["wifi_signal"]) == (80, -50)
    feeder = conn.execute("SELECT * FROM feeder").fetchone()
    assert feeder["status_state"] == "ok"

    store.feeder_status_failed(conn, SERIAL, "not_allowed", now=9)
    feeder = conn.execute("SELECT * FROM feeder").fetchone()
    assert (feeder["status_state"], feeder["status_checked_at"]) == ("not_allowed", 9)
    assert count(conn, "feeder_status") == 1
    with pytest.raises(ValueError):
        store.feeder_status_failed(conn, SERIAL, "ok")


def test_thumbnail_is_480_wide_made_once_and_delete_is_confined(conn, tmp_path):
    visit = store.store_event(conn, SERIAL, raw_event())
    name = photo_name(1700000000000, 1700000000000)
    path = store.save_photo(conn, tmp_path, *visit, name, jpeg_bytes(size=(960, 540)))
    thumb = files.thumbnail(tmp_path, 7, path)
    with Image.open(thumb) as img:
        assert img.size == (480, 270)
    assert files.thumbnail(tmp_path, 7, path) == thumb
    assert files.delete_file(tmp_path, thumb)
    assert not thumb.exists()
    kept = files.photo_path(tmp_path, "abc123", "a1", name, True)
    files.write_photo(kept, jpeg_bytes())
    with pytest.raises(ValueError):
        files.delete_file(tmp_path, kept)
    assert kept.exists()
    assert files.delete_file(tmp_path, path) and not path.exists()


def test_cachedir_tags_only_where_expected(tmp_path):
    files.ensure_dirs(tmp_path)
    for sub in ("photos/unkept", "thumbs"):
        first = (tmp_path / sub / "CACHEDIR.TAG").read_text().splitlines()[0]
        assert first == "Signature: 8a477f597d28d172789f06886806bc55"
    assert not (tmp_path / "photos/kept/CACHEDIR.TAG").exists()
    assert not (tmp_path / "photos/CACHEDIR.TAG").exists()


def test_move_photo_between_folders_and_free_space(conn, tmp_path):
    visit = store.store_event(conn, SERIAL, raw_event())
    name = photo_name(1700000000000, 1700000000000)
    path = store.save_photo(conn, tmp_path, *visit, name, jpeg_bytes())
    pid = path.parts[-3]
    moved = files.move_photo(tmp_path, pid, visit[1], name, True)
    assert moved.is_file() and not path.exists() and "photos/kept" in moved.as_posix()
    assert files.free_space(tmp_path) > 0
