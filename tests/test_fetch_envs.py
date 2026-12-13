from __future__ import annotations

import io
import os
import shutil
import stat
import sys
import zipfile
from pathlib import Path

import pytest
from builders import FakeRegistry, module_zip, pyproject, serve_wheel
from fixture_server import Server
from xfc_core.root import Root

from xfc_manager import envs, fetch
from xfc_manager.errors import EnvError, IntegrityError
from xfc_manager.http import Http
from xfc_manager.index import load_catalog
from xfc_manager.sources import Sources

needs_uv = pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on the PATH")


def release_of(server: Server, root: Root, tmp_path: Path, reg: FakeRegistry, mid: str):  # type: ignore[no-untyped-def]
    cat = load_catalog(Sources.load(root, reg.index_url), Http(tmp_path / "c"), root)
    return cat.modules[mid].releases[0]


def test_download_verify_unpack(server: Server, root: Root, tmp_path: Path) -> None:
    reg = FakeRegistry(server)
    reg.publish("conv.a", "1.0.0")
    rel = release_of(server, root, tmp_path, reg, "conv.a")
    path = fetch.download(rel, root, Http(tmp_path / "c"), None)
    assert path.parent == root.downloads_dir and path.name == f"{rel.zip.sha256}.zip"
    assert fetch.download(rel, root, Http(tmp_path / "c"), None) == path  # reused
    assert len(server.requests("/official/dl/conv.a/1.0.0/module.zip")) == 1
    manifest = fetch.check_archive(path, rel)
    assert manifest.ref == "conv.a@1.0.0"
    dest = root.module_dir("conv.a", "1.0.0")
    fetch.unpack(path, dest, rel)
    assert fetch.is_incomplete(dest) and (dest / "src/xfc_conv_a/plugin.py").exists()
    fetch.mark_complete(dest)
    assert not fetch.is_incomplete(dest)


def test_checksum_mismatch(server: Server, root: Root, tmp_path: Path) -> None:
    reg = FakeRegistry(server)
    reg.publish("conv.a", "1.0.0", bad_sha=True)
    rel = release_of(server, root, tmp_path, reg, "conv.a")
    with pytest.raises(IntegrityError, match="checksum"):
        fetch.download(rel, root, Http(tmp_path / "c"), None)
    assert list(root.downloads_dir.iterdir()) == []


def _zip(entries: dict[str, bytes], link: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries.items():
            info = zipfile.ZipInfo("placeholder")
            info.filename = name  # set directly: ZipInfo() would turn "\\" into "/" on Windows
            z.writestr(info, data)
        if link:
            info = zipfile.ZipInfo(link)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, "/etc/passwd")
    return buf.getvalue()


@pytest.mark.parametrize(
    "entries, link, match",
    [
        ({"../evil": b"x"}, None, "unsafe path"),
        ({"/abs": b"x"}, None, "unsafe path"),
        ({"..\\evil": b"x"}, None, "unsafe path"),  # Windows' zipfile reads it as ../evil
        ({"C:/x": b"x"}, None, "unsafe path"),
        ({"pyproject.toml": b""}, "src/link", "links"),
        ({"README": b"x"}, None, "no pyproject"),
    ],
)
def test_unsafe_archives(server: Server, root: Root, tmp_path: Path, entries, link, match) -> None:  # type: ignore[no-untyped-def]
    reg = FakeRegistry(server)
    reg.publish("conv.a", "1.0.0")
    rel = release_of(server, root, tmp_path, reg, "conv.a")
    bad = tmp_path / "bad.zip"
    bad.write_bytes(_zip(entries, link))
    with pytest.raises(IntegrityError, match=match):
        fetch.check_archive(bad, rel)


def test_archive_with_other_module(server: Server, root: Root, tmp_path: Path) -> None:
    reg = FakeRegistry(server)
    reg.publish("conv.a", "1.0.0")
    rel = release_of(server, root, tmp_path, reg, "conv.a")
    other = tmp_path / "other.zip"
    other.write_bytes(module_zip(pyproject("conv.a", "9.9.9")))
    with pytest.raises(IntegrityError, match="expected converter conv.a@1.0.0"):
        fetch.check_archive(other, rel)


