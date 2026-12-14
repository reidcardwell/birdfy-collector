"""Parse a raw Birdfy event into the fields the collector stores."""

import json
import math
import re
from dataclasses import dataclass, field

from .ids import file_name, valid_alarm_id, valid_photo_name

_NOT_IDENTIFIED = {"bird", "unknown", "unknown bird"}
LATEST = 4102444800  # 2100-01-01: a later time is a broken one, and breaks date handling
_SEX = re.compile(r"^(.*?)\s*\((male|female)\)$", re.IGNORECASE)


class EventError(ValueError):
    pass


@dataclass
class ParsedEvent:
    alarm_id: str
    ts_utc: int
    is_bird: bool
    species: list = field(default_factory=list)  # (species, sex) pairs
    photo_name: str | None = None


def split_label(label: str):
    """'House Finch (male)' -> ('House Finch', 'male'); not identified -> None."""
    label = label.strip()
    m = _SEX.match(label)
    species, sex = (m.group(1).strip(), m.group(2).lower()) if m else (label, "")
    if species.lower() in _NOT_IDENTIFIED or not species:
        return None
    return species, sex


def _labels(description) -> list:
    """The (species, sex) pairs in `aiLabels`, which maps a video frame to its label groups:
    {"0": [{"name": "bird", "objects": [{"desc": "House Finch (male)"}]}]}."""
    if isinstance(description, str):
        try:
            description = json.loads(description)
        except ValueError:
            return []
    frames = description.get("aiLabels") if isinstance(description, dict) else None
    out = []
    for group in (g for groups in (frames.values() if isinstance(frames, dict) else [])
                  if isinstance(groups, list) for g in groups):
        if not isinstance(group, dict) or group.get("name") != "bird":
            continue
        objects = group.get("objects")
        for obj in objects if isinstance(objects, list) else []:
            if isinstance(obj, dict) and isinstance(obj.get("desc"), str):
                pair = split_label(obj["desc"])
                if pair and pair not in out:
                    out.append(pair)
    return out


def _seconds(value) -> int:
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise EventError("event time is missing or not a number")
    seconds = int(value // 1000) if value >= 1e11 else int(value)
    if not 0 < seconds < LATEST:
        raise EventError("event time is out of range")
    return seconds


def parse_event(raw: dict) -> ParsedEvent:
    if not isinstance(raw, dict):
        raise EventError("event is not an object")
    alarm_id = raw.get("alarmId") or raw.get("id")
    if not valid_alarm_id(alarm_id):
        raise EventError("event has a missing or invalid alarm id")
    when = raw.get("alertTime") if raw.get("alertTime") is not None else raw.get("time")
    ts = _seconds(when)
    species = _labels(raw.get("description"))
    pic = raw.get("pic")
    photo = None
    if pic:
        photo = file_name(str(pic))
        if not valid_photo_name(photo):
            raise EventError("event photo has an invalid file name")
    is_bird = bool(species) or raw.get("aiRecognitionStatus") == "auto_success"
    return ParsedEvent(alarm_id, ts, is_bird, species, photo)
