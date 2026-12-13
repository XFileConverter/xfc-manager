"""The root launcher (DESIGN-launcher.md): pointer file, launcher scripts, activation at start,
re-exec, restart, crash hints, launcher commands, relocation.

The root is filled from a fake registry with the *real* core and manager code (published under
test versions), and a demo entry point that records each run in ``runs.jsonl``. Everything is
started through the generated launcher script, like a user would.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
import xfc_core
from builders import FakeRegistry
from fixture_server import Server
from test_manager import _hold_instance
from xfc_core.root import Root

import xfc_manager
from xfc_manager import launchfile
from xfc_manager.http import Http
from xfc_manager.manager import Manager
from xfc_manager.state import InstalledState

WINDOWS = os.name == "nt"
CORE_PKG = Path(xfc_core.__file__).resolve().parent
MANAGER_PKG = Path(xfc_manager.__file__).resolve().parent

DEMO = """
import json, os, sys, time
from pathlib import Path


def _root():
    return Path(os.environ["XFC_ROOT"])


def record(argv, **extra):
    import xfc_core, xfc_manager
    from xfc_manager import resume_state
    data = {
        "argv": argv, "entry": __file__, "core": xfc_core.__file__,
        "manager": xfc_manager.__file__, "resume": resume_state(),
        "launcher": os.environ.get("XFC_LAUNCHER"), "utf8": sys.flags.utf8_mode, **extra,
    }
    with open(_root() / "runs.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(data) + "\\n")


def _manager():
    from xfc_core.root import Root
    from xfc_manager import Manager
    return Manager(Root(_root()))


def run(argv):
    from xfc_manager import restart
    action = argv[0] if argv else "record"
    if action == "record":
        record(argv)
        print("recorded \u2192 runs.jsonl")  # not ASCII: stdout is a pipe in the tests
        return 0
    if action == "restart":
        record(argv)
        restart(["record", "after"], resume_state={"n": 1})
    if action == "stage-restart":
        record(argv)
        m = _manager()
        m.stage(m.plan_update(["entry.demo"]))
        restart(["record", "after"], resume_state={"n": 1})
    if action == "restart-forever":
        record(argv)
        restart()
    if action == "exit75":
        record(argv)
        return 75
    if action == "crash":
        raise RuntimeError("demo crash")
    if action == "update":
        m = _manager()
        m.stage(m.plan_update())
        result = m.activate()
        record(argv, activated=result.activated, deferred=result.deferred)
        return 0
    if action == "wait":
        record(argv)
        flag = _root() / argv[1]
        while not flag.exists():
            time.sleep(0.05)
        return 0
    return 2
"""


def package_files(d: Path) -> dict[str, str]:
    return {
        p.relative_to(d).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(d.rglob("*.py"))
        if "__pycache__" not in p.parts
    }


class LaunchEnv:
    def __init__(self, server: Server, root: Root) -> None:
        self.root = root
        self.reg = FakeRegistry(server)
        self.reg.serve()
        root.config_dir.mkdir(parents=True, exist_ok=True)
        root.config_file("xfc.manager").write_text(
            f"schema-version = 1\nofficial_index = {json.dumps(self.reg.index_url)}\n"
        )
        self.publish_core("0.3.0")
        self.publish_manager("0.2.0")
        self.publish_entry("1.0.0")
        self.manager().install(["xfc.core", "xfc.manager", "entry.demo"])

    def publish_core(self, version: str) -> None:
        self.reg.publish("xfc.core", version, files=package_files(CORE_PKG))

    def publish_manager(self, version: str) -> None:
        self.reg.publish(
            "xfc.manager",
            version,
            files=package_files(MANAGER_PKG),
            requires={"xfc.core": ">=0.3,<1"},
        )

    def publish_entry(self, version: str) -> None:
        self.reg.publish(
            "entry.demo", version, files={"main.py": DEMO}, requires={"xfc.manager": ">=0"}
        )

    def manager(self) -> Manager:
        return Manager(self.root, http=Http(self.root.index_cache_dir, retries=0, backoff=0))

    def stage(self, *ids: str) -> None:
        m = self.manager()
        staged = m.stage(m.plan_update(list(ids) or None))
        assert not staged.failed, staged.failed

    def state(self) -> InstalledState:
        return InstalledState.load(self.root)

    def active(self, mid: str) -> str:
        rec = self.state().modules[mid].active
        assert rec is not None
        return rec.version

    def launch(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return launch(self.root, *args, timeout=timeout)

    def runs(self) -> list[dict]:
        f = self.root.path / "runs.jsonl"
        if not f.exists():
            return []
        return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("XFC_")}


def launcher_cmd(root: Root, *args: str) -> list[str]:
    if WINDOWS:
        return ["cmd", "/c", str(root.path / "xfc-demo.cmd"), *args]
    return [str(root.path / "xfc-demo"), *args]


def launch(root: Root, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        launcher_cmd(root, *args),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )


def version_in(path: str, name: str) -> str:
    """``…/modules/xfc/core/0.3.1/src/xfc_core/__init__.py`` → ``0.3.1`` for ``core``."""
    parts = Path(path).parts
    return parts[parts.index(name) + 1]


@pytest.fixture
def env(server: Server, root: Root) -> LaunchEnv:
    return LaunchEnv(server, root)


# ---- pointer file and launcher scripts ----------------------------------------------------


def test_pointer_and_fixed_launchers(env: LaunchEnv) -> None:
    lines = env.root.launch_file.read_text(encoding="utf-8").splitlines()
    assert lines[0] == launchfile.HEADER
    assert lines[2:4] == ["modules/xfc/core/0.3.0/src", "modules/xfc/manager/0.2.0/src"]
    assert lines[4:] == ["entry xfc-demo entry.demo"]  # for the Windows stub (P5)
    assert Path(lines[1]).exists()  # no runtime in a test root: the base interpreter
    sh = (env.root.path / "xfc-demo").read_text()
    cmd = (env.root.path / "xfc-demo.cmd").read_bytes()
    assert "0.3.0" not in sh and b"0.3.0" not in cmd  # no versions in the launcher files
    assert os.access(env.root.path / "xfc-demo", os.X_OK) or WINDOWS
    assert cmd.endswith(b"-- entry.demo %* & call exit /b %%ERRORLEVEL%%\r\n")

    proc = env.launch("record", "a b", "c")
    assert proc.returncode == 0, proc.stderr
    (run,) = env.runs()
    assert run["argv"] == ["record", "a b", "c"]
    assert version_in(run["core"], "core") == "0.3.0"
    assert run["launcher"]  # the entry point knows its launcher's token
    assert run["utf8"] == 1  # UTF-8 mode, so printing "\u2192" to a pipe works on Windows too
    assert "recorded" in proc.stdout
    assert list(env.root.instances_dir.glob("*.json")) == []  # both unregistered


def test_pointer_follows_the_state(env: LaunchEnv) -> None:
    env.publish_core("0.3.1")
    env.stage("xfc.core")
    assert "0.3.0" in env.root.launch_file.read_text()  # staged isn't active
    env.manager().activate()
    assert "modules/xfc/core/0.3.1/src" in env.root.launch_file.read_text()
    env.manager().rollback("xfc.core")
    assert "modules/xfc/core/0.3.0/src" in env.root.launch_file.read_text()


def test_cmd_paths_quoted_outside_blocks() -> None:
    """A root like ``C:\\Program Files (x86)\\xfc`` or ``C:\\a&b``: every path expansion is
    quoted and outside a ``( )`` block (an unquoted ``)`` there ends the block early)."""
    text = launchfile.cmd_text("entry.demo")
    found = 0
    for line in text.split("\r\n"):
        quoted, depth, i = False, 0, 0
        while i < len(line):
            c = line[i]
            if c == '"':
                quoted = not quoted
            elif not quoted and c == "(":
                depth += 1
            elif not quoted and c == ")":
                depth -= 1
            elif c == "%" and re.match(r"%(~dp0|XFC_\w+)", line[i:]):
                found += 1
                assert quoted and depth == 0, f"unquoted or in a block: {line!r}"
                i = line.index("%", i + 1) if line[i + 1] != "~" else i + 4
            i += 1
        assert not quoted and depth == 0, line
    assert found >= 15
    # the exit after Python stays on its line (cmd.exe re-reads the file by offset)
    assert text.endswith("-- entry.demo %* & call exit /b %%ERRORLEVEL%%\r\n")


PHASE2_CMD = (
    "@echo off\r\n"
    "rem XFileConverter launcher for entry.demo (generated; rewritten on updates)\r\n"
    "setlocal\r\n"
    'set "XFC_ROOT=%~dp0"\r\n'
    'set "XFC_ROOT=%XFC_ROOT:~0,-1%"\r\n'
    f'"%XFC_ROOT%\\runtime\\python-3.13.18\\python.exe" -I -c "{launchfile.LAUNCH_SHIM}" '
    '"%XFC_ROOT%\\modules\\xfc\\core\\0.2.0\\src" "%XFC_ROOT%\\modules\\xfc\\manager\\0.1.0\\src" '
    "-- entry.demo %*\r\n"
    "exit /b %ERRORLEVEL%\r\n"
)


def test_migrating_a_running_phase2_cmd(env: LaunchEnv) -> None:
    cmd = env.root.path / "xfc-demo.cmd"
    cmd.write_text(PHASE2_CMD, encoding="utf-8", newline="")
    old = PHASE2_CMD.encode()
    assert launchfile.write_launchers(env.root) == [cmd]
    new = cmd.read_bytes()
    resume = launchfile.resume_offset(old)
    assert resume is not None and old[resume:].startswith(b"exit /b %ERRORLEVEL%")
    # a cmd.exe still running the old file goes on reading here and exits
    assert new[resume:].startswith(b"exit /b %ERRORLEVEL%\r\n")
    assert new.endswith(launchfile.cmd_text("entry.demo").encode().split(b"\r\n:xfc\r\n", 1)[1])
    assert launchfile.write_launchers(env.root) == []  # padded, but not rewritten again


@pytest.mark.skipif(not WINDOWS, reason="cmd.exe")
def test_windows_update_while_phase2_cmd_runs(env: LaunchEnv) -> None:
    """The phase-2 launcher of a root is replaced while it runs (L2, L10)."""
    py, core, mgr = launchfile.read_pointer(env.root)
    old = (
        PHASE2_CMD.replace("runtime\\python-3.13.18\\python.exe", str(py))
        .replace("%XFC_ROOT%\\" + str(py), str(py))
        .replace("modules\\xfc\\core\\0.2.0\\src", "modules\\xfc\\core\\0.3.0\\src")
        .replace("modules\\xfc\\manager\\0.1.0\\src", "modules\\xfc\\manager\\0.2.0\\src")
    )
    (env.root.path / "xfc-demo.cmd").write_text(old, encoding="utf-8", newline="")
    env.publish_core("0.3.1")
    env.publish_manager("0.2.1")
    env.publish_entry("1.1.0")
    proc = env.launch("update")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "not recognized" not in proc.stderr
    assert env.active("xfc.core") == "0.3.1" and env.active("entry.demo") == "1.1.0"
    assert b":xfc\r\n" in (env.root.path / "xfc-demo.cmd").read_bytes()


# ---- activation at start and re-exec ------------------------------------------------------


def test_staged_entry_is_activated_at_the_next_start(env: LaunchEnv) -> None:
    env.publish_entry("1.1.0")
    env.stage("entry.demo")
    assert env.active("entry.demo") == "1.0.0"
    proc = env.launch("record")
    assert proc.returncode == 0, proc.stderr
    assert version_in(env.runs()[0]["entry"], "demo") == "1.1.0"
    st = env.state().modules["entry.demo"]
    assert st.active.version == "1.1.0" and st.active.activated_at and st.staged is None
    assert "activated entry.demo@1.1.0" in (env.root.logs_dir / "launcher.log").read_text()


def test_core_and_manager_update_reexecs_the_launcher(env: LaunchEnv) -> None:
    env.publish_core("0.3.1")
    env.publish_manager("0.2.1")
    env.stage("xfc.core", "xfc.manager")
    proc = env.launch("record")
    assert proc.returncode == 0, proc.stderr
    (run,) = env.runs()
    assert version_in(run["core"], "core") == "0.3.1"
    assert version_in(run["manager"], "manager") == "0.2.1"
    log = (env.root.logs_dir / "launcher.log").read_text()
    assert "starting the launcher again" in log
    # the old versions are kept as "previous"; nothing older is left over
    assert env.root.module_dir("xfc.core", "0.3.0").is_dir()


def test_other_instance_defers_activation(env: LaunchEnv) -> None:
    env.publish_entry("1.1.0")
    env.stage("entry.demo")
    holder = _hold_instance(env.root)
    try:
        proc = env.launch("record")
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert version_in(env.runs()[0]["entry"], "demo") == "1.0.0"
    assert env.state().modules["entry.demo"].staged.version == "1.1.0"
    assert "other instance" in (env.root.logs_dir / "launcher.log").read_text()


def test_update_from_inside_under_its_own_launcher(env: LaunchEnv) -> None:
    """The entry's own launcher isn't "another instance" (L3)."""
    env.publish_core("0.3.1")
    env.publish_entry("1.1.0")
    proc = env.launch("update")
    assert proc.returncode == 0, proc.stderr
    (run,) = env.runs()
    assert sorted(run["activated"]) == ["entry.demo@1.1.0", "xfc.core@0.3.1"]
    assert run["deferred"] == {}


def test_two_launchers_in_a_row_both_run(env: LaunchEnv) -> None:
    """A long-running launcher keeps an update staged for a second one, which still runs."""
    first = subprocess.Popen(
        launcher_cmd(env.root, "wait", "go"),
        env=_clean_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not env.runs() and time.monotonic() < deadline:
            time.sleep(0.05)
        env.publish_entry("1.1.0")
        env.stage("entry.demo")
        second = env.launch("record")
        assert second.returncode == 0, second.stderr
    finally:
        (env.root.path / "go").write_text("")
        first.communicate(timeout=30)
    assert first.returncode == 0
    assert [version_in(r["entry"], "demo") for r in env.runs()] == ["1.0.0", "1.0.0"]
    assert env.launch("record").returncode == 0
    assert version_in(env.runs()[-1]["entry"], "demo") == "1.1.0"


# ---- restart --------------------------------------------------------------------------------


def test_restart_runs_the_new_version_with_resume_state(env: LaunchEnv) -> None:
    env.publish_entry("1.1.0")
    proc = env.launch("stage-restart")
    assert proc.returncode == 0, proc.stderr
    first, second = env.runs()
    assert version_in(first["entry"], "demo") == "1.0.0"
    assert version_in(second["entry"], "demo") == "1.1.0"
    assert second["argv"] == ["record", "after"] and second["resume"] == {"n": 1}
    assert first["resume"] is None
    assert list(env.root.restart_dir.iterdir()) == []  # request and resume file removed


def test_bare_exit_75_is_not_a_restart(env: LaunchEnv) -> None:
    proc = env.launch("exit75")
    assert proc.returncode == 75
    assert len(env.runs()) == 1


def test_restart_loop_stops(env: LaunchEnv) -> None:
    proc = env.launch("restart-forever")
    assert proc.returncode == 1
    assert "stopping" in proc.stderr
    assert len(env.runs()) == 6  # the first run and 5 restarts


# ---- crashes and launcher commands --------------------------------------------------------


def test_crash_without_a_recent_update_has_no_hint(env: LaunchEnv) -> None:
    proc = env.launch("crash")
    assert proc.returncode == 70
    assert "RuntimeError: demo crash" in proc.stderr
    assert "soon after an update" not in proc.stderr


def test_crash_after_update_offers_rollback(env: LaunchEnv) -> None:
    env.publish_entry("1.1.0")
    env.manager().update(["entry.demo"])
    proc = env.launch("crash")
    assert proc.returncode == 70
    assert "crashed soon after an update (entry.demo 1.1.0)" in proc.stderr
    assert "--xfc-launcher rollback entry.demo" in proc.stderr
    proc = env.launch("--xfc-launcher", "rollback", "entry.demo")
    assert proc.returncode == 0, proc.stderr
    assert env.active("entry.demo") == "1.0.0"
    assert env.state().modules["entry.demo"].pinned == "1.0.0"
    proc = env.launch("crash")  # rolled back: no new update to blame
    assert proc.returncode == 70 and "soon after an update" not in proc.stderr


def test_launcher_commands(env: LaunchEnv) -> None:
    env.publish_entry("1.1.0")
    env.stage("entry.demo")
    proc = env.launch("--xfc-launcher", "status")
    assert proc.returncode == 0, proc.stderr
    assert "entry.demo" in proc.stdout and "staged 1.1.0" in proc.stdout
    proc = env.launch("--xfc-launcher", "activate")
    assert "activated entry.demo@1.1.0" in proc.stdout
    good = env.root.launch_file.read_text()
    env.root.launch_file.write_text("# edited by hand\n" + good.split("\n", 1)[1])
    proc = env.launch("--xfc-launcher", "repair")
    assert proc.returncode == 0, proc.stderr
    assert "launch.ptr" in proc.stdout and env.root.launch_file.read_text() == good
    assert env.launch("--xfc-launcher", "nonsense").returncode == 2
    assert env.runs() == []  # the entry point never ran


def test_missing_pointer_is_reported_and_repaired(env: LaunchEnv) -> None:
    good = env.root.launch_file.read_text()
    env.root.launch_file.unlink()
    proc = env.launch("record")
    assert proc.returncode == 1 and "launch.ptr" in proc.stderr
    from xfc_manager.__main__ import main as manager_main

    assert manager_main(["repair", str(env.root.path)]) == 0
    assert env.root.launch_file.read_text() == good
    assert env.launch("record").returncode == 0


# ---- relocation -----------------------------------------------------------------------------


def test_moved_root_still_runs(env: LaunchEnv, tmp_path: Path) -> None:
    new = Root(tmp_path / "moved here")
    shutil.move(env.root.path, new.path)
    proc = launch(new, "record")
    assert proc.returncode == 0, proc.stderr
    assert InstalledState.load(new).last_root == str(new.path)
    assert "the root moved" in (new.logs_dir / "launcher.log").read_text()


# ---- speed ----------------------------------------------------------------------------------


def test_fast_path_imports_little(env: LaunchEnv) -> None:
    py, core, mgr = launchfile.read_pointer(env.root)
    code = textwrap.dedent(
        f"""
        import sys, traceback
        sys.path[0:0] = [{str(core)!r}, {str(mgr)!r}]

        class Trace:  # who imports a heavy module (printed on failure)
            def find_spec(self, name, path=None, target=None):
                if name in ("xfc_core.manifest", "xfc_manager.manager"):
                    traceback.print_stack(file=sys.stderr)
                return None

        sys.meta_path.insert(0, Trace())
        from xfc_core.root import Root
        from xfc_manager.launch import Launcher
        assert Launcher(Root({str(env.root.path)!r}), "entry.demo").prepare() is False
        heavy = [m for m in ("xfc_manager.manager", "xfc_manager.resolver", "xfc_core.manifest")
                 if m in sys.modules]
        print(heavy)
        """
    )
    out = subprocess.run([str(py), "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]", out.stderr


def test_launcher_overhead(env: LaunchEnv) -> None:
    from xfc_manager.launch import entry_command

    direct = entry_command(env.root, "entry.demo", ["record"])
    denv = {**_clean_env(), "XFC_ROOT": str(env.root.path)}

    def best(cmd: list[str], e: dict[str, str]) -> float:
        times = []
        for _ in range(5):
            t = time.perf_counter()
            assert subprocess.run(cmd, env=e, capture_output=True).returncode == 0
            times.append(time.perf_counter() - t)
        return min(times)

    overhead = best(launcher_cmd(env.root, "record"), _clean_env()) - best(direct, denv)
    print(f"launcher overhead: {overhead * 1000:.0f} ms")
    assert overhead < 0.5  # the target is 50 ms; CI machines vary a lot


def test_reexec_keeps_python_interpreter(env: LaunchEnv) -> None:
    """The pointer's interpreter is what the launcher and the entry run with."""
    py, _, _ = launchfile.read_pointer(env.root)
    assert Path(py).resolve() == Path(getattr(sys, "_base_executable", sys.executable)).resolve()
