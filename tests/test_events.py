import json

import pytest
from factories import photo_name, raw_event

from birdfy_collector.events import EventError, parse_event


def test_parses_a_normal_event():
    ev = parse_event(raw_event(alarm_id="a1", alert_ms=1700000000000, labels=("House Finch (male)",)))
    assert ev.alarm_id == "a1"
    assert ev.ts_utc == 1700000000
    assert ev.is_bird
    assert ev.species == [("House Finch", "male")]
    assert ev.photo_name == photo_name(1700000000000, 1700000000000)


def test_id_and_time_fallbacks_and_seconds():
    raw = {"id": "x-1", "time": 1700000000}
    ev = parse_event(raw)
    assert (ev.alarm_id, ev.ts_utc, ev.is_bird, ev.species, ev.photo_name) == (
        "x-1", 1700000000, False, [], None)


def test_species_without_sex_and_two_birds():
    ev = parse_event(raw_event(labels=("Blue Jay", "House Finch (female)", "House Finch (male)")))
    assert ev.species == [("Blue Jay", ""), ("House Finch", "female"), ("House Finch", "male")]


@pytest.mark.parametrize("label", ["Bird", "Unknown", "Unknown bird", "unknown BIRD"])
def test_unidentified_labels_give_no_species(label):
    ev = parse_event(raw_event(labels=(label,)))
    assert ev.species == []
    assert not ev.is_bird


def test_auto_success_means_bird_even_without_species():
    ev = parse_event(raw_event(labels=("Bird",), ai_status="auto_success"))
    assert ev.is_bird and ev.species == []


def test_only_the_bird_group_is_read():
    desc = {"aiLabels": [{"name": "squirrel", "objects": [{"desc": "Gray Squirrel"}]},
                         {"name": "bird", "objects": [{"desc": "Blue Jay"}]}]}
    ev = parse_event(raw_event(description=json.dumps(desc)))
    assert ev.species == [("Blue Jay", "")]
    desc = {"aiLabels": [{"name": "squirrel", "objects": [{"desc": "Gray Squirrel"}]}]}
    assert parse_event(raw_event(description=json.dumps(desc))).species == []


@pytest.mark.parametrize("change", [
    {"alarmId": None}, {"alarmId": "bad id/../x"}, {"alertTime": None}, {"alertTime": "soon"},
    {"pic": "https://example.com/photos/.hidden.jpeg"}, {"pic": "https://example.com/a/b c.jpeg"},
])
def test_bad_events_raise(change):
    with pytest.raises(EventError):
        parse_event(raw_event(**change))


def test_missing_time_and_id_raise():
    with pytest.raises(EventError):
        parse_event({"alarmId": "a1"})
    with pytest.raises(EventError):
        parse_event({"alertTime": 1700000000000})
