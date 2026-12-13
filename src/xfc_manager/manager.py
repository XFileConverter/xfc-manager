"""The manager's public API (DESIGN.md §2, §6, §7).

Every operation that changes the root holds ``state/manager.lock`` for its whole duration. New
versions are built in their own directories beside the active ones; switching ("activation") only
rewrites ``installed.json``. Nothing a running instance uses is ever modified or deleted.
"""

from __future__ import annotations

import logging
import os
import platform as _platform
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xfc_core import boot
from xfc_core import config as core_config
from xfc_core.errors import ManifestError, VersionError, XfcError
from xfc_core.instances import live_instances, others_running
from xfc_core.manifest import Manifest, load_manifest
from xfc_core.modules import ModuleSet
from xfc_core.root import Root
from xfc_core.state import ModuleRecord, Snapshot
from xfc_core.versions import SpecifierSet, Version

from . import envs, fetch, runtime
from .errors import BusyError, EnvError, ManagerError, NetworkError, ResolveError
from .http import Http
from .index import GITHUB_API, ModuleEntry, Release, RemoteCatalog, _is_github, load_catalog
from .resolver import Change, Context, Installed, Plan, Resolver
from .sources import CORE_IDS, Sources, resolve_token
from .state import InstalledState, ManagerLock, ModuleState, VersionRecord, now

log = logging.getLogger("xfc.manager")

CHECK_TIMEOUT = 300  # seconds for the import check of a staged version
LIVE_KINDS = ("converter", "format", "library")  # safe to activate while instances run
StageProgress = Callable[[str, str, float | None], None]  # (module id, stage, fraction)

_SPEC_RE = re.compile(r"^([a-z][a-z0-9]*\.[a-z0-9-]+)(?:@(\S+)|(\s*[=!<>~].*))?$")


# ---- results ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Update:
    id: str
    current: Version | None
    target: Version
    source: str
    changelog_url: str
    live_ok: bool
    reason: str

    @property
    def with_dependants(self) -> bool:
        return self.reason == "dependant"


@dataclass
class StageResult:
    staged: list[str] = field(default_factory=list)  # "id@version"
    failed: dict[str, str] = field(default_factory=dict)  # id -> error
    warnings: list[str] = field(default_factory=list)


@dataclass
class ActivateResult:
    activated: list[str] = field(default_factory=list)  # "id@version"
    deferred: dict[str, str] = field(default_factory=dict)  # id -> why


@dataclass
class ModuleInfo:
    id: str
    entry: ModuleEntry | None
    state: ModuleState | None
    manifest: Manifest | None  # of the active version


def parse_spec(text: str) -> tuple[str, SpecifierSet | None]:
    """``conv.pillow``, ``conv.pillow@1.2.0`` or ``conv.pillow>=1.2,<2``."""
    m = _SPEC_RE.match(text.strip())
    if not m:
        raise ResolveError(f"invalid module spec {text!r} (e.g. conv.pillow or conv.pillow@1.2.0)")
    module_id, exact, spec = m.groups()
    try:
        if exact:
            Version.parse(exact)
            return module_id, SpecifierSet(f"=={exact}")
        return module_id, SpecifierSet(spec.strip()) if spec else None
    except VersionError as e:
        raise ResolveError(str(e)) from None


def current_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _own_manifest() -> Manifest | None:
    try:
        return load_manifest(Path(__file__).resolve().parents[2])
    except (ManifestError, OSError):
        return None


