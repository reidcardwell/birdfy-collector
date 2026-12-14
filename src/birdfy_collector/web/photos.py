"""Photos, thumbnails and the full-size view, always found by database id."""

import asyncio
import logging
from datetime import datetime

from aiohttp import web
from PIL import Image

from .. import files, keep, store
from . import grid
from .page import render

log = logging.getLogger(__name__)


def _row(service, request):
    """The saved, unexpired photo the request names, or 404."""
    text = request.match_info["id"]
    row = None if len(text) > 18 else service.db.execute(
        keep.ROWS + "WHERE p.id = ? AND p.status = 'saved' AND p.deleted_at IS NULL", (int(text),)
    ).fetchone()
    if row is None:
        raise web.HTTPNotFound()
    return row


def _source(service, row):
    """The file: where the Keep flag says, else where an interrupted move left it."""
    for kept in (bool(row["kept"]), not row["kept"]):
        try:
            path = files.photo_path(service.settings.data_dir, row["public_id"], row["alarm_id"],
                                    row["filename"], kept)
        except ValueError:
            break
        if path.is_file():
            return path
    raise web.HTTPNotFound()


def _image_type(path):
    """Content type from the decoded image, never from the file name."""
    try:
        with Image.open(path) as img:
            return Image.MIME.get(img.format)
    except Exception:  # noqa: BLE001 - any decode failure means "not an image"
        return None


async def photo(request):
    service = request.app["service"]
    path = _source(service, _row(service, request))
    ctype = await asyncio.to_thread(_image_type, path)
    if ctype is None or not ctype.startswith("image/"):
        raise web.HTTPNotFound()
    resp = web.FileResponse(path, headers={"Content-Security-Policy": "sandbox"})
    resp.content_type = ctype
    return resp


async def thumb(request):
    service = request.app["service"]
    row = _row(service, request)
    source = _source(service, row)
    try:
        async with request.app["thumb_lock"]:
            path = await asyncio.to_thread(files.thumbnail, service.settings.data_dir,
                                           row["id"], source)
    except Exception:
        log.warning("could not make the thumbnail for photo %s", row["id"], exc_info=True)
        raise web.HTTPNotFound() from None
    return web.FileResponse(path)


async def view(request):
    service = request.app["service"]
    row = _row(service, request)
    visit = (row["serial"], row["alarm_id"])
    ids = [r[0] for r in service.db.execute(
        "SELECT id FROM photo WHERE serial = ? AND alarm_id = ? AND status = 'saved' "
        "AND deleted_at IS NULL ORDER BY COALESCE(shot_ts, 0), id", visit)]
    at = ids.index(row["id"])
    label = grid.photo_label(row, service.settings.keep_unmarked_days, service.clock())
    meta = service.db.execute(
        "SELECT verdict, is_bird FROM visit WHERE serial = ? AND alarm_id = ?", visit).fetchone()
    original = None
    if meta["verdict"] is not None:
        birdfy = sorted((r[0], r[1]) for r in service.db.execute(
            "SELECT species, sex FROM visit_species WHERE serial = ? AND alarm_id = ? "
            "AND source = 'birdfy'", visit))
        original = grid.species_label(birdfy, bool(meta["is_bird"]))
    return render(
        request, "view.html", id=row["id"], position=at + 1, count=len(ids), label=label,
        kept=bool(row["kept"]),
        original=original,
        prev=ids[at - 1] if at else None, next=ids[at + 1] if at + 1 < len(ids) else None,
        when=datetime.fromtimestamp(row["ts_utc"], service.tz).strftime("%Y-%m-%d %H:%M"),
        species=grid.species_label(store.effective_species(service.db, visit),
                                   store.is_counted(service.db, visit)))
