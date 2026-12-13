"""Runtime components: uv, the Python runtime and the Windows launcher stub
(xfc-docs ``design/distribution.md``, P6 and P7).

The official registry's ``runtime.toml`` (published in ``index.json`` under ``"runtime"``) names
the uv version, the Python minor version and the stub version. The manager brings a folder up to
them with the same plan → stage → activate steps as modules, under the ids ``runtime.uv``,
``runtime.python`` and ``runtime.stub``:

- **uv** is downloaded from its GitHub release (sha256 from the index), staged as
  ``runtime/uv-<version>.staged`` and swapped in at activation. Only the manager runs uv, under
  the manager lock, so it can be swapped at any time (live).
- **Python** gets the newest patch of the minor version that the folder's uv knows, installed into
  a new ``runtime/python-X.Y.Z/``. Activation switches ``installed.json``'s pointer, like core:
  only when no other instance runs. ``gc`` deletes the old dir once no instance uses it.
- **stub** (Windows only): ``xfc-launcher.exe`` (console) and ``xfc-launcherw.exe`` (windowed),
  staged as ``runtime/<name>-<version>.staged``; activation moves them to ``runtime/<name>.exe``,
  and ``write_launchers`` copies them to ``<launcher>.exe`` for every entry point (live).

Upgrades only: a folder with a newer component than the registry names keeps it.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xfc_core.errors import VersionError
from xfc_core.root import Root, python_in
from xfc_core.versions import Version

from .errors import EnvError, IntegrityError, ManagerError
from .fetch import sha256_file
from .http import Http
from .launchfile import remove_old_files  # noqa: F401 - re-exported

log = logging.getLogger("xfc.manager")

UV_ID, PYTHON_ID, STUB_ID = "runtime.uv", "runtime.python", "runtime.stub"
RUNTIME_IDS = (UV_ID, PYTHON_ID, STUB_ID)
LIVE = (UV_ID, STUB_ID)  # safe to switch while other instances run
UV_REPO = "astral-sh/uv"
STUB_NAMES = ("xfc-launcher", "xfc-launcherw")  # console, windowed
WINDOWS = sys.platform == "win32"
UV_EXE = "uv.exe" if WINDOWS else "uv"


def target_triple(system: str | None = None, machine: str | None = None) -> str:
    """The Rust-style target of this machine, as uv and the stub name their downloads."""
    system = system or sys.platform
    m = (machine or platform.machine()).lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(
        m, m
    )
    if system == "win32":
        return f"{arch}-pc-windows-msvc"
    if system == "darwin":
        return f"{arch}-apple-darwin"
    return f"{arch}-unknown-linux-gnu"


@dataclass(frozen=True)
class RuntimeChange:
    id: str  # runtime.uv | runtime.python | runtime.stub
    current: str | None
    version: str
    assets: dict[str, dict[str, Any]]  # name -> {url, sha256, size}; empty for Python
    url: str  # release notes

    @property
    def ref(self) -> str:
        return f"{self.id}@{self.version}"


def _newer(target: str, current: str | None) -> bool:
    if current is None:
        return True
    try:
        return Version.parse(target) > Version.parse(current)
    except VersionError:
        return False


# ---- what is installed --------------------------------------------------------------------


def uv_version(exe: Path) -> str | None:
    """``uv 0.13.12 (…)`` → ``0.13.12``."""
    try:
        out = subprocess.run(
            [str(exe), "--version"], capture_output=True, text=True, timeout=60
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    parts = out.split()
    return parts[1] if len(parts) >= 2 and parts[0] == "uv" else None


def newest_python(uv: Any, minor: str) -> str | None:
    """The newest CPython ``minor`` patch release the folder's uv can install here."""
    out = uv.run(
        "python",
        "list",
        minor,
        "--only-downloads",
        "--output-format",
        "json",
        what="listing Python downloads",
    )
    start = out.find("[")
    try:
        entries = json.loads(out[start:]) if start >= 0 else []
    except ValueError:
        return None
    best: Version | None = None
    for e in entries:
        if e.get("implementation") != "cpython" or e.get("variant", "default") != "default":
            continue
        if e.get("libc") not in (None, "none", "gnu"):
            continue
        try:
            v = Version.parse(str(e.get("version")))
        except VersionError:
            continue
        if v.is_prerelease or not str(v).startswith(minor + "."):
            continue
        if best is None or v > best:
            best = v
    return str(best) if best else None


