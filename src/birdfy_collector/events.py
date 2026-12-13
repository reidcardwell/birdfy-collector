"""Parse a raw Birdfy event into the fields the collector stores."""

import json
import re
from dataclasses import dataclass, field

from .ids import file_name, valid_alarm_id, valid_photo_name

_NOT_IDENTIFIED = {"bird", "unknown", "unknown bird"}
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
    if isinstance(description, str):
        try:
            description = json.loads(description)
        except ValueError:
            return []
    groups = description.get("aiLabels") if isinstance(description, dict) else None
    out = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict) or group.get("name") != "bird":
            continue
        for obj in group.get("objects") or []:
            if isinstance(obj, dict) and isinstance(obj.get("desc"), str):
                pair = split_label(obj["desc"])
                if pair and pair not in out:
                    out.append(pair)
    return out


def _seconds(value) -> int:
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise EventError(f"event time is missing or not a number: {value!r}")
    return int(value / 1000) if value >= 1e11 else int(value)


def parse_event(raw: dict) -> ParsedEvent:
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
