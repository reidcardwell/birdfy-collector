import asyncio
import json
import time
from pathlib import Path

from birdfy_collector.ai import answer, base

NAME = "ai-test"
HELP = "Send a bundled sample drawing to the AI provider and check the answer."
SAMPLE = Path(base.__file__).with_name("sample.jpg")


def add_arguments(parser):
    pass


def run(args, settings) -> int:
    provider, why = base.get_provider(settings)
    if provider is None:
        print(f"AI is not usable: {why}")
        return 1
    print("This tests the connection and the answer format, not accuracy.")
    print(f"Provider: {provider.name}\nModel: {provider.model}")
    start = time.monotonic()
    try:
        checked = answer.check_answer(
            asyncio.run(provider.ask([SAMPLE.read_bytes()], answer.PROMPT)))
    except base.ProviderError as e:
        print(f"Failed after {time.monotonic() - start:.1f} s: {e}")
        return 1
    print(f"Time: {time.monotonic() - start:.1f} s\nChecked answer: {json.dumps(checked, indent=2)}")
    return 0
