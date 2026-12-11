"""The root launcher (DESIGN-launcher.md).

A root's launcher files (``xfc-cli``, ``xfc-cli.cmd``, later the native stub) read
``state/launch.ptr`` and run::

    <python> -I -c "<LAUNCH_SHIM>" <core src> <manager src> -- <entry id> <args>

The shim puts that core and manager on ``sys.path`` and calls ``main()``. The launcher stays the
parent of the entry point for its whole run:

1. ``<entry id> --xfc-launcher …`` runs a launcher command (status, rollback, activate, repair),
   which works even when the entry point itself is broken;
2. it registers itself as an instance (``module = "launcher"``);
3. it repairs a moved root, and, if no other instance runs, activates staged versions and
   removes the ones nothing uses; when that changed the core, the manager or the runtime, it
   starts itself again with the new ones (re-exec);
4. it starts the entry point with ``XFC_LAUNCHER=<its token>`` and waits;
5. exit code 75 with a restart request (``restart()``) → back to 3 with the requested argv;
   exit code 70 (a crash) soon after an update → offer a rollback; anything else is passed on.

The normal path imports only a few small modules; ``Manager`` is imported only when there is
something to do.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from xfc_core import boot
from xfc_core.errors import XfcError
from xfc_core.instances import ENV_LAUNCHER, Instance, others_running, register
from xfc_core.root import ENV_ROOT, Root, atomic_write
from xfc_core.state import ENV_SNAPSHOT, Snapshot

from .launchfile import LAUNCH_SHIM, read_pointer, write_launchers, write_pointer

__all__ = [
    "EXIT_CRASH",
    "EXIT_RESTART",
    "LAUNCH_SHIM",
    "Launcher",
    "main",
    "restart",
    "resume_state",
    "run",
    "write_launchers",
]

EXIT_RESTART = 75  # the entry point asks its launcher for a restart (with a restart file)
EXIT_CRASH = boot.EXIT_CRASH  # 70: the entry point crashed
ENV_RESUME = "XFC_RESUME"  # file with the resume state of a restarted entry point
ENV_REEXEC = "XFC_LAUNCH_REEXEC"  # set for a launcher started by a launcher that just updated
LAUNCHER_FLAG = "--xfc-launcher"
RESTART_LIMIT = 5  # restarts …
RESTART_WINDOW = 60.0  # … within this many seconds, then the launcher gives up
CRASH_WINDOW = 24 * 3600.0  # a crash this soon after an activation offers a rollback

log = logging.getLogger("xfc.launcher")


def _setup_logging(root: Root) -> None:
    if log.handlers:
        return
    handler = logging.FileHandler(root.logs_dir / "launcher.log", encoding="utf-8", delay=True)
    handler.setFormatter(logging.Formatter("%(asctime)s %(process)d %(levelname)s %(message)s"))
    for name in ("xfc.launcher", "xfc.manager"):
        logger = logging.getLogger(name)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    root.logs_dir.mkdir(parents=True, exist_ok=True)


# ---- starting processes -------------------------------------------------------------------


def entry_command(root: Root, entry_id: str, args: list[str]) -> list[str]:
    snapshot = Snapshot.from_installed(root)
    record = snapshot.get(entry_id)
    core = snapshot.get("xfc.core")
    return [
        str(root.runtime_python()),
        "-I",
        # UTF-8 mode: stdout/stderr and open() use UTF-8 on every platform (Windows pipes would
        # otherwise use the ANSI code page and fail on characters such as "→")
        "-X",
        "utf8",
        "-c",
        boot.SHIM,
        str(core.dir / "src"),
        "entry",
        f"{entry_id}@{record.version}",
        "--",
        *args,
    ]


def _base_env(root: Root) -> dict[str, str]:
    env = {**os.environ, ENV_ROOT: str(root.path)}
    for name in (ENV_SNAPSHOT, ENV_LAUNCHER, ENV_RESUME, ENV_REEXEC):
        env.pop(name, None)
    return env


def _run_child(cmd: list[str], env: dict[str, str]) -> int:
    """Run ``cmd`` and wait for it. Ctrl+C reaches the child from the terminal, so the launcher
    only waits; SIGTERM and SIGHUP are passed on. Returns the exit code (128+N for signal N)."""
    proc: subprocess.Popen[bytes] | None = None

    def forward(signum: int, frame: object) -> None:
        if proc is not None:
            try:
                proc.send_signal(signum)
            except OSError:
                pass

    def ignore(signum: int, frame: object) -> None:
        pass

    # handlers, not SIG_IGN: an ignored signal would stay ignored in the child
    wanted: dict[int, Any] = {signal.SIGINT: ignore}
    if os.name == "posix":
        wanted |= {signal.SIGTERM: forward, signal.SIGHUP: forward}
    elif hasattr(signal, "SIGBREAK"):
        wanted[signal.SIGBREAK] = ignore
    old = {}
    for signum, handler in wanted.items():
        old[signum] = signal.signal(signum, handler)
    try:
        proc = subprocess.Popen(cmd, env=env)
        code = proc.wait()
    finally:
        for signum, handler in old.items():
            signal.signal(signum, handler)
    return 128 - code if code < 0 else code


# ---- the launcher -------------------------------------------------------------------------


class Launcher:
    def __init__(self, root: Root, entry_id: str) -> None:
        self.root = root
        self.entry_id = entry_id
        self.instance: Instance | None = None
        self._restarts: list[float] = []

    @property
    def token(self) -> str:
        assert self.instance is not None
        return self.instance.token

    def run(self, args: list[str]) -> int:
        _setup_logging(self.root)
        reexec = os.environ.pop(ENV_REEXEC, None) == "1"
        resume = os.environ.pop(ENV_RESUME, None)
        os.environ.pop(ENV_LAUNCHER, None)  # started from another entry point: not its child
        snapshot = Snapshot.from_installed(self.root)
        own = {k: v for k, v in snapshot.modules.items() if k in ("xfc.core", "xfc.manager")}
        # register first, then look for others: of two launchers starting at the same time, at
        # least one sees the other and leaves the staged versions alone (L4)
        self.instance = register(self.root, Snapshot(self.root, own), "launcher")
        try:
            while True:
                if not reexec and self.prepare():
                    return self.reexec(args, resume)
                reexec = False
                code = self.start(args, resume)
                if resume:
                    Path(resume).unlink(missing_ok=True)
                    resume = None
                if code == EXIT_RESTART:
                    request = self.take_restart()
                    if request is not None:
                        if self._too_many_restarts():
                            print(
                                f"xfc: {self.entry_id} asked for a restart {RESTART_LIMIT} times "
                                f"within {RESTART_WINDOW:.0f} s; stopping",
                                file=sys.stderr,
                            )
                            log.error("restart loop of %s stopped", self.entry_id)
                            return 1
                        argv, resume = request
                        if argv is not None:
                            args = argv
                        log.info("restarting %s", self.entry_id)
                        continue
                if code == EXIT_CRASH:
                    self.after_crash()
                return code
        finally:
            self.instance.close()

    # -- start-up maintenance --

    def prepare(self) -> bool:
        """Repair a moved root, migrate an older root, activate staged versions if nothing else
        runs. True if the launcher has to start again (core, manager or runtime changed)."""
        from .state import InstalledState

        try:
            state = InstalledState.load(self.root)
        except XfcError as e:
            log.warning("can't read the installed state: %s", e)
            return False
        moved = bool(state.last_root) and state.last_root != str(self.root.path)
        staged = [mid for mid, m in state.modules.items() if m.staged]
        staged += [f"runtime.{c}" for c in state.runtime_staged]
        migrate = not self.root.launch_file.exists()
        # a Python runtime left behind by an update (gc keeps it while an instance uses it)
        keep = {f"python-{state.runtime}", f"python-{state.runtime_staged.get('python')}"}
        old_runtime = bool(state.runtime) and any(
            d.name not in keep for d in self.root.runtime_dir.glob("python-*")
        )
        if os.name == "nt":
            from .launchfile import remove_old_files

            remove_old_files(self.root)  # stubs and uv replaced while they ran
        if not (moved or staged or migrate or old_runtime):
            return False
        before = self._pointer()
        from .errors import BusyError
        from .manager import Manager

        try:
            manager = Manager(self.root, lock_timeout=0)
            if moved:  # repair() reports the move itself
                for action in manager.repair():
                    log.info("repair: %s", action)
            if migrate:
                write_pointer(self.root, InstalledState.load(self.root))
                for path in write_launchers(self.root):
                    log.info("wrote %s", path.name)
            if staged or old_runtime:
                others = others_running(self.root)
                if others:
                    if staged:
                        log.info(
                            "staged %s stay staged: %d other instance(s) running",
                            ", ".join(staged),
                            len(others),
                        )
                else:
                    activated: list[str] = []
                    if staged:
                        result = manager.activate()
                        activated = result.activated
                        for ref in activated:
                            log.info("activated %s", ref)
                        for mid, why in result.deferred.items():
                            log.info("%s stays staged: %s", mid, why)
                    if activated or old_runtime:
                        for path in manager.gc(prune_uv_cache=False):
                            log.info("removed %s", path)
        except BusyError:
            log.info("another module operation is running; the next start tries again")
        except XfcError as e:
            log.warning("start-up maintenance failed: %s", e)
        return before is not None and self._pointer() != before

    def _pointer(self) -> bytes | None:
        try:
            return self.root.launch_file.read_bytes()
        except OSError:
            return None

    def reexec(self, args: list[str], resume: str | None) -> int:
        """Start the launcher again with the core, manager and runtime the pointer names."""
        py, core, mgr = read_pointer(self.root)
        cmd = [str(py), "-I", "-c", LAUNCH_SHIM, str(core), str(mgr), "--", self.entry_id, *args]
        env = _base_env(self.root)
        env[ENV_REEXEC] = "1"
        if resume:
            env[ENV_RESUME] = resume
        log.info("starting the launcher again with %s and %s", core.parent, mgr.parent)
        assert self.instance is not None
        self.instance.close()  # the new launcher registers itself
        if os.name == "posix":
            sys.stdout.flush()
            sys.stderr.flush()
            os.execve(str(py), cmd, env)
        return _run_child(cmd, env)  # Windows has no exec: wait and pass the code on

    # -- the entry point --

    def start(self, args: list[str], resume: str | None) -> int:
        cmd = entry_command(self.root, self.entry_id, args)
        env = _base_env(self.root)
        env[ENV_LAUNCHER] = self.token
        if resume:
            env[ENV_RESUME] = resume
        return _run_child(cmd, env)

    def take_restart(self) -> tuple[list[str] | None, str | None] | None:
        """The restart request of this launcher's entry point: (argv, resume file)."""
        f = self.root.restart_dir / f"{self.token}.json"
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            log.warning("unreadable restart request %s: %s", f, e)
            f.unlink(missing_ok=True)
            return None
        f.unlink(missing_ok=True)
        argv = data.get("argv") if isinstance(data, dict) else None
        if not (isinstance(argv, list) and all(isinstance(a, str) for a in argv)):
            argv = None
        resume = None
        if isinstance(data, dict) and data.get("resume") is not None:
            path = self.root.restart_dir / f"{self.token}.resume.json"
            atomic_write(path, json.dumps(data["resume"]))
            resume = str(path)
        return argv, resume

    def _too_many_restarts(self) -> bool:
        now = time.monotonic()
        self._restarts = [t for t in self._restarts if now - t < RESTART_WINDOW] + [now]
        return len(self._restarts) > RESTART_LIMIT

    # -- crash right after an update (L7) --

    def recent_updates(self) -> list[tuple[str, str, str]]:
        """(id, active, previous) of the entry point, core and manager when one of them was
        activated within ``CRASH_WINDOW`` and has a previous version."""
        from .state import InstalledState

        try:
            state = InstalledState.load(self.root)
        except XfcError:
            return []
        out = []
        for mid in (self.entry_id, "xfc.core", "xfc.manager"):
            m = state.modules.get(mid)
            if m is None or m.active is None or m.previous is None or m.active.is_link:
                continue
            age = _age(m.active.activated_at)
            if age is not None and age < CRASH_WINDOW:
                out.append((mid, m.active.version, m.previous.version))
        return out

    def after_crash(self) -> None:
        recent = self.recent_updates()
        if not recent:
            return
        updated = ", ".join(f"{mid} {new}" for mid, new, _ in recent)
        print(f"xfc: {self.entry_id} crashed soon after an update ({updated}).", file=sys.stderr)
        log.warning("%s crashed soon after an update (%s)", self.entry_id, updated)
        name = launcher_name(self.root, self.entry_id)
        if not _interactive():
            for mid, _new, old in recent:
                print(
                    f"  to go back to {mid} {old}: {name} {LAUNCHER_FLAG} rollback {mid}",
                    file=sys.stderr,
                )
            return
        for mid, new, old in recent:
            sys.stderr.write(f"Roll back {mid} {new} -> {old}? [y/N] ")
            sys.stderr.flush()
            if sys.stdin.readline().strip().lower() not in ("y", "yes"):
                continue
            try:
                _rollback(self.root, mid)
            except XfcError as e:
                print(f"xfc: {e}", file=sys.stderr)


