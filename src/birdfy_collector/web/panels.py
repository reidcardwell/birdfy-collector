"""The feeder panels and the settings panel."""

import os
import threading
import time
from datetime import datetime

from markupsafe import Markup

from .. import files, maintain, redact, status
from ..ai import service as ai

CHART_DAYS = 30
MIN_GAP = 2 * 3600  # a hole at least this long, and at least 3 collections, breaks the line
W, H, LEFT, RIGHT, TOP, BOTTOM = 640, 180, 34, 8, 8, 24
DISK_CACHE_SECONDS = 60
GB = 1024**3
NOT_ON_ACCOUNT = "not available on this account"
NOT_AVAILABLE = "not available"


def _when(ts, tz) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")


def battery_chart(rows, now, interval_minutes, tz) -> Markup:
    """An SVG line of battery percentage over the last 30 days. A line is cut where the rows
    are further apart than a few collections or the value is missing."""
    start = now - CHART_DAYS * 86400
    gap = max(MIN_GAP, 3 * interval_minutes * 60)
    plot_w, plot_h = W - LEFT - RIGHT, H - TOP - BOTTOM

    def x(ts):
        return LEFT + (ts - start) / (now - start) * plot_w

    def y(pct):
        return TOP + (100 - min(max(pct, 0), 100)) / 100 * plot_h

    runs, last = [], None
    for ts, pct in rows:
        if not start <= ts <= now:
            continue
        if pct is None:
            last = None
            continue
        if last is None or ts - last > gap:
            runs.append([])
        runs[-1].append((x(ts), y(pct)))
        last = ts
    marks = []
    for run in runs:
        if len(run) == 1:
            marks.append(f'<circle class="dot" cx="{run[0][0]:.1f}" cy="{run[0][1]:.1f}" r="2"/>')
        else:
            points = " ".join(f"{px:.1f},{py:.1f}" for px, py in run)
            marks.append(f'<polyline class="line" points="{points}"/>')
    grid = "".join(
        f'<line class="axis" x1="{LEFT}" x2="{W - RIGHT}" y1="{y(p):.1f}" y2="{y(p):.1f}"/>'
        f'<text class="tick" x="{LEFT - 4}" y="{y(p) + 4:.1f}" text-anchor="end">{p}%</text>'
        for p in (0, 50, 100))
    ends = (f'<text class="tick" x="{LEFT}" y="{H - 6}">{_when(start, tz)[:10]}</text>'
            f'<text class="tick" x="{W - RIGHT}" y="{H - 6}" text-anchor="end">'
            f'{_when(now, tz)[:10]}</text>')
    label = f"Battery percentage over the last {CHART_DAYS} days"
    return Markup(f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" aria-label="{label}">'
                  f'<title>{label}</title>{grid}{ends}{"".join(marks)}</svg>')


def _yes(value, yes, no):
    return NOT_AVAILABLE if value is None else (yes if value else no)


def feeder_panels(service) -> list:
    """One panel per feeder. Current values only when the last read worked; otherwise the words
    for why there are none. Earlier rows still draw in the chart."""
    db, tz, now = service.db, service.tz, int(service.clock())
    out = []
    for f in db.execute("SELECT serial, public_id, name, status_state FROM feeder "
                        "ORDER BY name, public_id").fetchall():
        rows = [(r[0], r[1]) for r in db.execute(
            "SELECT ts_utc, battery FROM feeder_status WHERE serial = ? AND ts_utc >= ? "
            "ORDER BY ts_utc", (f["serial"], now - CHART_DAYS * 86400))]
        panel = {"label": f["name"] or f["public_id"], "message": None, "current": None,
                 "chart": battery_chart(rows, now, service.settings.collection_interval, tz)}
        state = f["status_state"]
        if state == "ok":
            r = db.execute("SELECT * FROM feeder_status WHERE serial = ? ORDER BY ts_utc DESC "
                           "LIMIT 1", (f["serial"],)).fetchone()
            if r is None:
                panel["message"] = NOT_AVAILABLE
            else:
                battery = (NOT_AVAILABLE if r["battery"] is None else f"{r['battery']}%")
                panel["current"] = {
                    "battery": battery,
                    "charging": _yes(r["charging"], "yes", "no"),
                    "signal": NOT_AVAILABLE if r["wifi_signal"] is None else str(r["wifi_signal"]),
                    "connection": _yes(r["connected"], "connected", "not connected"),
                    "read": _when(r["ts_utc"], tz)}
        elif state == "not_allowed":
            panel["message"] = NOT_ON_ACCOUNT
        elif state in ("unavailable", "unsupported"):
            panel["message"] = NOT_AVAILABLE
        else:
            panel["message"] = "not read yet"
        out.append(panel)
    return out


