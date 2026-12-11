"""``python -m xfc_manager``: create a root, or run an entry point of one.

The everyday commands (install, update, …) are in the CLI: ``xfc modules …``.
"""

from __future__ import annotations

import argparse
import logging
import sys

from xfc_core.errors import XfcError
from xfc_core.root import Root

from .init import init_root
from .launch import run
from .manager import describe_plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m xfc_manager", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init", help="create an XFileConverter folder (root) and fill it")
    p.add_argument("root")
    p.add_argument("--registry", help="official registry index URL (default: the public one)")
    p.add_argument("--module", action="append", default=[], help="also install this module")
    p.add_argument("--no-defaults", action="store_true", help="only core and manager")
    p.add_argument("--uv", help="uv executable to copy into the root (default: from the PATH)")
    p = sub.add_parser(
        "repair", help="fix a root: unfinished installs, the launch pointer, the launcher files"
    )
    p.add_argument("root")
    p = sub.add_parser("run", help="run an entry point of a root")
    p.add_argument("--root", required=True)
    p.add_argument("-e", "--entry", default="entry.cli")
    p.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

    try:
        if args.command == "init":
            from pathlib import Path

            def progress(mid: str, stage: str, fraction: float | None) -> None:
                if fraction is None:
                    print(f"  {mid}: {stage}", file=sys.stderr)

            plan, staged, activated, launchers = init_root(
                args.root,
                registry=args.registry,
                modules=args.module,
                defaults=not args.no_defaults,
                uv=Path(args.uv) if args.uv else None,
                progress=progress,
            )
            for line in describe_plan(plan):
                print(line)
            for w in staged.warnings:
                print(f"warning: {w}", file=sys.stderr)
            for launcher in launchers:
                print(f"launcher: {launcher}")
            return 0
        if args.command == "repair":
            from .launch import repair

            for action in repair(Root(args.root)) or ["nothing to repair"]:
                print(action)
            return 0
        rest = args.args[1:] if args.args[:1] == ["--"] else args.args
        return run(Root(args.root), args.entry, rest)
    except XfcError as e:
        print(f"xfc: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
