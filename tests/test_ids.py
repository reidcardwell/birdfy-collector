import hashlib

import pytest
from factories import photo_name

from birdfy_collector import ids


@pytest.mark.parametrize("v", ["a", "alarm-1_X", "A" * 64])
def test_valid_alarm_ids(v):
    assert ids.valid_alarm_id(v)


@pytest.mark.parametrize("v", ["", "../x", "a/b", "A" * 65, "a b", "a\n", None])
def test_invalid_alarm_ids(v):
    assert not ids.valid_alarm_id(v)


def test_photo_names():
    assert ids.valid_photo_name(photo_name())
    assert ids.valid_photo_name("A" * 196 + ".jpg")


@pytest.mark.parametrize("v", ["", "..", ".hidden", "../a.jpg", "a/b.jpg", "a\\b.jpg", "A" * 197 + ".jpg",
                               "a.jpg\n", "x.html", "x.js", "x.svg", "noext"])
def test_invalid_photo_names(v):
    assert not ids.valid_photo_name(v)


def test_file_name_drops_query_and_path():
    assert ids.file_name("https://example.com/a/b/p.jpeg?X-Amz-Signature=q/z:y") == "p.jpeg"
    assert ids.file_name("bucket/key/p.jpeg") == "p.jpeg"
    assert ids.file_name("folder:p.jpeg") == "p.jpeg"
    assert ids.file_name("plain.jpeg") == "plain.jpeg"
    assert ids.file_name("https://example.com/dir/") == ""


def test_file_name_of_traversal_is_safe_or_empty():
    assert ids.valid_photo_name(ids.file_name("https://example.com/../../etc/p.jpeg"))
    assert not ids.valid_photo_name(ids.file_name("https://example.com/a/.."))


def test_public_id():
    out = ids.public_id("TESTSERIAL0001")
    assert out == hashlib.sha256(b"TESTSERIAL0001").hexdigest()[:8]
    assert len(out) == 8
