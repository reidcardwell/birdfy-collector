import json

from birdfy_collector import diagnostics

NAME = "diagnostics"
HELP = "Print a redacted report that is safe to paste into a public issue."
TOLERATE_ERRORS = True  # a broken setting is part of what the report shows


def add_arguments(parser):
    pass


def run(args, settings) -> int:
    print(json.dumps(diagnostics.build(settings), indent=2, sort_keys=True))
    return 0
