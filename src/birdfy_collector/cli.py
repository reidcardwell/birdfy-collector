"""Command line entry. Commands are modules in `commands/` with NAME, HELP,
add_arguments(parser) and run(args, settings) -> int. Optional: NEED_PAGE (serves the
page), TOLERATE_ERRORS (reports settings problems itself)."""

import argparse
import importlib
import os
import pkgutil
import sys

from birdfy_collector import commands, redact
from birdfy_collector import settings as settings_mod


def discover():
    mods = [importlib.import_module(f"{commands.__name__}.{i.name}")
            for i in pkgutil.iter_modules(commands.__path__)]
    return sorted((m for m in mods if hasattr(m, "NAME")), key=lambda m: m.NAME)


def build_parser(mods):
    parser = argparse.ArgumentParser(prog="birdfy-collector")
    sub = parser.add_subparsers(dest="command", required=True)
    for mod in mods:
        mod.add_arguments(sub.add_parser(mod.NAME, help=mod.HELP, description=mod.HELP))
    return parser


def main(argv=None, env=None, **load_kwargs) -> int:
    os.umask(0o077)
    env = os.environ if env is None else env
    mods = discover()
    args = build_parser(mods).parse_args(argv)
    mod = next(m for m in mods if m.NAME == args.command)
    s = settings_mod.load(env, need_page=getattr(mod, "NEED_PAGE", False), **load_kwargs)
    if s.errors and not getattr(mod, "TOLERATE_ERRORS", False):
        for p in s.errors:
            print(settings_mod.describe(p), file=sys.stderr)
        return 2
    redact.setup_logging(s.log_level)
    return mod.run(args, s)
