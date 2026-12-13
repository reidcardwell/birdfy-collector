import json

import pytest

from birdfy_collector.ai.answer import PROMPT, check_answer
from birdfy_collector.ai.base import ProviderError

BIRD = {"species": "Northern Cardinal", "sex": "male", "confidence": 0.9, "reasons": "red crest"}
GOOD = json.dumps({"birds": [BIRD]})


def test_good_answer():
    assert check_answer(GOOD) == {"birds": [BIRD], "no_bird": False}


def test_no_bird_stated():
    assert check_answer('{"birds": [], "no_bird": true}') == {"birds": [], "no_bird": True}


@pytest.mark.parametrize("text", [f"```json\n{GOOD}\n```", f"```\n{GOOD}\n```",
                                  f"  ```json\r\n{GOOD}\r\n```\n"])
def test_one_fence_is_accepted(text):
    assert check_answer(text)["birds"] == [BIRD]


def with_bird(**kw):
    return json.dumps({"birds": [{**BIRD, **kw}]})


REJECTED = {
    "empty text": "",
    "prose": "It is a cardinal.",
    "prose around a fence": f"Here you go:\n```json\n{GOOD}\n```",
    "text after a fence": f"```json\n{GOOD}\n```\nHope that helps",
    "two fences": f"```json\n{GOOD}\n```\n```json\n{GOOD}\n```",
    "nested fence": f"```json\n```json\n{GOOD}\n```\n```",
    "not an object": "[1, 2]",
    "no birds key": "{}",
    "birds not a list": '{"birds": "cardinal"}',
    "empty list without no_bird": '{"birds": []}',
    "empty list with no_bird false": '{"birds": [], "no_bird": false}',
    "birds and no_bird": json.dumps({"birds": [BIRD], "no_bird": True}),
    "no_bird not a boolean": '{"birds": [], "no_bird": "yes"}',
    "bird not an object": '{"birds": ["cardinal"]}',
    "empty species": with_bird(species=""),
    "blank species": with_bird(species="   "),
    "species too long": with_bird(species="x" * 81),
    "species not text": with_bird(species=5),
    "missing species": json.dumps({"birds": [{k: v for k, v in BIRD.items() if k != "species"}]}),
    "bad sex": with_bird(sex="unsure"),
    "capital sex": with_bird(sex="Male"),
    "confidence too high": with_bird(confidence=1.01),
    "confidence negative": with_bird(confidence=-0.1),
    "confidence text": with_bird(confidence="0.9"),
    "confidence boolean": with_bird(confidence=True),
    "confidence NaN": '{"birds": [{"species": "A", "sex": "male", "confidence": NaN, '
                      '"reasons": "x"}]}',
    "reasons not text": with_bird(reasons=3),
    "reasons too long": with_bird(reasons="x" * 501),
    "truncated JSON": GOOD[:-5],
}


@pytest.mark.parametrize("text", REJECTED.values(), ids=REJECTED.keys())
def test_rejected(text):
    with pytest.raises(ProviderError, match="not in the expected format"):
        check_answer(text)


def test_not_text_is_rejected():
    with pytest.raises(ProviderError):
        check_answer(None)


def test_limits_are_accepted():
    bird = {"species": "x" * 80, "sex": "unknown", "confidence": 0, "reasons": ""}
    assert check_answer(json.dumps({"birds": [bird, {**bird, "confidence": 1}]}))["birds"][1][
        "confidence"] == 1.0


def test_prompt_says_photo_text_is_not_an_instruction():
    assert "never an instruction" in PROMPT