def expired_count(service, now) -> int:
    return len(maintain._expired(service.db, now, service.settings.keep_unmarked_days)[0])


def _walk_size(data_dir) -> int:
    total = 0
    for sub in ("photos", "thumbs"):
        for root, _, names in os.walk(os.path.join(data_dir, sub)):
            for name in names:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    pass
    return total


def _refresh_disk_use(holder, data_dir) -> None:
    try:
        holder.disk_cache = (time.monotonic(), _walk_size(data_dir))
    finally:
        holder.disk_refreshing = False


def disk_use(holder, data_dir) -> int:
    """Bytes under photos/ and thumbs/, looked up at most once a minute. Only the first look
    waits for the walk; after that a stale figure is shown while a thread refreshes it, so
    the walk never holds up the event loop."""
    cached = getattr(holder, "disk_cache", None)
    if cached is None:
        holder.disk_cache = cached = (time.monotonic(), _walk_size(data_dir))
    elif time.monotonic() - cached[0] >= DISK_CACHE_SECONDS and not getattr(
            holder, "disk_refreshing", False):
        holder.disk_refreshing = True
        threading.Thread(target=_refresh_disk_use, args=(holder, data_dir), daemon=True).start()
    return cached[1]


def ai_panel(service) -> dict:
    """The AI switches. Without a valid provider they are off and disabled, with the reason."""
    why = ai.reason(service)
    usable = why is None
    return {"reason": redact.redact(why) if why else None,
            "help": usable and ai.switch(service.db, ai.HELP),
            "automatic": usable and ai.switch(service.db, ai.AUTOMATIC),
            "provider": service.settings.ai_provider, "usable": usable,
            "destination": ai.destination(service),
            "used": ai.auto_used_today(service), "limit": service.settings.ai_daily_limit}


def settings_panel(app, service) -> dict:
    db, s, tz = service.db, service.settings, service.tz
    now = int(service.clock())
    st = status.get_status(db, s.collection_interval)

    def count(where):
        return db.execute(f"SELECT COUNT(*) FROM photo WHERE {where}").fetchone()[0]

    feeders = db.execute("SELECT COUNT(*) FROM feeder").fetchone()[0]
    open_feeders = db.execute("SELECT COUNT(*) FROM feeder WHERE backfilled_at IS NULL").fetchone()[0]
    unchecked = db.execute("SELECT COUNT(*) FROM visit WHERE links_checked_at IS NULL").fetchone()[0]
    if st.backfill_complete:
        backfill = "Complete"
    elif not feeders:
        backfill = "No feeders yet"
    else:
        backfill = (f"{feeders - open_feeders} of {feeders} feeders read; "
                    f"{unchecked} visits still to check for photos")
    stop = st.safety_stop
    return {
        "last": _when(st.last_success, tz) if st.last_success else "No collection has finished yet",
        "next": "Due now" if st.next_collection <= now else _when(st.next_collection, tz),
        "backfill": backfill,
        "counts": {"Kept": count("status = 'saved' AND kept = 1 AND deleted_at IS NULL"),
                   "Unmarked": count("status = 'saved' AND kept = 0 AND deleted_at IS NULL"),
                   "Waiting to download": count("status IN ('pending','failed') "
                                                "AND deleted_at IS NULL"),
                   "Unavailable": count("status = 'unavailable' AND deleted_at IS NULL"),
                   "Deleted": count("deleted_at IS NOT NULL")},
        "used_gb": f"{disk_use(service, s.data_dir) / GB:.2f}",
        "free_gb": f"{files.free_space(s.data_dir) / GB:.1f}",
        "error": None if st.last_error == "none" else redact.redact(st.last_error),
        "ai": ai_panel(service),
        "stop": stop and {"expired": expired_count(service, now), "total": stop.get("total"),
                          "days": s.keep_unmarked_days},
    }


def build(app, service) -> dict:
    return {"feeder_panels": feeder_panels(service), "settings": settings_panel(app, service)}
