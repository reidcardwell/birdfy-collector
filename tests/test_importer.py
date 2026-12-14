import asyncio
import hashlib
import json
from types import SimpleNamespace

import aiohttp
import pytest
from factories import SERIAL, jpeg_bytes, photo_name, raw_event
from fake_birdfy import EMAIL, PASSWORD_HASH, FakeBirdfy, LocalResolver

from birdfy_collector import cli, db, importer, store
from birdfy_collector.api import BirdfyApi, Endpoints
from birdfy_collector.commands import import_copy
from birdfy_collector.ids import public_id
from birdfy_collector.settings import PREFIX

SERIAL2 = "TESTSERIAL0002"
NOPATH = {"options_path": "/nonexistent/options.json", "system_tz": lambda: None}
ALARMS = [f"alarm-{i:04d}" for i in range(3)]


def build_copy(root, alarms=ALARMS, shots=2, pic_prefix="", labels=("House Finch (male)",)):
    """A synthetic saved copy: every visit has `shots` photos in its folder."""
    src = root / "copy"
    (src / "photos").mkdir(parents=True)
    lines = []
    for i, alarm in enumerate(alarms):
        ms = 1700000000000 + i * 60000
        names = [photo_name(ms, ms + n * 500, prefix=alarm) for n in range(shots)]
        lines.append(json.dumps(raw_event(alarm_id=alarm, alert_ms=ms, labels=labels,
                                          pic=pic_prefix + names[0])))
        (src / "photos" / alarm).mkdir()
        for n, name in enumerate(names):
            (src / "photos" / alarm / name).write_bytes(jpeg_bytes(color=(i * 40, n * 60, 90)))
    (src / "events.jsonl").write_text("\n".join(lines) + "\n")
    # things that are not part of the layout
    (src / "tool").mkdir()
    (src / "tool" / "export.py").write_text("print('x')")
    (src / "failed.txt").write_text("alarm-9999\n")
    (src / "photos" / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    (src / "photos" / "alarm-unknown").mkdir()
    (src / "photos" / "alarm-unknown" / photo_name()).write_bytes(jpeg_bytes())
    return src


def tree(path):
    return {str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(path.rglob("*")) if p.is_file()}


def snapshot(data_dir):
    conn = db.connect(data_dir)
    tables = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2, 3")]
              for t in ("feeder", "visit", "photo", "visit_species")}
    conn.close()
    files_ = {k: v for k, v in tree(data_dir).items()
              if not k.startswith("birdfy.db") and k != importer.LOCK_NAME}
    return tables, files_


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path / "data"


@pytest.fixture
def env(data_dir):
    return {PREFIX + "BIRDFY_EMAIL": EMAIL, PREFIX + "BIRDFY_PASSWORD": "pw",
            PREFIX + "DATA_DIR": str(data_dir), PREFIX + "MIN_FREE_GB": "0"}


@pytest.fixture
def do_import(env, capsys):
    def go(src, *extra, env_extra=None):
        code = cli.main(["import", str(src), *extra], env={**env, **(env_extra or {})}, **NOPATH)
        out = capsys.readouterr()
        return code, out.out, out.err

    return go


@pytest.fixture
def conn(data_dir):
    c = db.connect(data_dir)
    yield c
    c.close()


def add_feeder(conn, serial=SERIAL, name="Feeder One"):
    return store.upsert_feeder(conn, serial, name)


def count(conn, table, where="1"):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


def runs(conn):
    return [r["job"] for r in conn.execute("SELECT job FROM run")]


def saved_files(data_dir):
    return sorted(p.name for p in (data_dir / "photos").rglob("*.jpeg"))


# --- AC24 --------------------------------------------------------------------


