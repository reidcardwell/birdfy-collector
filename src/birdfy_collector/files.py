"""Photo and thumbnail files on disk."""

import io
import os
import shutil
from pathlib import Path

from PIL import Image

from .ids import valid_alarm_id, valid_photo_name

CACHEDIR_TAG = (
    "Signature: 8a477f597d28d172789f06886806bc55\n"
    "# Not backed up: rebuildable or expiring files (https://bford.info/cachedir/)\n"
)
THUMB_WIDTH = 480


class CorruptImage(ValueError):
    pass


def ensure_dirs(data_dir) -> None:
    data_dir = Path(data_dir)
    for sub in ("photos/kept", "photos/unkept", "thumbs"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)
    for sub in ("photos/unkept", "thumbs"):
        (data_dir / sub / "CACHEDIR.TAG").write_text(CACHEDIR_TAG)


def photo_path(data_dir, public_id, alarm_id, name, kept) -> Path:
    if not (valid_alarm_id(alarm_id) and valid_photo_name(name)):
        raise ValueError("invalid alarm id or photo name")
    if not public_id.isalnum():
        raise ValueError("invalid feeder id")
    return Path(data_dir) / "photos" / ("kept" if kept else "unkept") / public_id / alarm_id / name


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


def write_photo(path: Path, data: bytes) -> None:
    """Decode the whole image first; write beside the target, then rename."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
    except Exception as e:
        raise CorruptImage(f"image does not decode: {e}") from e
    _write_atomic(path, data)


def move_photo(data_dir, public_id, alarm_id, name, to_kept: bool) -> Path:
    src = photo_path(data_dir, public_id, alarm_id, name, not to_kept)
    dest = photo_path(data_dir, public_id, alarm_id, name, to_kept)
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dest)
    return dest


def thumb_path(data_dir, photo_id) -> Path:
    return Path(data_dir) / "thumbs" / f"{int(photo_id)}.jpg"


def thumbnail(data_dir, photo_id, source: Path) -> Path:
    """480 px wide, made on first use, stored by photo id."""
    path = thumb_path(data_dir, photo_id)
    if path.exists():
        return path
    with Image.open(source) as img:
        img = img.convert("RGB")
        height = max(1, round(img.height * THUMB_WIDTH / img.width))
        buf = io.BytesIO()
        img.resize((THUMB_WIDTH, height)).save(buf, "JPEG", quality=80)
    _write_atomic(path, buf.getvalue())
    return path


def delete_file(data_dir, path) -> bool:
    """Delete a file only inside photos/unkept or thumbs. Returns whether one was removed."""
    data_dir = Path(data_dir).resolve()
    target = Path(path).resolve()
    if not any(target.is_relative_to(data_dir / sub) for sub in ("photos/unkept", "thumbs")):
        raise ValueError(f"refusing to delete outside photos/unkept and thumbs: {path}")
    if not target.is_file():
        return False
    target.unlink()
    return True


def free_space(data_dir) -> int:
    return shutil.disk_usage(data_dir).free
