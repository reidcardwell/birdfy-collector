"""The diagnostics command: what it reports for a healthy, a missing and a damaged database,
and that nothing in it could identify the owner."""

import json
import sqlite3

import pytest
from factories import SERIAL, raw_event

from birdfy_collector import cli, redact, store
from birdfy_collector import db as dbm

EMAIL = "someone.private@example.test"
PASSWORD = "pw-DIAG-password"
MQTT_PASSWORD = "mq-DIAG-password"
AI_KEY = "sk-DIAG-key"
HEADER_VALUE = "hdr-DIAG-value"
NAME = "Back Yard Feeder"
SECRET_PATH = "/home/someone/birdfy/photos/x.jpg"


def env_for(tmp_path, **extra):
    env = {
        "BIRDFY_COLLECTOR_BIRDFY_EMAIL": EMAIL, "BIRDFY_COLLECTOR_BIRDFY_PASSWORD": PASSWORD,
        "BIRDFY_COLLECTOR_DATA_DIR": str(tmp_path), "BIRDFY_COLLECTOR_TIME_ZONE": "UTC",
        "BIRDFY_COLLECTOR_PAGE_ACCESS": "proxy-header",
        "BIRDFY_COLLECTOR_PROXY_HEADER_NAME": "X-Who",
        "BIRDFY_COLLECTOR_PROXY_HEADER_VALUE": HEADER_VALUE,
        "BIRDFY_COLLECTOR_PAGE_ORIGIN": "https://photos.private.example.test",
        "BIRDFY_COLLECTOR_MQTT_HOST": "broker.private.example.test",
        "BIRDFY_COLLECTOR_MQTT_PASSWORD": MQTT_PASSWORD,
        "BIRDFY_COLLECTOR_AI_PROVIDER": "anthropic", "BIRDFY_COLLECTOR_AI_KEY": AI_KEY,
    }
    env.update(extra)
    return env


def report(capsys, env):
    code = cli.main(["diagnostics"], env=env)
    out = capsys.readouterr()
    assert code == 0
    return json.loads(out.out), out.out + out.err


def fill(tmp_path):
    conn = dbm.connect(tmp_path)
    pid = store.upsert_feeder(conn, SERIAL, NAME)
    store.set_feeder_model(conn, pid, "Q14")
    store.store_event(conn, SERIAL, raw_event("a1", 1700000000000, pic="a1_1_2_3_4_0.jpeg",
                                              labels=("Blue Jay",)))
    store.add_photo_names(conn, SERIAL, "a1", ["a1_1_2_3_4_0.jpeg", "a1_1_3_3_4_0.jpeg"])
    store.photo_failed(conn, SERIAL, "a1", "a1_1_3_3_4_0.jpeg")
    store.feeder_status_failed(conn, SERIAL, "not_allowed")
    with dbm.tx(conn):
        conn.execute("INSERT INTO run (job, started, finished, error) VALUES "
                     "('collect', 1, 2, ?)",
                     ((f"feeder {pid}: {SERIAL} {NAME} {PASSWORD} {SECRET_PATH} "
                      f"https://x.test/p.jpg?sig=abc"),))
        conn.execute("INSERT INTO run (job, started) VALUES ('maintain', 3)")
        conn.execute("INSERT INTO setting (key, value) VALUES ('ai_help', '1')")
        conn.execute("INSERT INTO setting (key, value) VALUES ('mqtt_connected', '1')")
    return conn