def test_uv_env_isolated(root: Root, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = tmp_path / ("uv.exe" if sys.platform == "win32" else "uv")
    fake.write_text("")
    monkeypatch.setenv("XFC_UV", str(fake))
    monkeypatch.setenv("UV_INDEX_URL", "https://evil.example/simple")
    monkeypatch.setenv("VIRTUAL_ENV", "/somewhere")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    uv = envs.Uv(root)
    assert uv.exe == fake
    env = uv.env()
    assert "UV_INDEX_URL" not in env and "VIRTUAL_ENV" not in env
    assert env["UV_NO_CONFIG"] == "1" and env["UV_PYTHON_DOWNLOADS"] == "never"
    assert env["UV_CACHE_DIR"] == str(root.uv_cache_dir)
    assert envs.copy_uv_into(root) == root.runtime_dir / fake.name
    assert envs.find_uv(root) == root.runtime_dir / fake.name  # the root's own uv wins
    monkeypatch.delenv("XFC_UV")
    (root.runtime_dir / fake.name).unlink()
    with pytest.raises(EnvError, match="uv was not found"):
        envs.find_uv(root)


def _module(root: Root, mid: str, version: str, pylock: str | None, deps: list[str]) -> Path:
    d = root.module_dir(mid, version)
    d.mkdir(parents=True)
    zipfile.ZipFile(
        io.BytesIO(module_zip(pyproject(mid, version, dependencies=deps), {}, pylock))
    ).extractall(d)
    return d


def _site(venv: Path) -> Path:
    if sys.platform == "win32":
        return venv / "Lib" / "site-packages"
    return next((venv / "lib").glob("python*")) / "site-packages"


@needs_uv
def test_venvs_share_files_and_allow_conflicts(server: Server, root: Root) -> None:
    lock1 = serve_wheel(server, "xfcdemo", "1.0.0")
    lock2 = serve_wheel(server, "xfcdemo", "2.0.0")
    a = _module(root, "conv.a", "1.0.0", lock1, ["xfcdemo==1.0.0"])
    b = _module(root, "conv.b", "1.0.0", lock1, ["xfcdemo==1.0.0"])
    c = _module(root, "conv.c", "1.0.0", lock2, ["xfcdemo==2.0.0"])
    none = _module(root, "fmt.x", "1.0.0", None, [])
    empty_lock = 'lock-version = "1.0"\ncreated-by = "uv"\npackages = []\n'
    stdlib = _module(root, "fmt.y", "1.0.0", empty_lock, [])
    uv = envs.Uv(root)
    py = root.runtime_python()
    venvs = [uv.build_venv(d, py) for d in (a, b, c)]
    assert uv.build_venv(none, py) is None
    assert uv.build_venv(stdlib, py) is None and envs.lock_hash(stdlib) is None
    files = [_site(v) / "xfcdemo" / "__init__.py" for v in venvs]  # type: ignore[arg-type]
    assert "1.0.0" in files[0].read_text() and "2.0.0" in files[2].read_text()
    st = [os.stat(f) for f in files]
    if st[0].st_ino and st[0].st_nlink > 1:  # hardlinks available on this filesystem
        assert st[0].st_ino == st[1].st_ino  # one copy on disk for both modules
        assert st[0].st_ino != st[2].st_ino
    assert envs.lock_hash(a) == envs.lock_hash(b) != envs.lock_hash(c)
    assert envs.lock_hash(none) is None


@needs_uv
def test_venv_failure_is_reported(server: Server, root: Root) -> None:
    lock = serve_wheel(server, "xfcdemo", "1.0.0").replace("xfcdemo-1.0.0", "missing-1.0.0")
    d = _module(root, "conv.a", "1.0.0", lock, ["xfcdemo"])
    with pytest.raises(EnvError, match="building the environment"):
        envs.Uv(root).build_venv(d, root.runtime_python())


@pytest.mark.skipif(not os.environ.get("XFC_ONLINE_TESTS"), reason="set XFC_ONLINE_TESTS=1")
@needs_uv
def test_install_runtime_online(root: Root) -> None:
    version = envs.Uv(root).install_runtime()
    assert version.startswith("3.13.")
    assert root.runtime_dir_for(version).is_dir()
    assert [p.name for p in root.runtime_dir.iterdir() if not p.name.startswith(".")] == [
        f"python-{version}"
    ]


def test_install_runtime_skips_minor_version_link(
    root: Root, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Newer uv adds cpython-3.13-<platform> (a symlink, or a junction on Windows) beside
    cpython-3.13.18-<platform>; only the full version is the runtime."""

    def fake_run(self: envs.Uv, *args: str, **kwargs: object) -> str:
        tmp = Path(args[args.index("--install-dir") + 1])
        real = tmp / "cpython-3.13.18-test-x86_64-none"
        exe = real / "python.exe" if sys.platform == "win32" else real / "bin" / "python3"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        # a plain dir stands in for the link, whatever this platform makes of links
        (tmp / "cpython-3.13-test-x86_64-none").mkdir()
        return ""

    monkeypatch.setattr(envs.Uv, "run", fake_run)
    assert envs.Uv(root, Path("uv")).install_runtime("3.13") == "3.13.18"
    assert root.runtime_dir_for("3.13.18").is_dir()
    assert envs._full_version("3.13") is None and envs._full_version("x") is None


def test_attestation_command(
    server: Server, root: Root, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    reg = FakeRegistry(server)
    reg.publish("conv.a", "1.0.0")
    rel = release_of(server, root, tmp_path, reg, "conv.a")
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):  # type: ignore[no-untyped-def]
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(fetch.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(fetch.subprocess, "run", fake_run)
    fetch.verify_attestation(tmp_path / "m.zip", rel)
    # gh rejects --owner together with --repo
    assert calls == [
        ["/usr/bin/gh", "attestation", "verify", str(tmp_path / "m.zip"), "--repo", rel.repo]
    ]

    def slow_run(cmd, **kw):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 0))

    monkeypatch.setattr(fetch.subprocess, "run", slow_run)
    with pytest.raises(IntegrityError, match="timed out"):
        fetch.verify_attestation(tmp_path / "m.zip", rel)
