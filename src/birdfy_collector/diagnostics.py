"""A report that is safe to paste into a public issue. It holds versions, counts and states:
no names, serials, species, visit times or paths, and a setting that could identify the owner
is shown only as set or not set. The database is opened read-only, so a missing or damaged one
is reported and never created or repaired."""

import platform
import re
import sqlite3
import sys
from importlib import metadata
from pathlib import Path

from . import db as dbm
from . import redact, store
from .settings import SETTINGS

# Shown as they are: none of these identifies the owner or opens anything.
PLAIN = {"collection_interval", "keep_unmarked_days", "min_free_gb", "mqtt_port", "mqtt_tls",
         "page_access", "listen_port", "ai_provider", "ai_model", "ai_daily_limit", "log_level"}
NOT_SHOWN = {"data_dir"}  # a path
PHOTO_STATES = ("pending", "saved", "failed", "unavailable")
RUNS = 10
MAX_ERROR = 200
_PATH = re.compile(r"(?:[A-Za-z]:)?(?:[/\\][\w.\-~ ]+){2,}")


def _version() -> str:
    try:
        return metadata.version("birdfy-collector")
    except metadata.PackageNotFoundError:
        return "unknown"


def install_type(settings) -> str:
    if settings.app_mode:
        return "home-assistant-app"
    return "container" if Path("/.dockerenv").exists() else "python"


def settings_report(settings) -> dict:
    out = {}
    for spec in SETTINGS:
        if spec.key in NOT_SHOWN:
            continue
        value = settings.values.get(spec.key)
        if spec.key in PLAIN:
            out[spec.key] = value
        else:  # secrets, the email, addresses, header names and values, the origin
            out[spec.key] = "set" if value not in (None, "", False) else "not set"
    return out


def _clean(text, names) -> str:
    """An error text with every known secret, serial, name, path and link removed."""
    text = redact.redact(" ".join(str(text).split()))
    for name in sorted(names, key=len, reverse=True):
        text = text.replace(name, "[hidden]")
    return _PATH.sub("[path]", text)[:MAX_ERROR]


def _open(data_dir):
    path = Path(data_dir) / dbm.DB_NAME
    if not path.is_file():
        return None, "missing"
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()  # fails if not a database
        return conn, "ok"
    except sqlite3.Error:
        return None, "damaged"


def _database(conn, settings):
    expected = len(dbm.MIGRATIONS)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    out = {"schema_version": version, "expected_schema_version": expected}
    if version != expected:
        out["state"] = "needs upgrade" if version < expected else "newer than this program"
        return out, None, None
    def one(sql, *a):
        return conn.execute(sql, a).fetchone()[0]

    names = {settings.values.get("birdfy_email") or ""}
    for r in conn.execute("SELECT serial, public_id, name FROM feeder"):
        names.update((r["serial"], r["public_id"], r["name"] or ""))
    names.discard("")
    models: dict = {}
    for r in conn.execute(
            "SELECT s.value AS model, f.status_state AS state FROM feeder f LEFT JOIN setting s "
            "ON s.key = ? || f.public_id", (store.MODEL_KEY,)):
        by = models.setdefault(r["model"] or "unknown", {})
        by[r["state"] or "not read"] = by.get(r["state"] or "not read", 0) + 1
    runs = [{"job": r["job"], "finished": r["finished"] is not None,
             "error": _clean(r["error"], names) if r["error"] else None}
            for r in conn.execute("SELECT job, finished, error FROM run ORDER BY id DESC LIMIT ?",
                                  (RUNS,))]
    link = conn.execute("SELECT value FROM setting WHERE key = 'mqtt_connected'").fetchone()
    switches = {k: (conn.execute("SELECT value FROM setting WHERE key = ?", (k,)).fetchone() or
                    ("0",))[0] == "1" for k in ("ai_help", "ai_automatic")}
    out.update({
        "state": "ok",
        "feeders": one("SELECT COUNT(*) FROM feeder"),
        "visits": one("SELECT COUNT(*) FROM visit"),
        "visits_with_species": one(
            "SELECT COUNT(DISTINCT serial || ' ' || alarm_id) FROM visit_species"),
        "unreadable_events": one("SELECT COUNT(*) FROM unreadable_event"),
        "photos": {s: one("SELECT COUNT(*) FROM photo WHERE status = ?", s)
                   for s in PHOTO_STATES},
        "feeder_models": models,
        "last_runs": runs,
    })
    return out, switches, (None if link is None else link[0] == "1")


def build(settings) -> dict:
    report = {
        "program": {"name": "birdfy-collector", "version": _version()},
        "python": sys.version.split()[0],
        "platform": f"{platform.system()} {platform.release()} {platform.machine()}",
        "install_type": install_type(settings),
        "settings": settings_report(settings),
        "settings_problems": sorted({p.key for p in settings.errors}),
        "ai": {"provider": settings.values.get("ai_provider"), "usable": settings.ai_usable,
               "help_switch": "unknown", "automatic_switch": "unknown"},
        "mqtt": {"connected": "unknown"},
    }
    conn, state = _open(settings.values.get("data_dir") or "")
    if conn is None:
        report["database"] = {"state": state}
        return report
    try:
        report["database"], switches, link = _database(conn, settings)
        if switches is not None:
            report["ai"]["help_switch"] = "on" if switches["ai_help"] else "off"
            report["ai"]["automatic_switch"] = "on" if switches["ai_automatic"] else "off"
            report["mqtt"]["connected"] = "unknown" if link is None else link
    except sqlite3.Error:
        report["database"] = {"state": "damaged"}
    finally:
        conn.close()
    return report
