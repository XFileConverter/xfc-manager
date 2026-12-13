"""Download, verify and unpack a release (DESIGN.md §6, M7).

Checks, in order: size and sha256 against the source's record; optionally the build-provenance
attestation (``gh attestation verify``); then the archive itself: only regular files with safe
relative paths, a ``pyproject.toml`` at the top, and a manifest whose id, kind and version are
the expected ones. Only then is anything unpacked.

sha256 proves the file is the one the registry or the GitHub release lists. It doesn't protect
against someone with write access to the module's repository replacing the release; that is what
the (optional) attestation check is for.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import stat
import subprocess
import tomllib
import zipfile
from pathlib import Path, PurePosixPath

from xfc_core.errors import ManifestError
from xfc_core.manifest import Manifest
from xfc_core.root import Root

from .errors import IntegrityError, ManagerError
from .http import Http, Progress
from .index import Release

log = logging.getLogger("xfc.manager")

INCOMPLETE = ".xfc-incomplete"
MAX_UNPACKED = 2 << 30  # 2 GiB: refuse zip bombs


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def download(
    release: Release,
    root: Root,
    http: Http,
    token: str | None,
    progress: Progress | None = None,
) -> Path:
    """``module.zip`` of ``release`` in ``cache/downloads/<sha256>.zip``, verified. A cached
    copy with the right checksum is reused."""
    asset = release.zip
    if not asset.sha256:
        raise IntegrityError(f"{release.ref}: the source lists no checksum for module.zip")
    expected = asset.sha256.lower()
    dest = root.downloads_dir / f"{expected}.zip"
    if dest.exists() and sha256_file(dest) == expected:
        return dest
    if token and asset.api_url:
        http.download(
            asset.api_url, dest, token=token, accept="application/octet-stream", progress=progress
        )
    else:
        http.download(asset.url, dest, progress=progress)
    actual = sha256_file(dest)
    if actual != expected:
        dest.unlink(missing_ok=True)
        raise IntegrityError(
            f"{release.ref}: module.zip has checksum {actual[:16]}…, the source lists "
            f"{expected[:16]}…; nothing was changed"
        )
    if asset.size is not None and dest.stat().st_size != asset.size:
        dest.unlink(missing_ok=True)
        raise IntegrityError(f"{release.ref}: module.zip has an unexpected size")
    return dest


def verify_attestation(path: Path, release: Release) -> None:
    """``gh attestation verify --repo <owner/name>``. Raises if it fails or ``gh`` is missing.
    (``gh`` refuses ``--owner`` together with ``--repo``; ``--repo`` is the narrower check.)"""
    gh = shutil.which("gh")
    if gh is None:
        raise ManagerError(
            "verify_attestations is on, but the gh CLI is not on the PATH "
            "(install it, or: xfc config set xfc.manager verify_attestations false)"
        )
    try:
        proc = subprocess.run(
            [gh, "attestation", "verify", str(path), "--repo", release.repo],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        raise IntegrityError(f"{release.ref}: attestation check timed out") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or ["failed"]
        raise IntegrityError(f"{release.ref}: attestation check failed: {detail[0]}")


def _safe_members(z: zipfile.ZipFile, what: str) -> list[zipfile.ZipInfo]:
    total = 0
    members = []
    for info in z.infolist():
        name = info.filename
        p = PurePosixPath(name)
        if (
            not name
            or name.startswith(("/", "\\"))
            or "\\" in name
            or ":" in p.parts[0]
            or any(part in ("..", "") for part in p.parts)
        ):
            raise IntegrityError(f"{what}: unsafe path in archive: {name!r}")
        mode = info.external_attr >> 16
        if mode and stat.S_ISLNK(mode):
            raise IntegrityError(f"{what}: links are not allowed in a module archive ({name})")
        total += info.file_size
        if total > MAX_UNPACKED:
            raise IntegrityError(f"{what}: archive unpacks to more than 2 GiB")
        if not info.is_dir():
            members.append(info)
    return members


def check_archive(path: Path, release: Release) -> Manifest:
    """Validate ``module.zip`` without unpacking it. Returns the manifest it contains."""
    try:
        with zipfile.ZipFile(path) as z:
            _safe_members(z, release.ref)
            try:
                data = tomllib.loads(z.read("pyproject.toml").decode("utf-8"))
            except KeyError:
                raise IntegrityError(f"{release.ref}: archive has no pyproject.toml") from None
    except zipfile.BadZipFile as e:
        raise IntegrityError(f"{release.ref}: not a valid zip archive: {e}") from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise IntegrityError(f"{release.ref}: unreadable pyproject.toml: {e}") from None
    try:
        manifest = Manifest.from_dict(data)
    except ManifestError as e:
        raise IntegrityError(f"{release.ref}: {e}") from None
    expected = release.manifest()
    if (manifest.id, manifest.kind, manifest.version) != (
        expected.id,
        expected.kind,
        expected.version,
    ):
        raise IntegrityError(
            f"{release.ref}: the archive contains {manifest.kind} {manifest.ref}, "
            f"expected {expected.kind} {expected.ref}"
        )
    return manifest


def unpack(path: Path, dest: Path, release: Release) -> None:
    """Unpack into ``dest`` (which must not exist), leaving the ``.xfc-incomplete`` marker."""
    if dest.exists():
        raise ManagerError(f"{dest} already exists")
    dest.mkdir(parents=True)
    (dest / INCOMPLETE).write_text("staging\n")
    with zipfile.ZipFile(path) as z:
        for info in _safe_members(z, release.ref):
            target = dest / PurePosixPath(info.filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)


def mark_complete(module_dir: Path) -> None:
    (module_dir / INCOMPLETE).unlink(missing_ok=True)


def is_incomplete(module_dir: Path) -> bool:
    return (module_dir / INCOMPLETE).exists()
