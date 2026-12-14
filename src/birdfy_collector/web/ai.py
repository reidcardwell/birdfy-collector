"""The page's AI routes: the two switches, Ask AI, Accept and Test. With AI off every route
except the switches refuses and changes nothing."""

import json

from .. import store
from ..ai import service as ai
from . import actions
from .actions import Refused, reply

OFF = "AI help is off."


def need_on(service) -> None:
    if not ai.help_on(service):
        raise Refused(OFF, 409)


def visit_of(service, data):
    return actions.visit_of(service.db, data.get("visit"))


def suggestion(check) -> dict:
    """What a finished check says, as pairs for a correction and words for the page."""
    data = json.loads(check["result_json"])
    birds = data["birds"]
    return {"no_bird": data["no_bird"],
            "pairs": sorted({(b["species"], "" if b["sex"] == "unknown" else b["sex"])
                             for b in birds}), "birds": birds}


async def switch_route(request):
    service = request.app["service"]
    data = await actions.body(request)
    key, on = data.get("switch"), data.get("on")
    if key not in ai.SWITCHES or not isinstance(on, bool):
        raise Refused("switch must be ai_help or ai_automatic, and on must be true or false.")
    if on and (why := ai.reason(service)):
        raise Refused(f"AI cannot be switched on: {why}.", 409)
    ai.set_switch(service, key, on)
    service.publish("settings")
    return reply(f"{'AI help' if key == ai.HELP else 'Automatic checks'} "
                 f"{'on' if on else 'off'}.", ai_help=ai.help_on(service),
                 ai_automatic=ai.automatic_on(service))


async def ask_route(request):
    service = request.app["service"]
    data = await actions.body(request)
    need_on(service)
    visit = visit_of(service, data)
    if not ai.has_photos(service.db, visit):
        raise Refused("This visit has no saved photos to send.", 409)
    if ai.active_check(service.db, visit):
        raise Refused("A check of this visit is already waiting.", 409)
    if ai.queue_asked(service, visit) is None:
        raise Refused(OFF, 409)
    service.publish("settings")
    return reply("The photos will be sent to the AI provider shortly.")


async def status_route(request):
    """The state of a visit's newest check, for the page to watch while it waits."""
    service = request.app["service"]
    data = await actions.body(request)
    need_on(service)
    check, _ = ai.latest(service.db, visit_of(service, data))
    return reply("", state=check["status"] if check else None)


async def accept_route(request):
    service = request.app["service"]
    data = await actions.body(request)
    need_on(service)
    visit = visit_of(service, data)
    check_id = data.get("check")
    if isinstance(check_id, bool) or not isinstance(check_id, int):
        raise Refused("A check is needed.")
    check = service.db.execute(
        "SELECT * FROM ai_check WHERE id = ? AND serial = ? AND alarm_id = ? AND status = 'done'",
        (check_id, *visit)).fetchone()
    if check is None:
        raise Refused("There is no finished check of this visit with that number.", 409)
    found = suggestion(check)
    if found["no_bird"]:
        store.set_not_bird(service.db, visit)
        text = "Marked as not a bird."
    else:
        store.set_species(service.db, visit, actions.species_list(
            [{"species": sp, "sex": sex} for sp, sex in found["pairs"]]))
        text = "Correction saved."
    service.publish("corrected")
    return actions.corrected_reply(service, visit, text)


async def test_route(request):
    service = request.app["service"]
    await actions.body(request)
    worked, text = await ai.test_provider(service)
    return reply(text, 200 if worked else 502, worked=worked)


def add_routes(app) -> None:
    for name, handler in (("switch", switch_route), ("ask", ask_route), ("status", status_route),
                          ("accept", accept_route), ("test", test_route)):
        app.router.add_post(f"/actions/ai/{name}", handler)
