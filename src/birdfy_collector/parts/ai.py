"""AI checks, one at a time. Not critical: whatever goes wrong here is stored on the check and
never reaches the collection or the visit."""

import asyncio
import logging

from ..ai import service as ai

log = logging.getLogger(__name__)

CRITICAL = False
POLL = 5  # seconds between looks at the queue when nothing wakes it
WAKE = ("collected", "settings")


async def run(service) -> None:
    ai.recover(service)
    changes = service.subscribe()
    queue = True
    try:
        while True:
            try:
                if queue:
                    ai.queue_auto(service)
                while await ai.run_next(service):
                    pass
            except Exception:
                log.exception("the AI queue could not be worked")
            try:
                queue = await asyncio.wait_for(changes.get(), POLL) in WAKE
            except TimeoutError:
                queue = False
    finally:
        service.unsubscribe(changes)
