"""uv: the Python runtime and per-module environments (DESIGN.md §6, M3, M9).

Venvs are only package containers: nothing ever runs their interpreter. Every file comes from
uv's cache in ``cache/uv`` (same filesystem as the modules), as a hardlink, so a package used by
ten modules is stored once. uv runs with ``UV_NO_CONFIG=1`` and without any inherited ``UV_*``
variables, so a user's own uv settings can't change what gets installed.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from xfc_core.errors import VersionError
from xfc_core.root import Root, python_in
from xfc_core.versions import Version

from .errors import EnvError

log = logging.getLogger("xfc.manager")

RUNTIME_MINOR = "3.13"
UV_NAME = "uv.exe" if sys.platform == "win32" else "uv"


def find_uv(root: Root) -> Path:
    """``runtime/uv``, else ``$XFC_UV``, else ``uv`` on the PATH."""
    candidates = [root.runtime_dir / UV_NAME]
    if os.environ.get("XFC_UV"):
        candidates.append(Path(os.environ["XFC_UV"]))
    which = shutil.which("uv")
    if which:
        candidates.append(Path(which))
    for c in candidates:
        if c.is_file():
            return c
    raise EnvError(
        "uv was not found: put it into the root's runtime/ folder, set XFC_UV, or put it on "
        "the PATH (https://docs.astral.sh/uv/)"
    )


def copy_uv_into(root: Root, source: Path | None = None) -> Path:
    """Copy uv into ``runtime/`` (keeps the root self-contained)."""
    src = source or find_uv(root)
    dest = root.runtime_dir / UV_NAME
    if src.resolve() != dest.resolve():
        root.runtime_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    return dest


def _full_version(text: str) -> str | None:
    """``3.13.18`` → itself; ``3.13`` (a minor-version link) or anything else → None."""
    try:
        Version.parse(text)
    except VersionError:
        return None
    return text if text.count(".") == 2 else None


class Uv:
    def __init__(self, root: Root, exe: Path | None = None) -> None:
        self.root = root
        self.exe = exe or find_uv(root)

    def env(self, *, downloads: bool = False) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("UV_") and k not in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH")
        }
        env["UV_CACHE_DIR"] = str(self.root.uv_cache_dir)
        env["UV_NO_CONFIG"] = "1"
        env["UV_PYTHON_DOWNLOADS"] = "automatic" if downloads else "never"
        env["UV_NO_PROGRESS"] = "1"
        return env

    def run(self, *args: str, downloads: bool = False, what: str) -> str:
        cmd = [str(self.exe), *args]
        log.info("uv: %s", " ".join(args))
        try:
            proc = subprocess.run(
                cmd,
                env=self.env(downloads=downloads),
                capture_output=True,
                text=True,
                timeout=3600,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise EnvError(f"{what}: can't run uv: {e}") from None
        out = (proc.stdout or "") + (proc.stderr or "")
        if out.strip():
            log.info("uv output:\n%s", out.rstrip())
        if proc.returncode != 0:
            tail = "\n".join(out.strip().splitlines()[-8:])
            raise EnvError(f"{what} failed (uv exit {proc.returncode}):\n{tail}")
        return out

    # ---- runtime ------------------------------------------------------------------------

    def install_runtime(self, minor: str = RUNTIME_MINOR) -> str:
        """Install the newest CPython ``minor`` into ``runtime/python-X.Y.Z/``; returns X.Y.Z.

        uv installs into a temporary dir (with ``--no-bin``, so nothing lands in
        ``~/.local/bin``, and ``--no-registry``, so nothing goes into the Windows registry); the
        interpreter dir is then moved into place. The interpreter is relocatable.
        """
        self.root.runtime_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root.runtime_dir, prefix=".install-") as tmp:
            self.run(
                "python",
                "install",
                "--no-bin",
                "--no-registry",
                "--install-dir",
                tmp,
                minor,
                downloads=True,
                what=f"installing Python {minor}",
            )
            # cpython-3.13.18-<platform>; newer uv also adds a link cpython-3.13-<platform>
            # (a symlink, or on Windows a junction) to it
            found = [
                (version, d)
                for d in Path(tmp).iterdir()
                if d.name.startswith("cpython-")
                and d.is_dir()
                and not d.is_symlink()
                and not d.is_junction()
                and (version := _full_version(d.name.split("-")[1]))
            ]
            if not found:
                raise EnvError(f"uv installed no CPython {minor} into {tmp}")
            version, src = found[0]
            dest = self.root.runtime_dir_for(version)
            if not dest.exists():
                os.replace(src, dest)
        if python_in(dest) is None:
            raise EnvError(f"{dest} has no Python executable")
        return version

    # ---- venvs --------------------------------------------------------------------------

    def build_venv(self, module_dir: Path, python: Path) -> Path | None:
        """The module's venv from its ``pylock.toml`` (or its dependencies). None if the module
        has no Python dependencies (no venv is needed)."""
        deps = project_dependencies(module_dir)
        lock = module_dir / "pylock.toml"
        if not deps:  # stdlib-only (the release workflow still ships an empty pylock.toml)
            return None
        venv = module_dir / ".venv"
        what = f"building the environment of {module_dir.name}"
        self.run("venv", "--quiet", "--python", str(python), str(venv), what=what)
        if lock.exists():
            self.run("pip", "sync", "--python", str(venv), str(lock), what=what)
        else:
            self.run("pip", "install", "--python", str(venv), *deps, what=what)
        return venv

    def cache_prune(self) -> None:
        self.run("cache", "prune", what="pruning uv's cache")


def project_dependencies(module_dir: Path) -> list[str]:
    try:
        with (module_dir / "pyproject.toml").open("rb") as f:
            return list(tomllib.load(f).get("project", {}).get("dependencies", []))
    except (OSError, tomllib.TOMLDecodeError):
        return []


def lock_hash(module_dir: Path) -> str | None:
    """sha256 of the module's pylock.toml; None when it has no Python dependencies."""
    lock = module_dir / "pylock.toml"
    if not lock.exists() or not project_dependencies(module_dir):
        return None
    return hashlib.sha256(lock.read_bytes()).hexdigest()
