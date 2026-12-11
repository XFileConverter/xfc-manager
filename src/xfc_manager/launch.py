"""The minimal root launcher of phase 2 (DESIGN.md §8, M2).

A root's launcher scripts (``xfc-cli`` for sh, ``xfc-cli.cmd`` for Windows) run::

    runtime/python-X/… -I -c "<LAUNCH_SHIM>" <core src> <manager src> -- <entry id> <args>

The shim puts the active core and manager on ``sys.path`` and calls ``main()``, which starts the
entry point the way core's boot expects, with the versions ``installed.json`` lists as active.
Phase 3 adds the restart loop (exit code 75), activation of staged versions at start, relocation
repair and the native stub.

The scripts contain the versions of the runtime, core and manager, so they're rewritten after
every activation (``write_launchers``).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path, PurePath

from xfc_core import boot
from xfc_core.errors import XfcError
from xfc_core.manifest import load_manifest
from xfc_core.root import ENV_ROOT, Root, python_in
from xfc_core.state import ENV_SNAPSHOT, Snapshot

LAUNCH_SHIM = (
    "import sys;sys.path[0:0]=[sys.argv.pop(1),sys.argv.pop(1)];"
    "from xfc_manager.launch import main;main()"
)


def entry_command(root: Root, entry_id: str, args: list[str]) -> list[str]:
    snapshot = Snapshot.from_installed(root)
    record = snapshot.get(entry_id)
    core = snapshot.get("xfc.core")
    return [
        str(root.runtime_python()),
        "-I",
        "-c",
        boot.SHIM,
        str(core.dir / "src"),
        "entry",
        f"{entry_id}@{record.version}",
        "--",
        *args,
    ]


def run(root: Root, entry_id: str, args: list[str]) -> int:
    cmd = entry_command(root, entry_id, args)
    env = {**os.environ, ENV_ROOT: str(root.path)}
    env.pop(ENV_SNAPSHOT, None)
    try:
        return subprocess.run(cmd, env=env).returncode
    except KeyboardInterrupt:
        return 130


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--"]:
        args = args[1:]
    if not args:
        sys.exit("usage: launch [--] <entry id> [args]")
    entry_id, rest = args[0], args[1:]
    try:
        root = Root.from_env()
        sys.exit(run(root, entry_id, rest))
    except XfcError as e:
        sys.exit(f"xfc: {e}")


# ---- launcher scripts ---------------------------------------------------------------------


def _rel(root: Root, path: Path) -> str:
    return root.relative(path)


def write_launchers(root: Root, state) -> list[Path]:  # type: ignore[no-untyped-def]
    """(Re)write ``<launcher>`` and ``<launcher>.cmd`` for every active entry point."""
    if not state.runtime:
        return []
    python = python_in(root.runtime_dir_for(state.runtime))
    if python is None:
        return []
    snapshot = Snapshot.from_installed(root)
    try:
        core = snapshot.get("xfc.core").dir / "src"
        manager = snapshot.get("xfc.manager").dir / "src"
    except XfcError:
        return []
    written = []
    for record in snapshot.modules.values():
        try:
            manifest = load_manifest(record.dir)
        except XfcError:
            continue
        if manifest.kind != "entrypoint" or manifest.entrypoint is None:
            continue
        name = manifest.entrypoint.launcher
        py, c, m = (_rel(root, p) for p in (python, core, manager))
        sh = root.path / name
        sh.write_text(
            "#!/bin/sh\n"
            f"# XFileConverter launcher for {manifest.id} (generated: rewritten after updates)\n"
            'here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)\n'
            f'XFC_ROOT="$here" exec "$here/{py}" -I -c "{LAUNCH_SHIM}" '
            f'"$here/{c}" "$here/{m}" -- {manifest.id} "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        sh.chmod(0o755)
        win = lambda p: str(PurePath(p)).replace("/", "\\")  # noqa: E731
        cmd = root.path / f"{name}.cmd"
        cmd.write_text(
            "@echo off\r\n"
            f"rem XFileConverter launcher for {manifest.id} (generated; rewritten on updates)\r\n"
            "setlocal\r\n"
            'set "XFC_ROOT=%~dp0"\r\n'
            'set "XFC_ROOT=%XFC_ROOT:~0,-1%"\r\n'
            f'"%XFC_ROOT%\\{win(py)}" -I -c "{LAUNCH_SHIM}" '
            f'"%XFC_ROOT%\\{win(c)}" "%XFC_ROOT%\\{win(m)}" -- {manifest.id} %*\r\n'
            "exit /b %ERRORLEVEL%\r\n",
            encoding="utf-8",
            newline="",
        )
        written += [sh, cmd]
    return written


if __name__ == "__main__":  # pragma: no cover
    main()
