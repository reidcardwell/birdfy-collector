"""Checks for ids and file names that come from outside, and derived ids."""

import hashlib
import re

_ALARM = re.compile(r"[A-Za-z0-9_-]{1,64}")
_PHOTO = re.compile(r"[A-Za-z0-9._-]{1,200}")
PHOTO_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def valid_alarm_id(value) -> bool:
    return isinstance(value, str) and _ALARM.fullmatch(value) is not None


def valid_photo_name(value) -> bool:
    return (isinstance(value, str) and not value.startswith(".")
            and _PHOTO.fullmatch(value) is not None
            and value.lower().endswith(PHOTO_EXTENSIONS))


def file_name(key_or_url: str) -> str:
    """Drop the query, keep what follows the last '/' and then the last ':'."""
    path = key_or_url.split("?", 1)[0]
    return path.rsplit("/", 1)[-1].rsplit(":", 1)[-1]


def public_id(serial: str) -> str:
    return hashlib.sha256(serial.encode()).hexdigest()[:8]
