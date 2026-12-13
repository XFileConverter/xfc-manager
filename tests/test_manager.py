from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import xfc_core
from builders import FakeGitHub, FakeRegistry, pyproject, serve_wheel
from fixture_server import Server
from xfc_core import tomlw
from xfc_core.root import Root
from xfc_core.state import Snapshot

from xfc_manager import fetch
from xfc_manager.errors import IntegrityError, ManagerError, ResolveError
from xfc_manager.http import Http
from xfc_manager.manager import Manager, parse_spec
from xfc_manager.sources import ModuleSource
from xfc_manager.state import InstalledState

needs_uv = pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on the PATH")
CORE_SRC = Path(xfc_core.__file__).resolve().parent.parent
PYTHON = getattr(sys, "_base_executable", sys.executable)


def make_core_checkout(tmp_path: Path) -> Path:
    """A linkable xfc.core module dir holding a copy of the running core."""
    d = tmp_path / "xfc-core"
    shutil.copytree(Path(xfc_core.__file__).parent, d / "src" / "xfc_core")
    data = pyproject("xfc.core", xfc_core.__version__)
    (d / "pyproject.toml").write_text(tomlw.dumps(data))
    return d


class Env:
    def __init__(self, server: Server, root: Root, tmp_path: Path) -> None:
        self.server, self.root, self.tmp = server, root, tmp_path
        self.reg = FakeRegistry(server)
        self.reg.serve()
        self.gh = FakeGitHub(server)
        root.config_dir.mkdir(parents=True, exist_ok=True)
        root.config_file("xfc.manager").write_text(
            f"schema-version = 1\nofficial_index = {json.dumps(self.reg.index_url)}\n"
        )
        self.manager().link(make_core_checkout(tmp_path))

    def manager(self) -> Manager:
        http = Http(self.root.index_cache_dir, retries=0, backoff=0)
        return Manager(self.root, http=http, github_api=self.gh.api)

    def state(self) -> InstalledState:
        return InstalledState.load(self.root)

    def active(self) -> dict[str, str]:
        return {k: v.version for k, v in self.state().active().items() if k != "xfc.core"}


@pytest.fixture
def env(server: Server, root: Root, tmp_path: Path) -> Env:
    return Env(server, root, tmp_path)


def test_parse_spec() -> None:
    assert parse_spec("conv.a") == ("conv.a", None)
    assert str(parse_spec("conv.a@1.2.0")[1]) == "==1.2.0"
    assert str(parse_spec("conv.a>=1,<2")[1]) == ">=1,<2"
    for bad in ("conva", "conv.a@x", "conv.a>>1"):
        with pytest.raises(ResolveError):
            parse_spec(bad)


def test_install_with_dependency(env: Env) -> None:
    env.reg.publish("fmt.raster", "1.0.0")
    env.reg.publish("conv.a", "1.0.0", requires={"fmt.raster": ">=1"})
    plan, staged, activated = env.manager().install(["conv.a"])
    assert [c.id for c in plan.changes] == ["fmt.raster", "conv.a"]
    assert staged.staged == ["fmt.raster@1.0.0", "conv.a@1.0.0"] and not staged.failed
    assert sorted(activated.activated) == ["conv.a@1.0.0", "fmt.raster@1.0.0"]
    st = env.state()
    assert st.modules["conv.a"].requested and not st.modules["fmt.raster"].requested
    rec = st.modules["conv.a"].active
    assert rec.source == "registry:official" and rec.sha256 and rec.tag == "v1.0.0"
    d = env.root.module_dir("conv.a", "1.0.0")
    assert d.is_dir() and not fetch.is_incomplete(d)
    # core reads the same file and finds the module
    assert Snapshot.from_installed(env.root).get("conv.a").dir == d
    assert env.manager().verify() == []


@needs_uv
def test_install_builds_venv(env: Env) -> None:
    lock = serve_wheel(env.server, "xfcdemo", "1.0.0")
    env.reg.publish(
        "conv.a",
        "1.0.0",
        dependencies=["xfcdemo==1.0.0"],
        pylock=lock,
        files={
            "plugin.py": "import xfcdemo\n"
            + textwrap.dedent(
                """
            from xfc_core.converter import Converter, Result
            class Plugin(Converter):
                def convert(self, job, progress):
                    return Result()
            """
            )
        },
    )
    _, staged, _ = env.manager().install(["conv.a"])
    assert not staged.failed, staged.failed
    d = env.root.module_dir("conv.a", "1.0.0")
    assert (d / ".venv").is_dir()
    assert env.state().modules["conv.a"].active.lock