# ---- planning -----------------------------------------------------------------------------


def plan(
    root: Root,
    state: Any,
    runtime: dict[str, Any] | None,
    uv: Any | None,
    ids: list[str] | None = None,
    target: str | None = None,
) -> list[RuntimeChange]:
    """Runtime updates for the folder (``ids``: only these)."""
    if not runtime:
        return []
    target = target or target_triple()
    wanted = set(ids) if ids is not None else set(RUNTIME_IDS)
    changes: list[RuntimeChange] = []
    staged = state.runtime_staged

    info = runtime.get("uv") or {}
    if UV_ID in wanted and info.get("version") and "uv" not in staged:
        name = f"uv-{target}.zip" if target.endswith("windows-msvc") else f"uv-{target}.tar.gz"
        asset = (info.get("assets") or {}).get(name)
        current = state.uv or (uv_version(uv.exe) if uv is not None else None)
        if asset and _newer(info["version"], current):
            changes.append(
                RuntimeChange(
                    UV_ID,
                    current,
                    info["version"],
                    {name: asset},
                    f"https://github.com/{UV_REPO}/releases/tag/{info['version']}",
                )
            )

    minor = (runtime.get("python") or {}).get("minor")
    if (
        PYTHON_ID in wanted
        and minor
        and state.runtime
        and state.runtime.startswith(minor + ".")
        and "python" not in staged
        and uv is not None
    ):
        try:
            newest = newest_python(uv, minor)
        except EnvError as e:
            log.info("no Python update check: %s", e)
            newest = None
        if newest and _newer(newest, state.runtime):
            changes.append(
                RuntimeChange(
                    PYTHON_ID,
                    state.runtime,
                    newest,
                    {},
                    f"https://docs.python.org/release/{newest}/whatsnew/changelog.html",
                )
            )

    info = runtime.get("stub") or {}
    if (
        STUB_ID in wanted
        and target.endswith("windows-msvc")
        and info.get("version")
        and "stub" not in staged
    ):
        assets = {
            f"{n}-{target}.exe": (info.get("assets") or {}).get(f"{n}-{target}.exe")
            for n in STUB_NAMES
        }
        assets = {k: v for k, v in assets.items() if v}
        if f"{STUB_NAMES[0]}-{target}.exe" in assets and _newer(info["version"], state.stub):
            changes.append(
                RuntimeChange(
                    STUB_ID,
                    state.stub,
                    info["version"],
                    assets,
                    f"https://github.com/{info.get('repo', '')}/releases/tag/v{info['version']}",
                )
            )
    return changes


# ---- staging ------------------------------------------------------------------------------


def _download(root: Root, http: Http, name: str, asset: dict[str, Any]) -> Path:
    expected = str(asset.get("sha256") or "").lower()
    if not expected:
        raise IntegrityError(f"{name}: the index lists no checksum")
    suffix = ".zip" if name.endswith(".zip") else ".tar.gz" if name.endswith(".tar.gz") else ".exe"
    dest = root.downloads_dir / f"{expected}{suffix}"
    if dest.exists() and sha256_file(dest) == expected:
        return dest
    http.download(asset["url"], dest)
    actual = sha256_file(dest)
    if actual != expected:
        dest.unlink(missing_ok=True)
        raise IntegrityError(
            f"{name} has checksum {actual[:16]}…, the index lists {expected[:16]}…; "
            "nothing was changed"
        )
    return dest


def _uv_from_archive(archive: Path, name: str) -> bytes:
    """The uv executable inside uv's release archive."""
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                if Path(info.filename).name == "uv.exe":
                    return z.read(info)
    else:
        with tarfile.open(archive, "r:gz") as t:
            for member in t.getmembers():
                if member.isfile() and Path(member.name).name == "uv":
                    f = t.extractfile(member)
                    if f is not None:
                        return f.read()
    raise IntegrityError(f"{name} contains no uv executable")


