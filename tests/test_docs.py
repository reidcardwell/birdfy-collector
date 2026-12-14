"""The documents must match the code they describe (AC23). A documented setting the program
does not read, or a setting the program reads that is not documented, fails here."""

import json
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml

from birdfy_collector import cli, db, settings
from birdfy_collector import mqtt as bridge

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()
DOCS = (ROOT / "birdfy_collector" / "DOCS.md").read_text()
EXAMPLES = ROOT / "examples"
BLUEPRINT = ROOT / "blueprints" / "automation" / "birdfy_collector" / "collector_stopped.yaml"
SLUG, PID = "backyard", "0a1b2c3d"  # the feeder the examples are written for


class Loader(yaml.SafeLoader):
    """Reads Home Assistant's `!input` tags as plain text."""


Loader.add_constructor("!input", lambda loader, node: f"!input {loader.construct_scalar(node)}")


def section(text, heading):
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.DOTALL | re.MULTILINE)
    assert match, f"no '## {heading}' section"
    return match[1]


def shown(spec):
    if spec.default is None:
        return "—"
    return f"`{str(spec.default).lower() if spec.type is bool else spec.default}`"


def table_rows(text):
    rows = []
    for line in text.splitlines():
        if line.startswith("|") and not set(line) <= set("|-: "):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
    return rows[1:]  # without the header


# --- settings ---------------------------------------------------------------------------


def test_readme_table_matches_the_settings_module():
    rows = {r[0].strip("`"): r for r in table_rows(section(README, "Settings"))}
    assert set(rows) == {s.key for s in settings.SETTINGS}, "extra or missing settings"
    for spec in settings.SETTINGS:
        _key, env, default, form, meaning = rows[spec.key]
        assert env == f"`{settings.env_name(spec.key)}`", spec.key
        assert default == shown(spec), spec.key
        assert form == ("yes" if spec.form else "no"), spec.key
        assert meaning, spec.key


def test_docs_md_lists_exactly_the_app_form():
    listed = re.findall(r"^### `([a-z_]+)`$", DOCS, re.MULTILINE)
    assert len(listed) == len(set(listed))
    assert set(listed) == {s.key for s in settings.SETTINGS if s.form}
    config = yaml.safe_load((ROOT / "birdfy_collector" / "config.yaml").read_text())
    assert set(listed) == set(config["schema"])
    for key in listed:
        body = re.search(rf"^### `{key}`\n\n(.+?)(?=\n\n|\Z)", DOCS, re.MULTILINE | re.DOTALL)
        assert body and body[1].strip(), key


def test_every_environment_variable_in_the_documents_is_read():
    known = {settings.env_name(s.key) for s in settings.SETTINGS}
    known |= {settings.env_name(s.key) + "_FILE" for s in settings.SETTINGS if s.secret}
    known |= {settings.PREFIX + "CONFIG_FILE"}
    texts = [README, DOCS] + [p.read_text() for p in EXAMPLES.iterdir() if p.is_file()]
    for text in texts:
        for name in re.findall(rf"{settings.PREFIX}[A-Z_]+", text):
            assert name in known, f"{name} is documented but the program does not read it"


def test_documented_environment_is_accepted_by_the_loader():
    """The settings shown in the proxy examples load without a problem."""
    for name, extra in (("proxy-tailscale-serve.md", {}), ("proxy-caddy-authelia.md", {})):
        block = re.search(r"```\n(BIRDFY_COLLECTOR_PAGE_ACCESS.*?)```", (EXAMPLES / name).read_text(),
                          re.DOTALL)[1]
        env = dict(line.split("=", 1) for line in block.strip().splitlines())
        env = {k: v.replace("<the secret>", "s3cret") for k, v in env.items()} | {
            "BIRDFY_COLLECTOR_BIRDFY_EMAIL": "a@example.com",
            "BIRDFY_COLLECTOR_BIRDFY_PASSWORD": "pw", "TZ": "UTC"} | extra
        s = settings.load(env, need_page=True)
        assert s.errors == [], name
        assert s.listen_address == "127.0.0.1"


# --- commands ---------------------------------------------------------------------------


