import json
import re
import stat

from birdfy_collector.session import SessionStore, email_hash

EMAIL = "owner@example.com"


def test_new_folder_makes_device_id_and_private_file(tmp_path):
    store = SessionStore(tmp_path / "data", EMAIL)
    assert re.fullmatch(r"[0-9a-f]{32}", store.udid)
    assert store.token is None
    path = tmp_path / "data" / "session.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    saved = json.loads(path.read_text())
    assert saved["udid"] == store.udid
    assert saved["email_sha256"] == email_hash(EMAIL)
    assert EMAIL not in path.read_text()


def test_login_survives_reload_and_leaves_no_temp_files(tmp_path):
    store = SessionStore(tmp_path, EMAIL)
    store.set_login("tok", "uid", "us-east-1", "https://localweb.nvts.co")
    again = SessionStore(tmp_path, " Owner@Example.com ")
    assert (again.udid, again.token, again.user_id) == (store.udid, "tok", "uid")
    assert (again.region, again.local_endpoint) == ("us-east-1", "https://localweb.nvts.co")
    assert [p.name for p in tmp_path.iterdir()] == ["session.json"]
    assert stat.S_IMODE((tmp_path / "session.json").stat().st_mode) == 0o600


def test_different_email_drops_token_keeps_device_id(tmp_path):
    first = SessionStore(tmp_path, EMAIL)
    first.set_login("tok", "uid", "us-east-1", "https://localweb.nvts.co")
    other = SessionStore(tmp_path, "someone@example.com")
    assert other.udid == first.udid
    assert other.token is None and other.user_id is None
    assert json.loads((tmp_path / "session.json").read_text())["token"] is None


def test_damaged_file_gives_new_device_id_and_no_token(tmp_path):
    (tmp_path / "session.json").write_text("{not json")
    store = SessionStore(tmp_path, EMAIL)
    assert re.fullmatch(r"[0-9a-f]{32}", store.udid) and store.token is None
    assert json.loads((tmp_path / "session.json").read_text())["udid"] == store.udid


def test_wrong_shape_gives_new_device_id(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"udid": "short", "token": "t"}))
    store = SessionStore(tmp_path, EMAIL)
    assert store.udid != "short" and store.token is None


def test_clear_token_keeps_device_id(tmp_path):
    store = SessionStore(tmp_path, EMAIL)
    store.set_login("tok", "uid", "us-east-1", "https://localweb.nvts.co")
    store.clear_token()
    again = SessionStore(tmp_path, EMAIL)
    assert again.udid == store.udid and again.token is None