async def test_import_into_empty_database_asks_birdfy_for_the_feeder(
        tmp_path, data_dir, env, monkeypatch, capsys):
    fake = await FakeBirdfy().start()
    fake.add_feeder(SERIAL, "Feeder One")
    real_session = aiohttp.ClientSession
    monkeypatch.setattr(import_copy, "aiohttp", SimpleNamespace(ClientSession=lambda: real_session(
        connector=aiohttp.TCPConnector(resolver=LocalResolver()))))
    monkeypatch.setattr(import_copy, "make_api", lambda http, s, st: BirdfyApi(
        http, s.birdfy_email, PASSWORD_HASH, st, Endpoints("http", fake.port)))
    src = build_copy(tmp_path)
    before = tree(src)
    try:
        code = await asyncio.to_thread(
            cli.main, ["import", str(src)], env=env, **NOPATH)
    finally:
        await fake.stop()
    out = capsys.readouterr().out
    assert code == 0, out
    assert [p for m, p in fake.requests if p == "/v1/devices/v3"] == ["/v1/devices/v3"]
    conn = db.connect(data_dir)
    assert conn.execute("SELECT name FROM feeder").fetchone()[0] == "Feeder One"
    assert count(conn, "visit") == 3
    assert count(conn, "photo", "status = 'saved'") == 6
    assert len(saved_files(data_dir)) == 6
    assert runs(conn) == ["import"]
    assert "Events read: 3" in out and "Visits added: 3" in out and "Photos added: 6" in out
    assert tree(src) == before
    conn.close()


def test_every_event_and_photo_is_present_afterwards(tmp_path, data_dir, conn, do_import):
    pid = add_feeder(conn)
    src = build_copy(tmp_path, shots=3)
    code, _out, _ = do_import(src)
    assert code == 0
    for alarm in ALARMS:
        names = sorted(p.name for p in (src / "photos" / alarm).iterdir())
        assert len(names) == 3
        on_disk = sorted(p.name for p in (data_dir / "photos/unkept" / pid / alarm).iterdir())
        assert on_disk == names
        rows = conn.execute("SELECT filename FROM photo WHERE alarm_id = ? AND status = 'saved' "
                            "ORDER BY filename", (alarm,)).fetchall()
        assert [r[0] for r in rows] == names
    assert count(conn, "visit") == 3
    assert (src / "photos" / ALARMS[0] / photo_name(1700000000000, 1700000000000,
                                                     prefix=ALARMS[0])).exists()


def test_populated_database_keeps_newer_species_and_existing_photos(
        tmp_path, data_dir, conn, do_import):
    pid = add_feeder(conn)
    src = build_copy(tmp_path)
    ms = 1700000000000
    store.store_event(conn, SERIAL, raw_event(alarm_id="alarm-0000", alert_ms=ms,
                                              labels=("Blue Jay",), pic=photo_name(ms, ms, "alarm-0000")))
    existing = photo_name(ms, ms, "alarm-0000")
    store.save_photo(conn, data_dir, SERIAL, "alarm-0000", existing, jpeg_bytes(color=(1, 2, 3)))
    path = data_dir / "photos/unkept" / pid / "alarm-0000" / existing
    original = path.read_bytes()
    code, out, _ = do_import(src)
    assert code == 0
    assert [(r[0], r[1]) for r in conn.execute(
        "SELECT species, source FROM visit_species WHERE alarm_id = 'alarm-0000'")] == [
        ("Blue Jay", "birdfy")]
    assert path.read_bytes() == original
    assert "Visits added: 2" in out and "Photos already present: 1" in out
    assert count(conn, "visit") == 3 and count(conn, "photo", "status = 'saved'") == 6