class Manager:
    def __init__(
        self,
        root: Root,
        *,
        http: Http | None = None,
        github_api: str = GITHUB_API,
        platform: str | None = None,
        uv: envs.Uv | None = None,
        lock_timeout: float = 10.0,
    ) -> None:
        from . import __version__

        self.root = root
        self.manifest = _own_manifest()
        self.config = self._load_config()
        self.sources = Sources.load(root, self.config["official_index"])
        self.http = http or Http(root.index_cache_dir, user_agent=f"xfc-manager/{__version__}")
        self.github_api = github_api
        self.platform = platform or current_platform()
        self._uv = uv
        self.lock = ManagerLock(root, timeout=lock_timeout)
        self.target = runtime.target_triple()
        self._catalog: RemoteCatalog | None = None

    def _load_config(self) -> dict[str, Any]:
        defaults = {
            "channel": "stable",
            "check_interval_hours": 24,
            "github_token": "",
            "verify_attestations": False,
            "official_index": "https://xfileconverter.github.io/xfc-registry/index.json",
        }
        if self.manifest is not None and self.manifest.config is not None:
            return {**defaults, **core_config.load_config(self.root, self.manifest)}
        # no manifest next to the package (pip-installed, e.g. as another module's dev
        # dependency): take the stored values whose type matches the default
        stored, _ = core_config.read_stored(self.root, "xfc.manager")
        for key, value in stored.items():
            if key in defaults and type(value) is type(defaults[key]):
                defaults[key] = value
        return defaults

    @property
    def uv(self) -> envs.Uv:
        if self._uv is None:
            self._uv = envs.Uv(self.root)
        return self._uv

    def _default_token(self) -> str | None:
        return resolve_token(self.config.get("github_token") or None, self.root)

    # ---- reading ------------------------------------------------------------------------

    def catalog(self, refresh: bool = False) -> RemoteCatalog:
        if self._catalog is None or refresh:
            self._catalog = load_catalog(
                self.sources,
                self.http,
                self.root,
                github_api=self.github_api,
                default_token=self._default_token(),
            )
        return self._catalog

    def state(self) -> InstalledState:
        return InstalledState.load(self.root)

    def search(self, text: str) -> list[ModuleEntry]:
        return self.catalog().search(text)

    def info(self, module_id: str) -> ModuleInfo:
        st = self.state().modules.get(module_id)
        manifest = None
        if st and st.active:
            try:
                manifest = load_manifest(self._dir(module_id, st.active))
            except ManifestError:
                pass
        try:
            entry = self.catalog().get(module_id)
        except NetworkError:
            entry = None
        if entry is None and st is None:
            raise ManagerError(f"{module_id} is neither installed nor in any registry")
        return ModuleInfo(module_id, entry, st, manifest)

    def _dir(self, module_id: str, rec: VersionRecord) -> Path:
        if rec.is_link:
            return self.root.resolve(rec.path or "")
        return self.root.module_dir(module_id, rec.version)

    def _installed(self, state: InstalledState) -> dict[str, Installed]:
        out: dict[str, Installed] = {}
        for mid, m in state.modules.items():
            if not m.active:
                continue
            try:
                requires = load_manifest(self._dir(mid, m.active)).requires
            except ManifestError as e:
                log.warning("installed module %s has a broken manifest: %s", mid, e)
                requires = {}
            out[mid] = Installed(
                mid,
                Version.parse(m.active.version),
                requires,
                pinned=m.pinned is not None,
                linked=m.active.is_link,
            )
        return out

    def _context(self, state: InstalledState) -> Context:
        if state.runtime:
            python = Version.parse(state.runtime)
        else:
            python = Version.parse(_platform.python_version().split("+")[0].rstrip("+"))
        channels = {mid: m.channel for mid, m in state.modules.items() if m.channel}
        return Context(self.platform, python, self.config["channel"], channels)

    # ---- planning -----------------------------------------------------------------------

    def plan_install(self, specs: Iterable[str]) -> Plan:
        """The changes that installing ``specs`` needs. A named module that is already
        installed (perhaps only as a dependency) is marked as asked for right away, also when
        nothing changes, so uninstalling what needed it doesn't remove it."""
        wanted = dict(parse_spec(s) for s in specs)
        state = self.state()
        plan = Resolver(self.catalog(), self._installed(state), self._context(state)).resolve(
            install=wanted
        )
        self._mark_requested([mid for mid in wanted if plan.get(mid) is None])
        return plan

    def _mark_requested(self, ids: list[str]) -> None:
        with self.lock:
            state = self.state()
            todo = [
                mid
                for mid in ids
                if mid in state.modules
                and state.modules[mid].active is not None
                and not state.modules[mid].requested
            ]
            for mid in todo:
                state.modules[mid].requested = True
            if todo:
                state.save(self.root)

    def plan_update(self, ids: Iterable[str] | None = None) -> Plan:
        """Updates of modules and of the runtime components (``runtime.uv``,
        ``runtime.python``, ``runtime.stub``); ``ids`` limits it to those."""
        state = self.state()
        installed = self._installed(state)
        ids = list(ids) if ids else None
        rt_ids = [i for i in ids if i in runtime.RUNTIME_IDS] if ids else None
        mod_ids = [i for i in ids if i not in runtime.RUNTIME_IDS] if ids else None
        if ids and not mod_ids:
            plan = Plan()
        else:
            targets = mod_ids or [m for m in installed if not installed[m].linked]
            plan = Resolver(self.catalog(), installed, self._context(state)).resolve(update=targets)
        if ids is None or rt_ids:
            plan.runtime = self.plan_runtime(rt_ids, state)
        return plan

    def plan_runtime(
        self, ids: list[str] | None = None, state: InstalledState | None = None
    ) -> list[runtime.RuntimeChange]:
        """Updates of uv, the Python runtime and the launcher stub that the official
        registry's ``runtime.toml`` asks for."""
        try:
            uv = self.uv
        except EnvError:
            uv = None
        return runtime.plan(
            self.root, state or self.state(), self.catalog().runtime, uv, ids, self.target
        )

    def check_updates(self, ids: Iterable[str] | None = None) -> list[Update]:
        """Available updates (uses the cached index when the server says nothing changed)."""
        plan = self.plan_update(ids)
        out = [self._update(c) for c in plan.changes]
        for rc in plan.runtime:
            out.append(
                Update(
                    rc.id,
                    Version.parse(rc.current) if rc.current else None,
                    Version.parse(rc.version),
                    "registry:official",
                    rc.url,
                    rc.id in runtime.LIVE,
                    "runtime",
                )
            )
        return out

    def _update(self, c: Change) -> Update:
        kind = c.release.manifest().kind
        return Update(
            c.id,
            c.current,
            c.version,
            c.release.source,
            c.release.url,
            kind in LIVE_KINDS,
            c.reason,
        )

    # ---- staging ------------------------------------------------------------------------

    def stage(self, plan: Plan, progress: StageProgress | None = None) -> StageResult:
        """Download, verify, unpack, build and check every change of ``plan``, beside the
        active versions. Successful ones are recorded as ``staged``."""
        result = StageResult()
        with self.lock:
            state = self.state()
            staged_now: dict[str, VersionRecord] = {}
            for change in plan.changes:
                mid = change.id
                broken = [r for r in change.release.manifest().requires if r in result.failed]
                if broken:
                    result.failed[mid] = f"requires {', '.join(broken)}, which failed"
                    continue
                try:
                    rec, warnings = self._stage_one(change, state, staged_now, progress)
                except (XfcError, OSError) as e:
                    log.error("staging %s failed: %s", change.release.ref, e)
                    result.failed[mid] = str(e)
                    continue
                result.warnings += warnings
                staged_now[mid] = rec
                m = state.get(mid)
                m.staged = rec
                if change.reason == "requested":
                    m.requested = True
                elif m.active is None:
                    m.requested = False
                state.save(self.root)
                result.staged.append(change.release.ref)
            for rc in plan.runtime:
                component = rc.id.split(".", 1)[1]
                if progress:
                    progress(rc.id, "download", None)
                try:
                    result.warnings += runtime.stage(self.root, self.http, self._uv_or_none(), rc)
                except (XfcError, OSError) as e:
                    log.error("staging %s failed: %s", rc.ref, e)
                    result.failed[rc.id] = str(e)
                    continue
                state.runtime_staged[component] = rc.version
                state.save(self.root)
                result.staged.append(rc.ref)
        return result

    def _uv_or_none(self) -> envs.Uv | None:
        try:
            return self.uv
        except EnvError:
            return None

    def _stage_one(
        self,
        change: Change,
        state: InstalledState,
        staged_now: dict[str, VersionRecord],
        progress: StageProgress | None,
    ) -> tuple[VersionRecord, list[str]]:
        rel = change.release
        mid = rel.id
        report = (
            (lambda stage, f=None: progress(mid, stage, f))
            if progress
            else (lambda stage, f=None: None)
        )
        dest = self.root.module_dir(mid, str(rel.version))
        current = state.modules.get(mid)
        referenced = current is not None and any(
            r is not None and not r.is_link and r.version == str(rel.version)
            for r in (current.active, current.previous, current.staged)
        )
        token = self._download_token(rel)
        # a dir nothing points to any more, but that a running instance still uses (gc keeps
        # it): never delete or rewrite it under that instance
        if not referenced and dest.is_dir():
            referenced = any(
                inst.versions.get(mid) == str(rel.version) for inst in live_instances(self.root)
            )

        if referenced and dest.is_dir() and not fetch.is_incomplete(dest):
            path = None  # the version dir is still there (e.g. the previous version): reuse it
        else:
            report("download")
            path = fetch.download(
                rel,
                self.root,
                self.http,
                token,
                (lambda done, total: report("download", done / total if total else None)),
            )
            report("verify")
            if self.config.get("verify_attestations"):
                fetch.verify_attestation(path, rel)
            fetch.check_archive(path, rel)
            if dest.exists():
                if referenced:
                    raise ManagerError(f"{dest} is in use and incomplete; run repair first")
                shutil.rmtree(dest)  # a leftover nobody points to
            report("extract")
            fetch.unpack(path, dest, rel)
        try:
            report("venv")
            if path is not None:
                self.uv.build_venv(dest, self.root.runtime_python())
            report("probe")
            warnings = self._check(mid, str(rel.version), dest, state, staged_now)
        except BaseException:
            if path is not None:
                shutil.rmtree(dest, ignore_errors=True)
            raise
        fetch.mark_complete(dest)
        rec = VersionRecord(
            version=str(rel.version),
            source=rel.source,
            repo=rel.repo,
            tag=rel.tag,
            sha256=rel.zip.sha256,
            lock=envs.lock_hash(dest),
            installed_at=now(),
        )
        return rec, warnings

    def _download_token(self, rel: Release) -> str | None:
        """The source's own token, else the default GitHub token, but that only for a GitHub
        URL (or the configured GitHub API): any registry index can set ``api_url``."""
        token = resolve_token(rel.token_ref, self.root)
        if token:
            return token
        url = rel.zip.api_url
        api = self.github_api.rstrip("/") + "/"
        if url and (_is_github(url) or url.startswith(api)):
            return self._default_token()
        return None

    def _trial_snapshot(
        self, state: InstalledState, staged_now: dict[str, VersionRecord]
    ) -> Snapshot:
        records = {}
        for mid, m in state.modules.items():
            rec = staged_now.get(mid) or m.active
            if rec is not None:
                records[mid] = ModuleRecord(mid, rec.version, rec.source, self._dir(mid, rec))
        for mid, rec in staged_now.items():
            records[mid] = ModuleRecord(mid, rec.version, rec.source, self._dir(mid, rec))
        return Snapshot(self.root, records)

    def _check(
        self,
        mid: str,
        version: str,
        module_dir: Path,
        state: InstalledState,
        staged_now: dict[str, VersionRecord],
    ) -> list[str]:
        """Import the staged version in a fresh process (boot's ``check`` mode), with the
        versions it would run with. A converter is also probed; an unavailable converter (e.g.
        a missing program) is only a warning."""
        rec = VersionRecord(version, "staging")
        trial = self._trial_snapshot(state, {**staged_now, mid: rec})
        trial.modules[mid] = ModuleRecord(mid, version, "staging", module_dir)
        warnings: list[str] = []
        with tempfile.TemporaryDirectory(dir=self._tmp_dir()) as tmp:
            snap_file = trial.write(Path(tmp) / "snapshot.json")
            python = self.root.runtime_python()
            cmd = boot.command(python, "check", f"{mid}@{version}")
            if mid == "xfc.core":  # check a new core with its own boot code
                cmd[4] = str(module_dir / "src")
            env = {**os.environ, "XFC_ROOT": str(self.root.path), "XFC_SNAPSHOT": str(snap_file)}
            env.pop("PYTHONPATH", None)
            try:
                proc = subprocess.run(
                    cmd, env=env, capture_output=True, text=True, timeout=CHECK_TIMEOUT
                )
            except subprocess.TimeoutExpired:
                raise ManagerError(
                    f"{mid}@{version} doesn't start: no answer within {CHECK_TIMEOUT} s"
                ) from None
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
                raise ManagerError(f"{mid}@{version} doesn't start: " + " / ".join(detail))
            modules = ModuleSet.load(trial)
            module = modules.modules.get(mid)
            if module is not None and module.manifest.kind == "converter":
                from xfc_core.host import WorkerHandle

                handle = WorkerHandle(module, self.root, snap_file, python)
                try:
                    handle.start()
                    avail = handle.probe()
                finally:
                    handle.stop()
                if not avail.ok:
                    warnings.append(f"{mid}@{version} is installed but unavailable: {avail.reason}")
        return warnings

    def _tmp_dir(self) -> Path:
        d = self.root.path / "cache" / "manager"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---- activation ---------------------------------------------------------------------

    def activate(self, ids: Iterable[str] | None = None, live_ok: bool = False) -> ActivateResult:
        """Make staged versions active. With other instances running, only converters,
        formats and libraries are activated, and only with ``live_ok``; the rest stay staged
        (the launcher activates them at the next start)."""
        result = ActivateResult()
        with self.lock:
            state = self.state()
            wanted = [mid for mid, m in state.modules.items() if m.staged]
            if ids is not None:
                ids = set(ids)
                wanted = [mid for mid in wanted if mid in ids]
            for mid in list(wanted):
                m = state.modules[mid]
                if m.pinned and m.staged is not None and m.staged.version != m.pinned:
                    wanted.remove(mid)
                    result.deferred[mid] = f"pinned at {m.pinned} (unpin it to update)"
            others = others_running(self.root)
            kinds = {mid: self._kind(mid, state.modules[mid].staged) for mid in wanted}
            for mid in wanted:
                if others and (not live_ok or kinds[mid] not in LIVE_KINDS):
                    result.deferred[mid] = f"{len(others)} other XFileConverter instance(s) running"
            todo = [m for m in wanted if m not in result.deferred]
            # never activate a module whose requirements wouldn't hold afterwards
            changed = True
            while changed:
                changed = False
                after = {
                    mid: (m.staged if mid in todo else m.active) for mid, m in state.modules.items()
                }
                for mid in list(todo):
                    problem = self._unmet(mid, after, state)
                    if problem:
                        todo.remove(mid)
                        result.deferred[mid] = problem
                        changed = True
            rt_done = self._activate_runtime(state, ids, live_ok, others, result)
            for mid in todo:
                m = state.modules[mid]
                assert m.staged is not None
                self._backup_config(mid, m.active, m.staged)
                if m.active is not None and not m.active.is_link:
                    m.previous = m.active
                m.active, m.staged = m.staged, None
                m.active.activated_at = now()
                result.activated.append(f"{mid}@{m.active.version}")
            if todo or rt_done:
                state.save(self.root)
                self._after_activation(state, todo)
        return result

    def _activate_runtime(
        self,
        state: InstalledState,
        ids: set[str] | None,
        live_ok: bool,
        others: list[Any],
        result: ActivateResult,
    ) -> bool:
        done = False
        for component in list(state.runtime_staged):
            rid = f"runtime.{component}"
            if ids is not None and rid not in ids:
                continue
            if others and (not live_ok or rid not in runtime.LIVE):
                result.deferred[rid] = f"{len(others)} other XFileConverter instance(s) running"
                continue
            try:
                version = runtime.activate(self.root, state, component)
            except (XfcError, OSError) as e:
                log.error("activating %s failed: %s", rid, e)
                result.deferred[rid] = str(e)
                continue
            result.activated.append(f"{rid}@{version}")
            done = True
        return done

    def _kind(self, mid: str, rec: VersionRecord | None) -> str:
        if rec is None:
            return ""
        try:
            return load_manifest(self._dir(mid, rec)).kind
        except ManifestError:
            return ""

    def _unmet(
        self, mid: str, after: dict[str, VersionRecord | None], state: InstalledState
    ) -> str | None:
        rec = after.get(mid)
        if rec is None:
            return None
        try:
            requires = load_manifest(self._dir(mid, rec)).requires
        except ManifestError as e:
            return str(e)
        for req, spec in requires.items():
            other = after.get(req)
            if other is None:
                return f"requires {req}, which is not installed"
            if not spec.contains(Version.parse(other.version), prereleases=True):
                return f"requires {req} {spec}, {other.version} would be active"
        for other_id, other in after.items():
            if other is None or other_id == mid:
                continue
            try:
                spec = load_manifest(self._dir(other_id, other)).requires.get(mid)
            except ManifestError:
                continue
            if spec is not None and not spec.contains(Version.parse(rec.version), prereleases=True):
                return f"{other_id} {other.version} requires {mid} {spec}"
        return None

    def _backup_config(self, mid: str, active: VersionRecord | None, staged: VersionRecord) -> None:
        """M8: keep the config as the old version wrote it when the new one raises the
        config schema (core migrates on first load and refuses newer files)."""
        if active is None or not self.root.config_file(mid).exists():
            return
        try:
            old = load_manifest(self._dir(mid, active)).config
            new = load_manifest(self._dir(mid, staged)).config
        except ManifestError:
            return
        old_v = old.schema_version if old else 1
        new_v = new.schema_version if new else 1
        if new_v > old_v:
            self.root.config_backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(
                self.root.config_file(mid),
                self.root.config_backup_dir / f"{mid}@{active.version}.toml",
            )

    def _after_activation(self, state: InstalledState, ids: list[str]) -> None:
        from .launchfile import write_launchers

        write_launchers(self.root, state)

    # ---- one-call operations ------------------------------------------------------------

    def install(
        self, specs: Iterable[str], progress: StageProgress | None = None
    ) -> tuple[Plan, StageResult, ActivateResult]:
        plan = self.plan_install(specs)
        staged = self.stage(plan, progress)
        ids = [r.split("@")[0] for r in staged.staged]
        return plan, staged, self.activate(ids, live_ok=True)

    def update(
        self, ids: Iterable[str] | None = None, progress: StageProgress | None = None
    ) -> tuple[Plan, StageResult, ActivateResult]:
        plan = self.plan_update(ids)
        staged = self.stage(plan, progress)
        done = [r.split("@")[0] for r in staged.staged]
        return plan, staged, self.activate(done, live_ok=True)

    def uninstall(self, ids: Iterable[str], purge: bool = False, force: bool = False) -> list[str]:
        """Remove modules (and dependencies nothing needs any more). Their files are deleted
        by ``gc`` once no instance uses them."""
        ids = list(ids)
        with self.lock:
            state = self.state()
            for mid in ids:
                if mid in CORE_IDS:
                    raise ManagerError(f"{mid} can't be uninstalled")
                if mid not in state.modules or not state.modules[mid].active:
                    raise ManagerError(f"{mid} is not installed")
            installed = self._installed(state)
            dependants = {
                mid: sorted(o for o, i in installed.items() if mid in i.requires and o not in ids)
                for mid in ids
            }
            blocked = {k: v for k, v in dependants.items() if v}
            if blocked and not force:
                detail = "; ".join(f"{k} is required by {', '.join(v)}" for k, v in blocked.items())
                raise ManagerError(f"{detail} (use --force to remove it anyway)")
            removed = list(ids)
            remaining = {k: v for k, v in installed.items() if k not in removed}
            while True:  # dependencies that were installed only for the removed modules
                needed = {r for i in remaining.values() for r in i.requires}
                extra = [
                    mid
                    for mid in remaining
                    if not state.modules[mid].requested
                    and mid not in needed
                    and mid not in CORE_IDS
                ]
                if not extra:
                    break
                removed += extra
                remaining = {k: v for k, v in remaining.items() if k not in extra}
            for mid in removed:
                del state.modules[mid]
                if purge:
                    self.root.config_file(mid).unlink(missing_ok=True)
                    shutil.rmtree(self.root.data_dir(mid), ignore_errors=True)
            state.save(self.root)
        return removed

    def rollback(self, module_id: str) -> str:
        """Go back to the previous version; the version rolled back from becomes previous and
        the module is pinned (``unpin`` lifts that). Returns the now-active version."""
        with self.lock:
            state = self.state()
            m = state.modules.get(module_id)
            if m is None or m.active is None:
                raise ManagerError(f"{module_id} is not installed")
            prev = m.previous
            if prev is None:
                raise ManagerError(f"{module_id} has no previous version to go back to")
            prev_dir = self._dir(module_id, prev)
            if not prev_dir.is_dir() or fetch.is_incomplete(prev_dir):
                raise ManagerError(f"the previous version's files ({prev_dir}) are gone")
            after = {mid: o.active for mid, o in state.modules.items()}
            after[module_id] = prev
            problem = self._unmet(module_id, after, state)
            if problem:
                raise ManagerError(f"can't roll back {module_id} to {prev.version}: {problem}")
            if self._kind(module_id, m.active) not in LIVE_KINDS and others_running(self.root):
                raise BusyError(f"close the other XFileConverter windows to roll back {module_id}")
            backup = self.root.config_backup_dir / f"{module_id}@{prev.version}.toml"
            if backup.exists():
                shutil.copy2(backup, self.root.config_file(module_id))
            prev.activated_at = None  # a rollback is no new update to offer a rollback for
            m.active, m.previous = prev, m.active
            m.staged = None  # a staged update would undo the rollback at the next start
            m.pinned = prev.version
            state.save(self.root)
            self._after_activation(state, [module_id])
            return prev.version

    def pin(self, module_id: str, version: str | None = None) -> str:
        """Hold ``module_id`` at its active version. ``version``, if given, must be the active
        one: to hold another version, install it first (``install id@VERSION``)."""
        with self.lock:
            state = self.state()
            m = state.modules.get(module_id)
            if m is None or m.active is None:
                raise ManagerError(f"{module_id} is not installed")
            if version:
                try:
                    wanted = Version.parse(version)
                except VersionError:
                    raise ManagerError(f"{version!r} is not a version") from None
                if wanted != Version.parse(m.active.version):
                    first = "unpin it, " if m.pinned else ""
                    raise ManagerError(
                        f"{module_id} {m.active.version} is active, not {version}: {first}"
                        f"install {module_id}@{version} first, then pin it"
                    )
            m.pinned = m.active.version
            state.save(self.root)
            return m.pinned

    def unpin(self, module_id: str) -> None:
        with self.lock:
            state = self.state()
            m = state.modules.get(module_id)
            if m is None:
                raise ManagerError(f"{module_id} is not installed")
            m.pinned = None
            state.save(self.root)

    def set_channel(self, module_id: str, channel: str | None) -> None:
        if channel not in (None, "stable", "beta"):
            raise ManagerError("channel must be stable or beta")
        with self.lock:
            state = self.state()
            if module_id not in state.modules:
                raise ManagerError(f"{module_id} is not installed")
            state.modules[module_id].channel = channel
            state.save(self.root)

    def link(self, path: Path | str) -> str:
        """Use a repo checkout as a module (editable development install)."""
        directory = Path(path).resolve()
        try:
            manifest = load_manifest(directory)
        except ManifestError as e:
            raise ManagerError(f"{directory} is not a module: {e}") from None
        with self.lock:
            state = self.state()
            m = state.get(manifest.id)
            if m.active is not None and not m.active.is_link:
                m.previous = m.active
            m.active = VersionRecord(
                str(manifest.version), "path", path=self.root.relative(directory)
            )
            m.staged = None
            state.save(self.root)
        return manifest.ref

    def unlink(self, module_id: str) -> str | None:
        """Stop using a linked checkout; the version installed before it comes back, if any."""
        with self.lock:
            state = self.state()
            m = state.modules.get(module_id)
            if m is None or m.active is None or not m.active.is_link:
                raise ManagerError(f"{module_id} is not linked")
            if m.previous is not None:
                m.active, m.previous = m.previous, None
                restored = m.active.version
            else:
                del state.modules[module_id]
                restored = None
            state.save(self.root)
            return restored

    # ---- maintenance --------------------------------------------------------------------

    def verify(self) -> list[str]:
        problems = []
        state = self.state()
        for mid, m in sorted(state.modules.items()):
            for label, rec in (("active", m.active), ("staged", m.staged)):
                if rec is None:
                    continue
                d = self._dir(mid, rec)
                where = f"{mid}@{rec.version} ({label})"
                if not d.is_dir():
                    problems.append(f"{where}: {d} is missing")
                    continue
                if fetch.is_incomplete(d):
                    problems.append(f"{where}: unfinished installation")
                try:
                    manifest = load_manifest(d)
                except ManifestError as e:
                    problems.append(f"{where}: {e}")
                    continue
                if (manifest.id, str(manifest.version)) != (mid, rec.version):
                    problems.append(f"{where}: {d} contains {manifest.ref}")
                if not rec.is_link and manifest.dependencies and not (d / ".venv").is_dir():
                    problems.append(f"{where}: its Python environment is missing")
        if state.runtime and not self.root.runtime_dir_for(state.runtime).is_dir():
            problems.append(f"the Python runtime {state.runtime} is missing")
        return problems

    def repair(self) -> list[str]:
        """Fix what can be fixed without downloading modules: unfinished installs, staged
        versions whose files are gone, missing venvs, and the stored root path."""
        actions = []
        with self.lock:
            state = self.state()
            for mid, m in state.modules.items():
                if m.staged is not None:
                    d = self._dir(mid, m.staged)
                    if not d.is_dir() or fetch.is_incomplete(d):
                        actions.append(f"dropped the unfinished staged {mid}@{m.staged.version}")
                        m.staged = None
                if m.active is not None and not m.active.is_link:
                    d = self._dir(mid, m.active)
                    if d.is_dir() and envs.project_dependencies(d) and not (d / ".venv").exists():
                        self.uv.build_venv(d, self.root.runtime_python())
                        actions.append(f"rebuilt the environment of {mid}@{m.active.version}")
            for component, version in list(state.runtime_staged.items()):
                files = (
                    [self.root.runtime_dir_for(version)]
                    if component == "python"
                    else [runtime.staged_file(self.root, "uv", version)]
                    if component == "uv"
                    else [runtime.staged_file(self.root, runtime.STUB_NAMES[0], version)]
                )
                if not all(f.exists() for f in files):
                    del state.runtime_staged[component]
                    actions.append(f"dropped the unfinished staged runtime.{component}@{version}")
            for d in self._version_dirs():
                if fetch.is_incomplete(d) and not self._referenced(d, state):
                    shutil.rmtree(d, ignore_errors=True)
                    actions.append(f"removed the unfinished {self.root.relative(d)}")
            if state.last_root != str(self.root.path):
                if state.last_root:
                    actions.append(f"the root moved from {state.last_root}")
                state.save(self.root)
            elif actions:
                state.save(self.root)
        return actions

    def _gc_runtime(self, state: InstalledState) -> list[str]:
        """Python runtimes nothing uses, staged runtime files nothing refers to, ``*.old``."""
        removed = []
        if not self.root.runtime_dir.is_dir():
            return removed
        live = live_instances(self.root)
        unknown = any(i.python is None for i in live)  # an older core: keep every runtime
        keep = {state.runtime, state.runtime_staged.get("python")}
        for d in self.root.runtime_dir.glob("python-*"):
            if not d.is_dir() or d.name.removeprefix("python-") in keep or unknown:
                continue
            if any(i.uses_path(d.resolve()) for i in live):
                continue
            try:
                shutil.rmtree(d)
                removed.append(self.root.relative(d))
            except OSError as e:
                log.info("gc: can't remove %s yet: %s", d, e)
        staged = {
            runtime.staged_file(self.root, name, v).name
            for comp, v in state.runtime_staged.items()
            for name in (("uv",) if comp == "uv" else runtime.STUB_NAMES)
        }
        for f in self.root.runtime_dir.glob("*.staged"):
            if f.name not in staged:
                f.unlink(missing_ok=True)
                removed.append(self.root.relative(f))
        removed += runtime.remove_old_files(self.root)
        return removed

    def _version_dirs(self) -> list[Path]:
        if not self.root.modules_dir.is_dir():
            return []
        return sorted(p for p in self.root.modules_dir.glob("*/*/*") if p.is_dir())

    def _referenced(self, d: Path, state: InstalledState) -> bool:
        for mid, m in state.modules.items():
            for rec in (m.active, m.staged, m.previous):
                if rec is not None and not rec.is_link and self._dir(mid, rec) == d:
                    return True
        return False

    def gc(self, prune_uv_cache: bool = True) -> list[str]:
        """Delete version dirs nothing uses (not active, staged or previous, and not used by a
        live instance), unused downloads and, optionally, stale uv cache entries."""
        removed = []
        with self.lock:
            state = self.state()
            in_use = set()
            for inst in live_instances(self.root):
                in_use |= {(mid, v) for mid, v in inst.versions.items()}
            for d in self._version_dirs():
                kind, name, version = d.parts[-3:]
                mid = f"{kind}.{name}"
                if self._referenced(d, state) or (mid, version) in in_use:
                    continue
                try:
                    shutil.rmtree(d)
                    removed.append(self.root.relative(d))
                except OSError as e:  # Windows: still open somewhere; next time
                    log.info("gc: can't remove %s yet: %s", d, e)
            keep = {
                rec.sha256
                for m in state.modules.values()
                for rec in (m.active, m.staged, m.previous)
                if rec is not None and rec.sha256
            }
            if self.root.downloads_dir.is_dir():
                for f in self.root.downloads_dir.iterdir():
                    if f.name.removesuffix(".zip").removesuffix(".part") not in keep:
                        f.unlink(missing_ok=True)
                        removed.append(self.root.relative(f))
            removed += self._gc_runtime(state)
            if self.root.modules_dir.is_dir():  # empty <kind>/<name>/ and <kind>/ dirs
                for pattern in ("*/*", "*"):
                    for d in self.root.modules_dir.glob(pattern):
                        if d.is_dir() and not any(d.iterdir()):
                            d.rmdir()
        if prune_uv_cache:
            try:
                self.uv.cache_prune()
            except ManagerError as e:
                log.info("gc: uv cache not pruned: %s", e)
        return removed


def describe_plan(plan: Plan) -> list[str]:
    lines = []
    for c in plan.changes:
        cur = f"{c.current} → " if c.current else ""
        lines.append(f"{c.id}: {cur}{c.version} ({c.reason})")
    for rc in plan.runtime:
        cur = f"{rc.current} → " if rc.current else ""
        lines.append(f"{rc.id}: {cur}{rc.version} (runtime)")
    for mid, why in plan.held_back.items():
        lines.append(f"{mid}: held back ({why})")
    return lines


__all__ = [
    "ActivateResult",
    "Manager",
    "ModuleInfo",
    "StageResult",
    "Update",
    "describe_plan",
    "parse_spec",
]