def test_every_command_in_the_readme_exists():
    names = {m.NAME for m in cli.discover()}
    used = set(re.findall(r"birdfy-collector ([a-z][a-z-]*)\b", README)) - {"birdfy-collector"}
    assert used, "the README shows no commands"
    assert used <= names, f"unknown commands: {used - names}"
    table = {r[0].strip("`").split()[0] for r in table_rows(section(README, "Commands"))}
    assert table == names, "the command table and the CLI differ"


# --- examples and the blueprint ---------------------------------------------------------


def published_entity_ids(tmp_path):
    conn = db.connect(tmp_path)
    conn.execute("INSERT INTO feeder (serial, public_id, name, slug) VALUES (?, ?, ?, ?)",
                 ("SERIAL-1", PID, "Backyard", SLUG))
    conn.commit()
    ids = {cfg["default_entity_id"] for _, cfg in bridge.discovery(conn, ["SERIAL-1"])}
    return conn, ids


ENTITY = re.compile(r"\b(?:sensor|binary_sensor|button)\.birdfy_collector_[a-z0-9_]+")


def example_files():
    return [p for p in sorted(EXAMPLES.iterdir()) if p.suffix in (".yaml", ".md")] + [BLUEPRINT]


def test_entity_ids_in_examples_and_blueprint_are_published(tmp_path):
    _, published = published_entity_ids(tmp_path)
    seen = set()
    for path in example_files() + [ROOT / "README.md"]:
        found = set(ENTITY.findall(path.read_text()))
        assert found <= published, f"{path.name}: not published: {found - published}"
        seen |= found
    assert len(seen) >= 8, "the examples should use the published entities"


def test_example_yaml_parses():
    for path in EXAMPLES.glob("*.yaml"):
        assert yaml.load(path.read_text(), Loader), path.name


def test_script_command_is_accepted_by_the_mqtt_handler(tmp_path):
    script = yaml.safe_load((EXAMPLES / "keep-visit-script.yaml").read_text())
    (body,) = script.values()
    publish = next(s for s in body["sequence"] if s.get("action") == "mqtt.publish")["data"]
    assert publish["topic"] == bridge.topic(PID, "keep/set")
    payload = publish["payload"].replace("{{ event_id }}", "0001-alarm-0000")
    assert json.loads(payload) == {"event_id": "0001-alarm-0000"}

    conn, _ = published_entity_ids(tmp_path)
    asked, sent = [], []
    service = SimpleNamespace(
        db=conn, tz=ZoneInfo("UTC"), clock=lambda: 1_700_000_000,
        request_keep=lambda pid, event_id: asked.append((pid, event_id)))
    client = SimpleNamespace(is_connected=lambda: True,
                             publish=lambda *a, **k: sent.append(a), subscribe=lambda *a, **k: None)
    bridge.Bridge(service, client).on_message(publish["topic"], payload.encode())
    assert asked == [(PID, "0001-alarm-0000")]
    # The script waits on these attributes of the last-keep sensor.
    state = bridge.keep_state(service, {"serial": "SERIAL-1", "public_id": PID})
    assert {"event_id", "requested_at"} <= set(state)
    assert f"sensor.birdfy_collector_{SLUG}_last_keep" in yaml.dump(script)
    assert body["sequence"][1]["timeout"] == "00:00:30"


def test_combined_dashboard_hides_the_collector_cards_without_a_collector(tmp_path):
    view = yaml.safe_load((EXAMPLES / "dashboard-with-birdfy-connect.yaml").read_text())
    online = "binary_sensor.birdfy_collector_photo_page"
    on = [{"condition": "state", "entity": online, "state": "on"}]
    cards = [c for s in view["sections"] for c in s["cards"]]
    needs = [c for c in cards if "tap_action" in c or c.get("entity", "").endswith("_last_keep")]
    assert len(needs) == 3 and all(c["visibility"] == on for c in needs)
    # "off" is the last will; a collector that was never installed reads unknown: no note.
    (note,) = [c for c in cards if c["type"] == "markdown" and "visibility" in c]
    assert note["visibility"] == [{"condition": "state", "entity": online, "state": "off"}]
    assert view["sections"][2]["visibility"][0]["state_not"] == ["unavailable", "unknown"]
    # Every card outside the history section that names a collector entity is one of the above.
    for c in view["sections"][0]["cards"] + view["sections"][1]["cards"]:
        assert "birdfy_collector" not in yaml.dump(c) or "visibility" in c