def test_second_import_changes_no_row_and_no_file(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    src = build_copy(tmp_path)
    assert do_import(src)[0] == 0
    first = snapshot(data_dir)
    code, out, _ = do_import(src)
    assert code == 0
    assert snapshot(data_dir) == first
    assert "Visits added: 0" in out and "Photos added: 0" in out and "Photos already present: 6" in out
    assert runs(conn) == ["import", "import"]


def test_other_things_in_the_folder_are_ignored(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    src = build_copy(tmp_path)
    assert do_import(src)[0] == 0
    names = [p for p in tree(data_dir) if not p.startswith("birdfy.db")]
    assert not any(n in p for p in names for n in ("export.py", "failed.txt", "alarm-unknown"))
    assert all(p.endswith((".jpeg", ".TAG", ".lock", ".json")) for p in names)
    assert count(conn, "visit") == 3 and count(conn, "photo") == 6
    assert "alarm" not in (data_dir / "photos/unkept/CACHEDIR.TAG").read_text()


def test_two_feeders_without_choice_write_nothing(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    add_feeder(conn, SERIAL2, "Feeder Two")
    before = snapshot(data_dir)
    code, out, err = do_import(build_copy(tmp_path))
    assert code == 2
    assert snapshot(data_dir) == before and runs(conn) == []
    assert "Feeder One" in err and "Feeder Two" in err
    assert public_id(SERIAL) in err and public_id(SERIAL2) in err
    assert SERIAL not in err + out and SERIAL2 not in err + out


def test_feeder_option_by_name_or_public_id(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    add_feeder(conn, SERIAL2, "Feeder Two")
    src = build_copy(tmp_path, alarms=ALARMS[:1])
    assert do_import(src, "--feeder", "feeder two")[0] == 0
    assert conn.execute("SELECT serial FROM visit").fetchone()[0] == SERIAL2
    src2 = build_copy(tmp_path / "b", alarms=ALARMS[:1])
    assert do_import(src2, "--feeder", public_id(SERIAL))[0] == 0
    assert count(conn, "visit", f"serial = '{SERIAL}'") == 1
    assert do_import(src2, "--feeder", "nobody")[0] == 2


def test_serial_in_pic_key_picks_the_feeder(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    add_feeder(conn, SERIAL2, "Feeder Two")
    src = build_copy(tmp_path, pic_prefix=f"2026/12/{SERIAL2}/pics/")
    assert do_import(src)[0] == 0
    assert count(conn, "visit", f"serial = '{SERIAL2}'") == 3 and count(conn, "visit") == 3


def test_broken_line_does_not_stop_the_rest(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    src = build_copy(tmp_path)
    lines = (src / "events.jsonl").read_text().splitlines()
    lines.insert(1, "{not json")
    lines.insert(3, json.dumps({"alarmId": "bad id!", "alertTime": 1}))
    (src / "events.jsonl").write_text("\n".join(lines) + "\n")
    code, out, _ = do_import(src)
    assert code == 1
    assert "line 2" in out and "line 4" in out and "Problems: 2" in out
    assert count(conn, "visit") == 3 and count(conn, "photo", "status = 'saved'") == 6


def test_undecodable_photo_is_named_and_the_rest_imports(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    src = build_copy(tmp_path)
    bad = min((src / "photos" / "alarm-0001").iterdir())
    bad.write_bytes(b"not an image")
    code, out, _ = do_import(src)
    assert code == 1
    assert "alarm-0001" in out and bad.name in out
    assert count(conn, "photo", "status = 'saved'") == 5 and len(saved_files(data_dir)) == 5
    assert bad.read_bytes() == b"not an image"


def test_expired_photo_is_not_brought_back(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    src = build_copy(tmp_path, alarms=ALARMS[:1])
    ms = 1700000000000
    store.store_event(conn, SERIAL, raw_event(alarm_id="alarm-0000", alert_ms=ms))
    name = photo_name(ms, ms, "alarm-0000")
    store.add_photo_names(conn, SERIAL, "alarm-0000", [name])
    conn.execute("UPDATE photo SET deleted_at = 1 WHERE filename = ?", (name,))
    code, out, _ = do_import(src)
    assert code == 0
    assert name not in saved_files(data_dir) and len(saved_files(data_dir)) == 1
    assert "Photos expired and skipped: 1" in out


def test_free_space_stops_photos_and_a_rerun_continues(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    src = build_copy(tmp_path)
    code, out, _ = do_import(src, env_extra={PREFIX + "MIN_FREE_GB": "999999999"})
    assert code == 1
    assert "free space" in out.lower() and "again" in out
    assert count(conn, "visit") == 3 and saved_files(data_dir) == []
    code, out, _ = do_import(src)
    assert code == 0 and len(saved_files(data_dir)) == 6


def test_running_collection_blocks_the_import(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    with importer.collection_lock(data_dir):
        code, _, err = do_import(build_copy(tmp_path))
    assert code == 2 and "running" in err
    assert count(conn, "visit") == 0 and runs(conn) == []


def test_import_and_collection_share_one_lock(data_dir, conn):
    from birdfy_collector import collect

    assert importer.LOCK_NAME == collect.LOCK_NAME
    with importer.collection_lock(data_dir):
        result = asyncio.run(collect.run_collection(SimpleNamespace(data_dir=data_dir), conn, None))
    assert result.status == "busy"


def test_import_run_is_not_a_collection(tmp_path, data_dir, conn, do_import):
    add_feeder(conn)
    assert do_import(build_copy(tmp_path))[0] == 0
    row = conn.execute("SELECT * FROM run").fetchone()
    assert row["job"] == "import" and row["finished"] is not None and row["error"] is None
    assert count(conn, "setting") == 0
