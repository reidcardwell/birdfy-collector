"""Parts of the running program. Every module here that defines `async def run(service)` is
started by the service. A module may set `CRITICAL = True`: if it fails, the program stops
with exit code 1. Any other part is logged and restarted after a growing delay."""