def test_charts_read_attributes_the_history_sensor_publishes():
    cards = yaml.safe_load((EXAMPLES / "history-charts-apexcharts.yaml").read_text())
    assert [c["type"] for c in cards] == ["custom:apexcharts-card"] * 2
    for card, attribute in zip(cards, ("days", "hours")):
        (series,) = card["series"]
        assert series["entity"] == f"sensor.birdfy_collector_{SLUG}_history"
        assert f"entity.attributes.{attribute}" in series["data_generator"]
    # The stock dashboards must not need a custom card the charts need.
    for name in ("dashboard.yaml", "dashboard-with-birdfy-connect.yaml"):
        assert "apexcharts" not in (EXAMPLES / name).read_text()


def test_shown_visit_script_reads_its_topic_from_the_keep_sensor(tmp_path):
    (body,) = yaml.safe_load((EXAMPLES / "keep-shown-visit-script.yaml").read_text()).values()
    conn, _ = published_entity_ids(tmp_path)
    service = SimpleNamespace(db=conn, tz=ZoneInfo("UTC"), clock=lambda: 1_700_000_000)
    state = bridge.keep_state(service, {"serial": "SERIAL-1", "public_id": PID})
    assert state["command_topic"] == bridge.topic(PID, "keep/set")
    assert {"event_id", "requested_at", "status"} <= set(state)
    assert body["variables"]["last_keep"] == f"sensor.birdfy_collector_{SLUG}_last_keep"
    publish = next(s for s in body["sequence"] if s.get("action") == "mqtt.publish")["data"]
    assert publish["topic"] == "{{ topic }}" and "retain" not in publish


def test_blueprint_compares_times_and_does_not_wait_a_day():
    bp = yaml.load(BLUEPRINT.read_text(), Loader)
    assert bp["blueprint"]["domain"] == "automation"
    inputs = bp["blueprint"]["input"]
    assert inputs["max_age_hours"]["default"] == 24
    assert inputs["last_collection"]["default"] == "sensor.birdfy_collector_last_collection"
    assert "action" in inputs["notify"]["selector"]
    trigger = bp["triggers"][0]
    assert trigger["trigger"] == "template"
    assert "as_datetime" in trigger["value_template"] and "now()" in trigger["value_template"]
    assert "none" in trigger["value_template"]  # no value counts as stopped
    hours, minutes, seconds = (int(x) for x in trigger["for"].split(":"))
    assert 0 < hours * 3600 + minutes * 60 + seconds <= 600
    assert bp["actions"] == "!input notify"


def test_proxy_examples_say_the_proxy_must_remove_the_header():
    for name in ("proxy-tailscale-serve.md", "proxy-caddy-authelia.md"):
        text = (EXAMPLES / name).read_text()
        assert "must remove that header from incoming requests" in text, name
    assert "must remove that header from every" in README


# --- changelog and version --------------------------------------------------------------


def test_changelogs_are_equal_and_cover_the_version():
    top = (ROOT / "CHANGELOG.md").read_text()
    assert top == (ROOT / "birdfy_collector" / "CHANGELOG.md").read_text()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert f"## {version}" in top
    for word in ("setting names", "MQTT topics", "entity ids", "database schema"):
        assert word in top, word


def test_no_real_hosts_or_addresses_in_the_documents():
    texts = [README, DOCS] + [p.read_text() for p in example_files()]
    for text in texts:
        for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
            assert ip.startswith(("192.0.2.", "127.0.0.", "0.0.0.0")), ip
        for host in re.findall(r"https?://([a-z0-9.-]+)", text):
            assert host.endswith(("example.com", "example.ts.net", "github.com", "astral.sh",
                                  "127.0.0.1")) or host in ("github.com",), host


@pytest.mark.parametrize("path", [ROOT / "README.md", ROOT / "birdfy_collector" / "README.md"])
def test_readmes_say_unofficial_and_what_was_tested(path):
    text = path.read_text()
    assert "Not affiliated with Birdfy or Netvue" in text or "not affiliated with Birdfy or Netvue" in text
    assert "Q14" in text and "us-east-1" in text
