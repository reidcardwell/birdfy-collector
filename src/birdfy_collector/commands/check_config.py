from birdfy_collector import settings as settings_mod

NAME = "check-config"
HELP = "Check the settings and say how to fix each problem."
TOLERATE_ERRORS = True


def add_arguments(parser):
    pass


def run(args, settings) -> int:
    for p in settings.errors:
        print("error: " + settings_mod.describe(p))
    for p in settings.warnings:
        print("warning: " + settings_mod.describe(p))
    if not settings.errors:
        print("Settings are valid.")
    return 1 if settings.errors else 0