def test_checksum_mismatch_changes_nothing(env: Env) -> None:
    env.reg.publish("conv.a", "1.0.0", bad_sha=True)
    before = env.root.installed_file.read_text()
    _, staged, activated = env.manager().install(["conv.a"])
    assert "checksum" in staged.failed["conv.a"] and not activated.activated
    assert env.root.installed_file.read_text() == before
    assert not env.root.module_dir("conv.a", "1.0.0").exists()


def test_broken_module_fails_check(env: Env) -> None:
    env.reg.publish("conv.a", "1.0.0", files={"plugin.py": "import no_such_module_xyz\n"})
    env.reg.publish("conv.b", "1.0.0", requires={"conv.a": ">=1"})
    _, staged, _ = env.manager().install(["conv.b"])
    assert "no_such_module_xyz" in staged.failed["conv.a"]
    assert staged.failed["conv.b"] == "requires conv.a, which failed"
    assert env.active() == {}
    assert not env.root.module_dir("conv.a", "1.0.0").exists()


def test_update_and_held_back(env: Env) -> None:
    env.reg.publish("conv.a", "1.0.0")
    m = env.manager()
    m.install(["conv.a"])
    assert m.check_updates() == []
    env.reg.publish("conv.a", "1.1.0")
    m = env.manager()
    ups = m.check_updates()
    assert [(u.id, str(u.current), str(u.target), u.live_ok) for u in ups] == [
        ("conv.a", "1.0.0", "1.1.0", True)
    ]
    plan, staged, activated = m.update()
    assert activated.activated == ["conv.a@1.1.0"]
    st = env.state().modules["conv.a"]
    assert st.active.version == "1.1.0" and st.previous.version == "1.0.0"


