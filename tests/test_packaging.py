"""The shipped App files must agree with the code they describe."""

import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml

from birdfy_collector import files, settings

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "birdfy_collector"
CONFIG = yaml.safe_load((APP / "config.yaml").read_text())
FORM = {s.key: s for s in settings.SETTINGS if s.form}
TYPE_RE = re.compile(r"^(?P<base>[a-z]+)(?:\((?P<arg>[^)]*)\))?(?P<opt>\?)?$")


def parse(text):
    m = TYPE_RE.match(text)
    assert m, f"unreadable schema entry {text!r}"
    return m["base"], m["arg"], bool(m["opt"])


def test_schema_covers_exactly_the_app_form_settings():
    assert set(CONFIG["schema"]) == set(FORM)
    assert "claude-cli" not in CONFIG["schema"]["ai_provider"]


@pytest.mark.parametrize("key", sorted(FORM))
def test_schema_entry_matches_setting(key):
    spec = FORM[key]
    base, arg, optional = parse(CONFIG["schema"][key])
    assert (base == "password") == spec.secret
    if spec.type is bool:
        assert base == "bool"
    elif spec.type is int and base == "port":
        assert (settings.MINIMUMS[key], settings.MAXIMUMS[key]) == (1, 65535)
    elif spec.type is int:
        assert base == "int"
        low, high = arg.split(",")
        assert int(low) == settings.MINIMUMS[key]
        assert (high == "") == (key not in settings.MAXIMUMS)
        if high:
            assert int(high) == settings.MAXIMUMS[key]
    elif key in settings.CHOICES:
        assert base == "list"
        allowed = [c for c in settings.CHOICES[key] if c != "claude-cli"]
        assert arg.split("|") == allowed
    else:
        assert base in ("str", "password")
    # A setting with no default is optional, except the two required ones.
    required = key in ("birdfy_email", "birdfy_password")
    assert optional == (spec.default is None and not required)
    assert (key in CONFIG["options"]) == (not optional)
    if key in CONFIG["options"] and spec.default is not None:
        assert CONFIG["options"][key] == spec.default


def test_collection_interval_minimum_is_fifteen():
    assert CONFIG["schema"]["collection_interval"] == "int(15,)"


def test_options_hold_only_schema_keys():
    assert set(CONFIG["options"]) <= set(CONFIG["schema"])


def test_every_option_has_a_translation():  # AC23
    tr = yaml.safe_load((APP / "translations" / "en.yaml").read_text())["configuration"]
    assert set(tr) == set(CONFIG["schema"])
    for key, entry in tr.items():
        assert entry["name"].strip() and entry["description"].strip(), key


def test_default_options_load_in_app_mode(tmp_path):
    options = tmp_path / "options.json"
    options.write_text(json.dumps(
        CONFIG["options"] | {"birdfy_email": "a@example.invalid", "birdfy_password": "pw"}))
    s = settings.load({"SUPERVISOR_TOKEN": "t", "TZ": "UTC"}, options_path=str(options),
                      need_page=True)
    assert s.app_mode
    assert s.errors == [] and s.warnings == []
    for key, value in CONFIG["options"].items():
        if key not in ("birdfy_email", "birdfy_password"):
            assert s.values[key] == value, key


def test_versions_agree():
    py = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert CONFIG["version"] == py
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert re.search(rf"^ARG BUILD_VERSION={re.escape(py)}$", dockerfile, re.MULTILINE)


def test_app_identity():
    assert CONFIG["slug"] == "birdfy_collector"
    assert CONFIG["image"] == "ghcr.io/reidcardwell/birdfy-collector"
    assert CONFIG["arch"] == ["amd64", "aarch64"]
    assert not (APP / "__init__.py").exists()
    names = [p for p in ROOT.rglob("config.yaml") if ".venv" not in p.parts]
    assert names == [APP / "config.yaml"]


def test_backup_exclude_skips_only_unmarked_photos_and_thumbnails(tmp_path):
    files.ensure_dirs(tmp_path)
    for kept in (True, False):
        path = files.photo_path(tmp_path, "abc123", "alarm1", "p.jpg", kept)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    files.thumb_path(tmp_path, 1).write_bytes(b"x")
    (tmp_path / "collector.db").write_bytes(b"x")

    patterns = CONFIG["backup_exclude"]

    def backed_up(folder):
        out = set()
        for p in sorted(folder.iterdir()):
            rel = p.relative_to(tmp_path)
            if any(rel.match(pat) for pat in patterns):
                continue  # an excluded folder skips its contents
            out.add(rel.as_posix())
            if p.is_dir():
                out |= backed_up(p)
        return out

    kept = "photos/kept/abc123/alarm1/p.jpg"
    assert backed_up(tmp_path) == {
        "collector.db", "photos", "photos/kept", "photos/kept/abc123",
        "photos/kept/abc123/alarm1", kept}