def _age(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        then = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return (datetime.now(UTC) - then).total_seconds()


def _interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def launcher_name(root: Root, entry_id: str) -> str:
    """The launcher file name of an entry point (``xfc-cli``), for messages."""
    from xfc_core.manifest import load_manifest

    try:
        manifest = load_manifest(Snapshot.from_installed(root).get(entry_id).dir)
        if manifest.entrypoint is not None:
            return manifest.entrypoint.launcher
    except XfcError:
        pass
    return entry_id


def _rollback(root: Root, module_id: str) -> None:
    from .manager import Manager

    version = Manager(root).rollback(module_id)
    print(f"{module_id}: back to {version} (pinned; `unpin` lifts that)", file=sys.stderr)


# ---- launcher commands (L7) ---------------------------------------------------------------

LAUNCHER_HELP = """\
usage: {name} --xfc-launcher COMMAND

Commands of the launcher itself; they work even when {entry} can't start.
  status        versions (active, staged, previous) and running instances
  rollback ID   go back to the previous version of module ID
  activate      activate staged versions now (only when nothing else runs)
  repair        fix unfinished installs, the stored root path and the launcher files
"""


def launcher_command(root: Root, entry_id: str, args: list[str]) -> int:
    from .manager import Manager
    from .state import InstalledState

    _setup_logging(root)
    os.environ.pop(ENV_LAUNCHER, None)
    command = args[0] if args else "help"
    if command == "status":
        state = InstalledState.load(root)
        print(f"root:    {root.path}")
        print(f"runtime: python {state.runtime or '(none: the system Python)'}", end="")
        print(f", uv {state.uv or '?'}" + (f", launcher {state.stub}" if state.stub else ""))
        for component, version in sorted(state.runtime_staged.items()):
            print(f"staged:  runtime.{component} {version}")
        for mid in sorted(state.modules):
            m = state.modules[mid]
            line = f"{mid:<24} {m.active.version if m.active else '-'}"
            if m.active and m.active.is_link:
                line += f" (linked: {m.active.path})"
            if m.staged:
                line += f", staged {m.staged.version}"
            if m.previous:
                line += f", previous {m.previous.version}"
            if m.pinned:
                line += f", pinned {m.pinned}"
            print(line)
        for inst in others_running(root):
            print(f"running: {inst.module or '?'} (pid {inst.pid})")
        return 0
    if command == "rollback":
        if len(args) != 2:
            print(f"usage: {LAUNCHER_FLAG} rollback MODULE-ID", file=sys.stderr)
            return 2
        _rollback(root, args[1])
        return 0
    if command == "activate":
        result = Manager(root).activate()
        for ref in result.activated:
            print(f"activated {ref}")
        for mid, why in result.deferred.items():
            print(f"{mid} stays staged: {why}")
        if not result.activated and not result.deferred:
            print("nothing is staged")
        return 0
    if command == "repair":
        for action in repair(root) or ["nothing to repair"]:
            print(action)
        return 0
    print(LAUNCHER_HELP.format(name=launcher_name(root, entry_id), entry=entry_id), end="")
    return 0 if command in ("help", "-h", "--help") else 2


def repair(root: Root) -> list[str]:
    """``Manager.repair()``, plus the pointer file and the launcher files."""
    from .manager import Manager
    from .state import InstalledState

    actions = Manager(root).repair()
    if write_pointer(root, InstalledState.load(root)):
        actions.append(f"wrote {root.relative(root.launch_file)}")
    actions += [f"wrote {p.name}" for p in write_launchers(root)]
    return actions


# ---- the API for entry points (L6) --------------------------------------------------------


def restart(argv: list[str] | None = None, resume_state: Any = None) -> NoReturn:
    """Restart the running entry point through its launcher, so staged versions take effect.

    ``argv`` defaults to the current arguments; ``resume_state`` (anything JSON can hold) is
    handed to the new process (``resume_state()``). Raises ``SystemExit``: let it propagate.
    Without a launcher parent (a dev run), the root launcher is started on its own instead.
    """
    root = Root.from_env()
    if argv is None:
        argv = sys.argv[1:]
    token = os.environ.get(ENV_LAUNCHER)
    if token:
        atomic_write(
            root.restart_dir / f"{token}.json",
            json.dumps({"argv": list(argv), "resume": resume_state}),
        )
        raise SystemExit(EXIT_RESTART)
    script = root.path / Path(sys.argv[0]).name
    if os.name == "nt":
        script = script.with_name(script.name + ".cmd")
    if not script.is_file():
        from .errors import ManagerError

        raise ManagerError(f"can't restart: no launcher {script}")
    env = _base_env(root)
    if resume_state is not None:
        path = root.restart_dir / f"detached-{os.getpid()}-{secrets.token_hex(4)}.resume.json"
        atomic_write(path, json.dumps(resume_state))
        env[ENV_RESUME] = str(path)
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(["cmd", "/c", str(script), *argv], env=env, creationflags=flags)
    else:
        subprocess.Popen([str(script), *argv], env=env, start_new_session=True)
    print(f"xfc: restarted through {script.name} in a new process", file=sys.stderr)
    raise SystemExit(0)


def resume_state() -> Any:
    """The resume state passed to ``restart()`` by the previous run, or None."""
    path = os.environ.get(ENV_RESUME)
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---- entry ----------------------------------------------------------------------------------


def run(root: Root, entry_id: str, args: list[str]) -> int:
    """Run an entry point through the launcher logic (``python -m xfc_manager run``)."""
    if args[:1] == [LAUNCHER_FLAG]:
        return launcher_command(root, entry_id, args[1:])
    return Launcher(root, entry_id).run(args)


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--"]:
        args = args[1:]
    if not args:
        sys.exit("usage: launch [--] <entry id> [args]")
    entry_id, rest = args[0], args[1:]
    try:
        sys.exit(run(Root.from_env(), entry_id, rest))
    except XfcError as e:
        sys.exit(f"xfc: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":  # pragma: no cover
    main()