def test_a_healthy_database_gives_counts_states_and_redacted_errors(tmp_path, capsys):
    fill(tmp_path).close()
    data, text = report(capsys, env_for(tmp_path))
    db = data["database"]
    assert db["state"] == "ok" and db["schema_version"] == len(dbm.MIGRATIONS)
    assert (db["feeders"], db["visits"]) == (1, 1)
    assert db["photos"] == {"pending": 1, "saved": 0, "failed": 1, "unavailable": 0}
    assert db["feeder_models"] == {"Q14": {"not_allowed": 1}}
    assert [r["job"] for r in db["last_runs"]] == ["maintain", "collect"]
    assert db["last_runs"][0] == {"job": "maintain", "finished": False, "error": None}
    assert data["ai"] == {"provider": "anthropic", "usable": True, "help_switch": "on",
                          "automatic_switch": "off"}
    assert data["mqtt"] == {"connected": True}
    assert data["program"]["name"] == "birdfy-collector"
    assert data["python"] and data["platform"] and data["install_type"] == "python"
    for secret in (SERIAL, NAME, PASSWORD, EMAIL, MQTT_PASSWORD, AI_KEY,
                   HEADER_VALUE, "private.example.test", str(tmp_path), SECRET_PATH, "Blue Jay",
                   "sig=abc", "x.test", "1700000000"):
        assert secret not in text, secret


def test_settings_show_only_whether_a_private_one_is_set(tmp_path, capsys):
    data, _ = report(capsys, env_for(tmp_path))
    s = data["settings"]
    for key in ("birdfy_email", "birdfy_password", "mqtt_host", "mqtt_password", "ai_key",
                "page_origin", "proxy_header_value", "proxy_header_name"):
        assert s[key] == "set", key
    for key in ("mqtt_username", "page_password", "ai_url"):
        assert s[key] == "not set", key
    assert "data_dir" not in s
    assert s["collection_interval"] == 60 and s["page_access"] == "proxy-header"


def test_a_missing_database_is_reported_and_not_created(tmp_path, capsys):
    data, _ = report(capsys, env_for(tmp_path / "nothing-here"))
    assert data["database"] == {"state": "missing"}
    assert data["mqtt"] == {"connected": "unknown"}
    assert not (tmp_path / "nothing-here").exists()


@pytest.mark.parametrize("content", [b"this is not a database at all" * 50,
                                     b"SQLite format 3\x00" + b"\xff" * 4000])
def test_a_damaged_database_is_reported_and_left_alone(tmp_path, capsys, content):
    path = tmp_path / dbm.DB_NAME
    path.write_bytes(content)
    data, text = report(capsys, env_for(tmp_path))
    assert data["database"] == {"state": "damaged"}
    assert path.read_bytes() == content
    assert str(tmp_path) not in text


def test_a_database_with_a_lost_table_is_reported_as_damaged(tmp_path, capsys):
    conn = fill(tmp_path)
    conn.execute("DROP TABLE photo")
    conn.close()
    data, _ = report(capsys, env_for(tmp_path))
    assert data["database"] == {"state": "damaged"}


def test_a_database_from_another_version_is_named_and_not_read(tmp_path, capsys):
    conn = fill(tmp_path)
    conn.execute(f"PRAGMA user_version = {len(dbm.MIGRATIONS) + 1}")
    conn.close()
    data, _ = report(capsys, env_for(tmp_path))
    assert data["database"]["state"] == "newer than this program"
    assert "feeders" not in data["database"]
    conn = sqlite3.connect(tmp_path / dbm.DB_NAME)
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    data, _ = report(capsys, env_for(tmp_path))
    assert data["database"]["state"] == "needs upgrade"


def test_broken_settings_are_listed_by_name_and_the_report_still_prints(tmp_path, capsys):
    env = env_for(tmp_path, BIRDFY_COLLECTOR_COLLECTION_INTERVAL="soon")
    del env["BIRDFY_COLLECTOR_BIRDFY_PASSWORD"]
    data, text = report(capsys, env)
    assert data["settings_problems"] == ["birdfy_password", "collection_interval"]
    assert "soon" not in text


def test_a_secret_registered_after_the_error_text_was_stored_is_still_removed(tmp_path, capsys):
    conn = fill(tmp_path)
    with dbm.tx(conn):
        conn.execute("INSERT INTO run (job, started, finished, error) VALUES "
                     "('collect', 5, 6, 'late-secret-value in a reply')")
    conn.close()
    redact.register("late-secret-value")
    _, text = report(capsys, env_for(tmp_path))
    assert "late-secret-value" not in text
