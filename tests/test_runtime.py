"""Runtime components: uv, the Python runtime and the Windows stub
(xfc-docs design/distribution.md, P5–P7)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest
from fixture_server import Server
from test_launch import LaunchEnv, version_in
from test_manager import _hold_instance
from xfc_core.lock import FileLock
from xfc_core.root import Root

from xfc_manager import envs, launchfile, runtime
from xfc_manager.state import InstalledState

POSIX = os.name == "posix"
LINUX = "x86_64-unknown-linux-gnu"
WIN = "x86_64-pc-windows-msvc"
BASE_PYTHON = Path(getattr(sys, "_base_executable", sys.executable)).resolve()


def test_target_triple() -> None:
    assert runtime.target_triple("linux", "x86_64") == LINUX
    assert runtime.target_triple("linux", "aarch64") == "aarch64-unknown-linux-gnu"
    assert runtime.target_triple("darwin", "arm64") == "aarch64-apple-darwin"
    assert runtime.target_triple("win32", "AMD64") == WIN
    assert runtime.target_triple("win32", "ARM64") == "aarch64-pc-windows-msvc"


# ---- planning -------------------------------------------------------------------------------


class FakeUv:
    exe = Path("uv")

    def __init__(self, pythons: list[str]) -> None:
        self.pythons = pythons

    def run(self, *args: str, **kw: Any) -> str:
        assert args[:2] == ("python", "list")
        rows = [
            {"implementation": "cpython", "variant": "default", "libc": "gnu", "version": v}
            for v in self.pythons
        ]
        rows.append({"implementation": "cpython", "variant": "freethreaded", "version": "3.13.99"})
        rows.append({"implementation": "pypy", "variant": "default", "version": "3.13.98"})
        return "warning: ignore me\n" + json.dumps(rows)


def _asset(name: str) -> dict[str, Any]:
    return {"url": f"https://example.invalid/{name}", "size": 1, "sha256": "ab"}


RUNTIME = {
    "uv": {
        "version": "0.20.0",
        "assets": {f"uv-{LINUX}.tar.gz": _asset("u"), f"uv-{WIN}.zip": _asset("w")},
    },
    "python": {"minor": "3.13"},
    "stub": {
        "version": "0.2.0",
        "repo": "XFileConverter/xfc-launcher-stub",
        "assets": {f"xfc-launcher-{WIN}.exe": _asset("c"), f"xfc-launcherw-{WIN}.exe": _asset("g")},
    },
}


def test_plan(root: Root, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "uv_version", lambda exe: "0.13.0")
    st = InstalledState(runtime="3.13.5")
    uv = FakeUv(["3.13.5", "3.13.9", "3.13.10", "3.14.1", "3.13.11rc1"])
    changes = {c.id: c for c in runtime.plan(root, st, RUNTIME, uv, target=LINUX)}
    assert sorted(changes) == ["runtime.python", "runtime.uv"]  # no stub on Linux
    assert (changes["runtime.uv"].current, changes["runtime.uv"].version) == ("0.13.0", "0.20.0")
    assert list(changes["runtime.uv"].assets) == [f"uv-{LINUX}.tar.gz"]
    assert changes["runtime.python"].version == "3.13.10"  # by version, stable, same minor

    win = {c.id: c for c in runtime.plan(root, st, RUNTIME, uv, target=WIN)}
    assert sorted(win["runtime.stub"].assets) == [
        f"xfc-launcher-{WIN}.exe",
        f"xfc-launcherw-{WIN}.exe",
    ]
    assert list(win["runtime.uv"].assets) == [f"uv-{WIN}.zip"]

    st.uv, st.stub, st.runtime = "0.21.0", "0.2.0", "3.13.10"  # newer or equal: nothing
    assert runtime.plan(root, st, RUNTIME, uv, target=WIN) == []
    st.uv, st.runtime_staged = None, {"uv": "0.20.0"}  # already staged
    assert runtime.plan(root, st, RUNTIME, uv, target=LINUX) == []
    assert runtime.plan(root, InstalledState(), None, uv) == []  # no runtime section
    only = runtime.plan(
        root, InstalledState(runtime="3.13.5"), RUNTIME, uv, ["runtime.python"], LINUX
    )
    assert [c.id for c in only] == ["runtime.python"]
    dev = runtime.plan(root, InstalledState(), RUNTIME, uv, ["runtime.python"], LINUX)
    assert dev == []  # a dev root without a runtime: no Python updates


# ---- end to end -----------------------------------------------------------------------------


def _tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _serve(server: Server, name: str, data: bytes, bad: bool = False) -> dict[str, Any]:
    server.add(f"/rt/{name}", data, etag=False)
    sha = "0" * 64 if bad else hashlib.sha256(data).hexdigest()
    return {"url": f"{server.url}/rt/{name}", "size": len(data), "sha256": sha}


@pytest.fixture
def env(server: Server, root: Root) -> LaunchEnv:
    return LaunchEnv(server, root)


def _fake_uv_versions(monkeypatch: pytest.MonkeyPatch, current: str = "0.13.0") -> None:
    def fake(exe: Path) -> str:
        name = Path(exe).name
        if name.endswith(".staged"):
            return name.removeprefix("uv-").removesuffix(".staged")
        return current

    monkeypatch.setattr(runtime, "uv_version", fake)


@pytest.mark.skipif(not POSIX, reason="the swapped-in uv is a shell script")
def test_uv_update(env: LaunchEnv, server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_uv_versions(monkeypatch)
    real_uv = shutil.which("uv")
    assert real_uv
    wrapper = f'#!/bin/sh\nexec "{real_uv}" "$@"\n'.encode()
    archive = _tar_gz({f"uv-{runtime.target_triple()}/uv": wrapper, "uv-x/uvx": b"x"})
    name = f"uv-{runtime.target_triple()}.tar.gz"
    env.reg.runtime = {
        "uv": {"version": "0.99.0", "assets": {name: _serve(server, name, archive, bad=True)}},
        "python": {"minor": "3.13"},
    }
    env.reg.serve()
    m = env.manager()
    assert [(u.id, str(u.current), str(u.target), u.live_ok) for u in m.check_updates()] == [
        ("runtime.uv", "0.13.0", "0.99.0", True)
    ]
    _, staged, _ = m.update(["runtime.uv"])
    assert "checksum" in staged.failed["runtime.uv"] and not (env.root.runtime_dir / "uv").exists()

    env.reg.runtime["uv"]["assets"][name] = _serve(server, name, archive)
    env.reg.serve()
    m = env.manager()
    plan, staged, activated = m.update(["runtime.uv"])
    assert staged.staged == ["runtime.uv@0.99.0"] and activated.activated == ["runtime.uv@0.99.0"]
    assert (env.root.runtime_dir / "uv").read_bytes() == wrapper
    st = env.state()
    assert st.uv == "0.99.0" and st.runtime_staged == {}
    assert list(env.root.runtime_dir.glob("*.staged")) == []
    assert env.manager().plan_runtime() == []  # up to date
    assert env.manager().uv.run("--version", what="t").startswith("uv ")  # the new uv works


def _fake_runtime(root: Root, version: str) -> Path:
    exe = root.runtime_dir_for(version) / "bin" / "python3"
    exe.parent.mkdir(parents=True)
    exe.symlink_to(BASE_PYTHON)
    return exe


@pytest.mark.skipif(not POSIX, reason="fake runtimes are symlinks to the test's Python")
def test_python_update_gc_and_next_start(env: LaunchEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_runtime(env.root, "3.13.1")
    st = env.state()
    st.runtime = "3.13.1"
    st.save(env.root)
    assert "runtime/python-3.13.1/bin/python3" in env.root.launch_file.read_text()
    env.reg.runtime = {"python": {"minor": "3.13"}}
    env.reg.serve()
    monkeypatch.setattr(runtime, "newest_python", lambda uv, minor: "3.13.50")
    monkeypatch.setattr(
        envs.Uv, "install_runtime", lambda self, v: _fake_runtime(env.root, v) and v
    )

    holder = _hold_instance(env.root)  # another instance: Python waits for the next start
    try:
        _, staged, activated = env.manager().update(["runtime.python"])
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=30)
    assert staged.staged == ["runtime.python@3.13.50"]
    assert "instance" in activated.deferred["runtime.python"]
    assert env.state().runtime == "3.13.1"

    # the next start switches the pointer and starts the launcher again with the new Python
    proc = env.launch("record")
    assert proc.returncode == 0, proc.stderr
    st = env.state()
    assert st.runtime == "3.13.50" and st.runtime_staged == {}
    assert "runtime/python-3.13.50/bin/python3" in env.root.launch_file.read_text()
    assert "starting the launcher again" in (env.root.logs_dir / "launcher.log").read_text()
    assert version_in(env.runs()[0]["core"], "core") == "0.3.0"
    # the launcher that switched ran on the old runtime, so its gc kept it (and the launcher
    # it started again skips the start-up work); the next start finds it unused
    assert env.root.runtime_dir_for("3.13.1").exists()
    assert env.launch("record").returncode == 0
    assert not env.root.runtime_dir_for("3.13.1").exists()
    assert "removed runtime/python-3.13.1" in (env.root.logs_dir / "launcher.log").read_text()


@pytest.mark.skipif(not POSIX, reason="fake runtimes are symlinks to the test's Python")
def test_start_removes_a_runtime_left_by_update(env: LaunchEnv) -> None:
    """`xfc modules update` switched Python while it ran on the old one, so its own gc kept the
    old runtime; the next start, with nothing else running, removes it."""
    _fake_runtime(env.root, "3.13.1")
    _fake_runtime(env.root, "3.13.2")
    st = env.state()
    st.runtime = "3.13.2"
    st.save(env.root)
    holder = _hold_instance(env.root)
    try:
        assert env.launch("record").returncode == 0
        assert env.root.runtime_dir_for("3.13.1").is_dir()  # another instance runs: kept
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=30)
    assert env.launch("record").returncode == 0
    assert not env.root.runtime_dir_for("3.13.1").exists()
    assert env.root.runtime_dir_for("3.13.2").is_dir()


@pytest.mark.skipif(not POSIX, reason="fake runtimes are symlinks to the test's Python")
def test_gc_keeps_a_runtime_in_use(env: LaunchEnv) -> None:
    _fake_runtime(env.root, "3.13.1")
    _fake_runtime(env.root, "3.13.2")
    st = env.state()
    st.runtime = "3.13.2"
    st.save(env.root)
    env.root.instances_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "schema": 1,
        "pid": 1,
        "module": "entry.old",
        "token": "1-abc",
        "python": "runtime/python-3.13.1/bin/python3",
        "snapshot": {"schema": 1, "modules": {}},
    }
    (env.root.instances_dir / "1-abc.instance.json").write_text(json.dumps(data))
    with FileLock(env.root.instances_dir / "1-abc.instance.lock"):
        env.manager().gc(prune_uv_cache=False)
        assert env.root.runtime_dir_for("3.13.1").is_dir()  # still running there
    removed = env.manager().gc(prune_uv_cache=False)
    assert "runtime/python-3.13.1" in removed
    assert env.root.runtime_dir_for("3.13.2").is_dir()


def test_stub_update(env: LaunchEnv, server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "WINDOWS", True)

    def publish(version: str, console: bytes, windowed: bytes) -> None:
        assets = {
            f"xfc-launcher-{WIN}.exe": _serve(server, f"c{version}.exe", console),
            f"xfc-launcherw-{WIN}.exe": _serve(server, f"w{version}.exe", windowed),
        }
        env.reg.runtime = {
            "python": {"minor": "3.13"},
            "stub": {
                "version": version,
                "repo": "XFileConverter/xfc-launcher-stub",
                "assets": assets,
            },
        }
        env.reg.serve()

    def manager():  # type: ignore[no-untyped-def]
        m = env.manager()
        m.target = WIN
        return m

    publish("0.1.0", b"console 1", b"windowed 1")
    _, staged, activated = manager().update(["runtime.stub"])
    assert activated.activated == ["runtime.stub@0.1.0"], staged.failed
    assert (env.root.runtime_dir / "xfc-launcher.exe").read_bytes() == b"console 1"
    assert (env.root.runtime_dir / "xfc-launcherw.exe").read_bytes() == b"windowed 1"
    assert (env.root.path / "xfc-demo.exe").read_bytes() == b"console 1"  # entry isn't windowed
    assert env.state().stub == "0.1.0"

    # the running xfc-demo.exe can't be overwritten on Windows, only renamed
    real_replace = os.replace

    def replace(src: Any, dst: Any) -> None:
        if Path(dst).name == "xfc-demo.exe" and Path(src).name.endswith(".tmp"):
            if Path(dst).exists() and not Path(dst).with_name("xfc-demo.exe.old").exists():
                raise PermissionError("in use")
        real_replace(src, dst)

    monkeypatch.setattr(runtime.os, "replace", replace)
    publish("0.2.0", b"console 2", b"windowed 2")
    manager().update(["runtime.stub"])
    assert (env.root.path / "xfc-demo.exe").read_bytes() == b"console 2"
    assert (env.root.path / "xfc-demo.exe.old").read_bytes() == b"console 1"
    removed = env.manager().gc(prune_uv_cache=False)
    assert "xfc-demo.exe.old" in removed


def test_pointer_lists_entry_launchers(env: LaunchEnv) -> None:
    lines = env.root.launch_file.read_text().splitlines()
    assert lines[4:] == ["entry xfc-demo entry.demo"]
    paths = launchfile.read_pointer(env.root)
    assert paths[1].name == "src" and "core" in str(paths[1])


def test_repair_drops_vanished_staged_runtime(env: LaunchEnv) -> None:
    st = env.state()
    st.runtime_staged = {"uv": "0.99.0", "python": "3.13.77"}
    st.save(env.root)
    actions = env.manager().repair()
    assert sorted(a.split("@")[0] for a in actions if "staged runtime" in a) == [
        "dropped the unfinished staged runtime.python",
        "dropped the unfinished staged runtime.uv",
    ]
    assert env.state().runtime_staged == {}


@pytest.mark.skipif(not POSIX, reason="fake runtimes are symlinks to the test's Python")
def test_python_probe_timeout_fails_the_stage(
    env: LaunchEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    _fake_runtime(env.root, "3.13.1")
    st = env.state()
    st.runtime = "3.13.1"
    st.save(env.root)
    env.reg.runtime = {"python": {"minor": "3.13"}}
    env.reg.serve()
    monkeypatch.setattr(runtime, "newest_python", lambda uv, minor: "3.13.50")
    monkeypatch.setattr(
        envs.Uv, "install_runtime", lambda self, v: _fake_runtime(env.root, v) and v
    )
    real_run = subprocess.run

    def run(cmd, *a, **kw):  # type: ignore[no-untyped-def]
        if any("import ssl" in str(c) for c in cmd):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 0))
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    _, staged, activated = env.manager().update(["runtime.python"])
    assert "no answer" in staged.failed["runtime.python"]
    assert env.state().runtime_staged == {}


def test_failed_swap_keeps_the_staged_record(
    root: Root, monkeypatch: pytest.MonkeyPatch
) -> None:
    st = InstalledState(runtime_staged={"uv": "0.99.0"})
    root.runtime_dir.mkdir(parents=True, exist_ok=True)
    runtime.staged_file(root, "uv", "0.99.0").write_bytes(b"uv")

    def swap(staged: Path, dest: Path) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr(runtime, "_swap", swap)
    with pytest.raises(PermissionError):
        runtime.activate(root, st, "uv")
    assert st.runtime_staged == {"uv": "0.99.0"} and st.uv is None
    assert runtime.staged_file(root, "uv", "0.99.0").exists()
    monkeypatch.undo()
    assert runtime.activate(root, st, "uv") == "0.99.0"
    assert st.runtime_staged == {} and st.uv == "0.99.0"