def staged_file(root: Root, name: str, version: str) -> Path:
    """``runtime/<name>-<version>.staged``."""
    return root.runtime_dir / f"{name}-{version}.staged"


def stage(root: Root, http: Http, uv: Any, change: RuntimeChange) -> list[str]:
    """Put the new component beside the active one. Returns warnings."""
    root.runtime_dir.mkdir(parents=True, exist_ok=True)
    if change.id == UV_ID:
        ((name, asset),) = change.assets.items()
        archive = _download(root, http, name, asset)
        dest = staged_file(root, "uv", change.version)
        dest.write_bytes(_uv_from_archive(archive, name))
        if not WINDOWS:
            dest.chmod(0o755)
        if uv_version(dest) != change.version:
            dest.unlink(missing_ok=True)
            raise EnvError(f"the downloaded uv doesn't report version {change.version}")
        return []
    if change.id == PYTHON_ID:
        version = uv.install_runtime(change.version)
        python = python_in(root.runtime_dir_for(version))
        if python is None:
            raise EnvError(f"Python {version} has no executable")
        try:
            probe = subprocess.run(
                [str(python), "-I", "-c", "import ssl, sqlite3, zlib, ctypes"],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            raise EnvError(f"Python {version} doesn't work: no answer within 120 s") from None
        if probe.returncode != 0:
            raise EnvError(f"Python {version} doesn't work: {probe.stderr.strip()[-300:]}")
        return []
    if change.id == STUB_ID:
        for name, asset in change.assets.items():
            exe = _download(root, http, name, asset)
            base = next(n for n in sorted(STUB_NAMES, reverse=True) if name.startswith(n + "-"))
            staged_file(root, base, change.version).write_bytes(exe.read_bytes())
        return []
    raise ManagerError(f"unknown runtime component {change.id}")


# ---- activation ---------------------------------------------------------------------------


def _swap(staged: Path, dest: Path) -> None:
    """Replace ``dest`` by ``staged``; a running ``dest`` (Windows) is renamed to ``.old``."""
    try:
        os.replace(staged, dest)
        return
    except PermissionError:
        if not dest.exists():
            raise
    old = dest.with_name(dest.name + ".old")
    try:
        old.unlink(missing_ok=True)
    except OSError:
        old = dest.with_name(f"{dest.name}.{os.getpid()}.old")
    os.replace(dest, old)
    os.replace(staged, dest)


def activate(root: Root, state: Any, component: str) -> str:
    """Switch to the staged ``component`` (``uv``, ``python`` or ``stub``); returns its version.
    The caller holds the manager lock, checks for other instances, and saves the state."""
    # the staged record goes only once the switch worked (or there is nothing to switch to):
    # if a swap fails, it stays staged, and gc keeps its files
    version = state.runtime_staged[component]
    if component == "uv":
        staged = staged_file(root, "uv", version)
        if not staged.exists():
            state.runtime_staged.pop(component)
            raise ManagerError(f"the staged uv {version} is gone")
        _swap(staged, root.runtime_dir / UV_EXE)
        state.uv = version
    elif component == "python":
        if python_in(root.runtime_dir_for(version)) is None:
            state.runtime_staged.pop(component)
            raise ManagerError(f"the staged Python {version} is gone")
        state.runtime = version
    elif component == "stub":
        for name in STUB_NAMES:
            staged = staged_file(root, name, version)
            if staged.exists():
                _swap(staged, root.runtime_dir / f"{name}.exe")
        state.stub = version
    else:
        state.runtime_staged.pop(component)
        raise ManagerError(f"unknown runtime component {component}")
    state.runtime_staged.pop(component)
    return version


def stub_template(root: Root, windowed: bool) -> Path | None:
    """``runtime/xfc-launcher(w).exe``, the file copied to every ``<launcher>.exe``."""
    names = [STUB_NAMES[1], STUB_NAMES[0]] if windowed else [STUB_NAMES[0]]
    for name in names:
        p = root.runtime_dir / f"{name}.exe"
        if p.is_file():
            return p
    return None