def _hold_instance(root: Root) -> subprocess.Popen[str]:
    """Another process registered as a running instance with the current versions."""
    code = textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {str(CORE_SRC)!r})
        from xfc_core.instances import register
        from xfc_core.root import Root
        from xfc_core.state import Snapshot
        r = Root(sys.argv[1])
        inst = register(r, Snapshot.from_installed(r), "entry.cli")
        print(os.getpid(), flush=True)
        sys.stdin.read()
        """
    )
    proc = subprocess.Popen(
        [PYTHON, "-I", "-c", code, str(root.path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None and proc.stdout.readline().strip().isdigit()
    return proc


def test_running_instance_defers_and_protects(env: Env) -> None:
    env.reg.publish("conv.a", "1.0.0")
    env.reg.publish("entry.cli", "1.0.0")
    env.manager().install(["conv.a", "entry.cli"])
    old_dir = env.root.module_dir("conv.a", "1.0.0")
    before = sorted(p.relative_to(old_dir) for p in old_dir.rglob("*"))
    holder = _hold_instance(env.root)
    try:
        env.reg.publish("conv.a", "1.1.0")
        env.reg.publish("entry.cli", "1.1.0")
        m = env.manager()
        plan, staged, activated = m.update()
        assert sorted(staged.staged) == ["conv.a@1.1.0", "entry.cli@1.1.0"]
        assert activated.activated == ["conv.a@1.1.0"]  # live: converters only
        assert "instance" in activated.deferred["entry.cli"]
        st = env.state().modules
        assert st["entry.cli"].active.version == "1.0.0"
        assert st["entry.cli"].staged.version == "1.1.0"
        # the running instance's version dir is untouched, and gc keeps it
        assert sorted(p.relative_to(old_dir) for p in old_dir.rglob("*")) == before
        st_now = env.state()
        st_now.modules["conv.a"].previous = None  # not even "previous" protects it now
        st_now.save(env.root)
        m.gc(prune_uv_cache=False)
        assert old_dir.is_dir()
        assert m.activate(live_ok=False).deferred  # still deferred
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=30)
    m = env.manager()
    assert m.activate().activated == ["entry.cli@1.1.0"]
    removed = m.gc(prune_uv_cache=False)
    assert "modules/conv/a/1.0.0" in removed and not old_dir.exists()


def test_rollback_restores_config(env: Env) -> None:
    v1 = {"schema-version": 1, "fields": {"q": {"type": "int", "default": 1, "label": "Q"}}}
    v2 = {"schema-version": 2, "fields": {"q": {"type": "int", "default": 1, "label": "Q"}}}
    env.reg.publish("conv.a", "1.0.0", config=v1)
    m = env.manager()
    m.install(["conv.a"])
    env.root.config_file("conv.a").write_text("schema-version = 1\nq = 5\n")
    env.reg.publish("conv.a", "2.0.0", config=v2)
    m = env.manager()
    m.update()
    backup = env.root.config_backup_dir / "conv.a@1.0.0.toml"
    assert backup.read_text() == "schema-version = 1\nq = 5\n"
    env.root.config_file("conv.a").write_text("schema-version = 2\nq = 7\n")  # "migrated"
    assert m.rollback("conv.a") == "1.0.0"
    st = env.state().modules["conv.a"]
    assert st.active.version == "1.0.0" and st.previous.version == "2.0.0"
    assert st.pinned == "1.0.0"
    assert env.root.config_file("conv.a").read_text() == "schema-version = 1\nq = 5\n"
    assert m.check_updates() == []  # pinned
    m.unpin("conv.a")
    assert [str(u.target) for u in env.manager().check_updates()] == ["2.0.0"]
    with pytest.raises(ManagerError, match="no previous"):
        env.manager().rollback("xfc.core")


def test_uninstall_rules(env: Env) -> None:
    env.reg.publish("fmt.raster", "1.0.0")
    env.reg.publish("conv.a", "1.0.0", requires={"fmt.raster": ">=1"})
    env.reg.publish("conv.b", "1.0.0", requires={"conv.a": ">=1"})
    m = env.manager()
    m.install(["conv.b"])
    assert env.active() == {"fmt.raster": "1.0.0", "conv.a": "1.0.0", "conv.b": "1.0.0"}
    with pytest.raises(ManagerError, match="required by conv.b"):
        m.uninstall(["conv.a"])
    with pytest.raises(ManagerError, match="can't be uninstalled"):
        m.uninstall(["xfc.core"])
    env.root.config_file("conv.b").write_text("schema-version = 1\n")
    removed = m.uninstall(["conv.b"], purge=True)
    assert removed == ["conv.b", "conv.a", "fmt.raster"]  # dependencies nothing needs
    assert env.active() == {} and not env.root.config_file("conv.b").exists()
    m.gc(prune_uv_cache=False)
    assert not (env.root.modules_dir / "conv").exists()
    assert list(env.root.downloads_dir.iterdir()) == []


def test_module_source_private_repo(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.reg.publish("conv.p", "1.0.0")
    env.gh.token = "s3cret"
    env.gh.publish("acme/xfc-conv-p", "conv.p", "2.0.0")
    monkeypatch.setenv("ACME_TOKEN", "s3cret")
    m = env.manager()
    m.sources.add_module(ModuleSource("conv.p", "acme/xfc-conv-p", token="env:ACME_TOKEN"))
    m.sources.save(env.root)
    m = env.manager()
    _, staged, _ = m.install(["conv.p"])
    assert staged.staged == ["conv.p@2.0.0"], staged.failed
    assert env.state().modules["conv.p"].active.source == "repo:acme/xfc-conv-p"
    # the zip came through the API URL with the token, never from the public URL
    zips = [
        r
        for r in env.server.log
        if r.path.startswith("/api/repos/acme/xfc-conv-p/releases/assets/")
    ]
    assert zips and all(r.headers.get("authorization") == "Bearer s3cret" for r in zips)
    env.gh.publish("acme/xfc-conv-p", "conv.p", "2.1.0")
    assert [str(u.target) for u in env.manager().check_updates()] == ["2.1.0"]


def test_crash_leftovers_and_repair(env: Env) -> None:
    env.reg.publish("conv.a", "1.0.0")
    m = env.manager()
    m.install(["conv.a"])
    env.reg.publish("conv.a", "1.1.0")
    # a staging run killed while unpacking 1.1.0 left this behind
    left = env.root.module_dir("conv.a", "1.1.0")
    left.mkdir(parents=True)
    (left / fetch.INCOMPLETE).write_text("")
    (left / "pyproject.toml").write_text("half")
    assert env.active() == {"conv.a": "1.0.0"}  # the active version is intact
    assert "removed the unfinished modules/conv/a/1.1.0" in env.manager().repair()
    _, staged, _ = env.manager().update()
    assert staged.staged == ["conv.a@1.1.0"]
    # an unpacked leftover nobody points to is also replaced by a new stage
    env.reg.publish("conv.a", "1.2.0")
    junk = env.root.module_dir("conv.a", "1.2.0")
    junk.mkdir(parents=True)
    (junk / "stale").write_text("x")
    _, staged, _ = env.manager().update()
    assert staged.staged == ["conv.a@1.2.0"] and not (junk / "stale").exists()


def test_link_and_unlink(env: Env, tmp_path: Path) -> None:
    env.reg.publish("conv.a", "1.0.0")
    m = env.manager()
    m.install(["conv.a"])
    checkout = tmp_path / "xfc-conv-a"
    (checkout / "src" / "xfc_conv_a").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text(tomlw.dumps(pyproject("conv.a", "1.5.0")))
    assert m.link(checkout) == "conv.a@1.5.0"
    rec = env.state().modules["conv.a"].active
    assert rec.is_link and env.root.resolve(rec.path) == checkout
    env.reg.publish("conv.a", "2.0.0")
    assert env.manager().check_updates() == []  # linked modules never update
    assert m.unlink("conv.a") == "1.0.0"
    assert env.active() == {"conv.a": "1.0.0"}
    with pytest.raises(ManagerError):
        m.unlink("conv.a")


def test_reinstall_previous_reuses_dir(env: Env) -> None:
    env.reg.publish("conv.a", "1.0.0")
    m = env.manager()
    m.install(["conv.a"])
    env.reg.publish("conv.a", "1.1.0")
    env.manager().update()
    n = len(env.server.requests("/official/dl/conv.a/1.0.0/module.zip"))
    _, staged, activated = env.manager().install(["conv.a@1.0.0"])
    assert staged.staged == ["conv.a@1.0.0"] and activated.activated == ["conv.a@1.0.0"]
    assert len(env.server.requests("/official/dl/conv.a/1.0.0/module.zip")) == n


def test_integrity_of_wrong_archive(env: Env) -> None:
    pub = env.reg.publish("conv.a", "1.0.0")
    # the server now serves another module's zip under the right checksum record
    other = env.reg.publish("conv.b", "1.0.0")
    env.server.add("/official/dl/conv.a/1.0.0/module.zip", other.zip, etag=False)
    entry = env.reg.entries["conv.a"]["releases"][0]["assets"]["module.zip"]
    import hashlib

    entry["sha256"] = hashlib.sha256(other.zip).hexdigest()
    entry["size"] = len(other.zip)
    env.reg.serve()
    _, staged, _ = env.manager().install(["conv.a"])
    assert "expected converter conv.a@1.0.0" in staged.failed["conv.a"]
    assert pub.version == "1.0.0"
    with pytest.raises(IntegrityError):
        raise IntegrityError("sanity")


def test_default_token_only_goes_to_github(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = env.reg.publish("conv.a", "1.0.0")
    # a registry index may point api_url anywhere: the default GitHub token must not go there
    env.server.add("/elsewhere/module.zip", pub.zip, etag=False)
    asset = env.reg.entries["conv.a"]["releases"][0]["assets"]["module.zip"]
    asset["api_url"] = env.server.url + "/elsewhere/module.zip"
    env.reg.serve()
    monkeypatch.setenv("XFC_TEST_TOKEN", "default-secret")
    cfg = env.root.config_file("xfc.manager")
    cfg.write_text(cfg.read_text() + 'github_token = "env:XFC_TEST_TOKEN"\n')
    _, staged, _ = env.manager().install(["conv.a"])
    assert staged.staged == ["conv.a@1.0.0"], staged.failed
    assert not env.server.requests("/elsewhere/module.zip")
    assert all("authorization" not in r.headers for r in env.server.log)


def test_check_timeout_fails_the_stage(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.reg.publish("conv.a", "1.0.0")
    real_run = subprocess.run

    def run(cmd, *a, **kw):  # type: ignore[no-untyped-def]
        if "check" in cmd:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 0))
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    _, staged, activated = env.manager().install(["conv.a"])
    assert "no answer" in staged.failed["conv.a"] and not activated.activated
    assert not env.root.module_dir("conv.a", "1.0.0").exists()


def test_rollback_checks_requirements_and_drops_staged(env: Env) -> None:
    env.reg.publish("fmt.raster", "1.0.0")
    m = env.manager()
    m.install(["fmt.raster"])
    env.reg.publish("fmt.raster", "2.0.0")
    env.manager().update()
    env.reg.publish("conv.b", "1.0.0", requires={"fmt.raster": ">=2"})
    env.manager().install(["conv.b"])
    with pytest.raises(ManagerError, match="conv.b 1.0.0 requires fmt.raster"):
        env.manager().rollback("fmt.raster")
    assert env.active()["fmt.raster"] == "2.0.0"

    # a staged update doesn't come back after a rollback (the launcher activates staged ones)
    env.reg.publish("conv.a", "1.0.0")
    env.manager().install(["conv.a"])
    env.reg.publish("conv.a", "2.0.0")
    env.manager().update(["conv.a"])
    env.reg.publish("conv.a", "3.0.0")
    m = env.manager()
    assert m.stage(m.plan_update(["conv.a"])).staged == ["conv.a@3.0.0"]
    assert m.rollback("conv.a") == "1.0.0"
    st = env.state().modules["conv.a"]
    assert st.staged is None and st.pinned == "1.0.0"
    assert env.manager().activate().activated == []
    assert env.active()["conv.a"] == "1.0.0"
    # activate also leaves a staged version of a pinned module alone
    st = env.state()
    st.modules["conv.a"].staged = st.modules["conv.a"].previous
    st.save(env.root)
    result = env.manager().activate()
    assert result.activated == [] and "pinned" in result.deferred["conv.a"]
    assert env.active()["conv.a"] == "1.0.0"


def test_pin_only_the_active_version(env: Env) -> None:
    env.reg.publish("conv.a", "1.0.0")
    m = env.manager()
    m.install(["conv.a"])
    with pytest.raises(ManagerError, match=r"install conv.a@2.0.0 first"):
        m.pin("conv.a", "2.0.0")
    with pytest.raises(ManagerError, match="not a version"):
        m.pin("conv.a", "latest")
    assert env.state().modules["conv.a"].pinned is None
    assert m.pin("conv.a", "1.0.0") == "1.0.0"
    assert m.pin("conv.a") == "1.0.0"
    with pytest.raises(ManagerError, match="unpin it, install"):
        m.pin("conv.a", "2.0.0")


def test_installing_a_dependency_marks_it_requested(env: Env) -> None:
    env.reg.publish("fmt.raster", "1.0.0")
    env.reg.publish("conv.a", "1.0.0", requires={"fmt.raster": ">=1"})
    m = env.manager()
    m.install(["conv.a"])
    assert not env.state().modules["fmt.raster"].requested
    plan, _, _ = env.manager().install(["fmt.raster"])  # already there: nothing to change
    assert not plan.changes
    assert env.state().modules["fmt.raster"].requested
    assert env.manager().uninstall(["conv.a"]) == ["conv.a"]  # fmt.raster stays
    assert env.active() == {"fmt.raster": "1.0.0"}


def test_stage_keeps_a_dir_a_running_instance_uses(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from xfc_manager import manager as manager_mod

    env.reg.publish("conv.a", "1.0.0")
    env.manager().install(["conv.a"])
    for v in ("1.1.0", "1.2.0"):
        env.reg.publish("conv.a", v)
        env.manager().update()
    old = env.root.module_dir("conv.a", "1.0.0")  # not referenced any more, not yet gc'd
    (old / "in-use").write_text("x")
    running = SimpleNamespace(versions={"conv.a": "1.0.0"}, python=None)
    monkeypatch.setattr(manager_mod, "live_instances", lambda root: [running])
    n = len(env.server.requests("/official/dl/conv.a/1.0.0/module.zip"))
    _, staged, activated = env.manager().install(["conv.a@1.0.0"])
    assert staged.staged == ["conv.a@1.0.0"], staged.failed
    assert (old / "in-use").exists()  # reused, not deleted and unpacked again
    assert len(env.server.requests("/official/dl/conv.a/1.0.0/module.zip")) == n
