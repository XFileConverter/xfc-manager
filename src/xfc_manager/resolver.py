"""Choose module versions (DESIGN.md §5).

Formats, libraries, core and the manager exist in exactly **one** active version per root, so the
``requires`` of every module that is active afterwards must hold at the same time, for changed
and unchanged modules alike. The search is depth-first, newest first, with backtracking; the
module graph is small, so that is plenty.

Order of the search, which decides the preferences:
1. modules that can't change (pinned, linked, or not part of the request and with nothing newer);
2. the modules asked for (newest first);
3. other installed modules: their current version first, then newer ones, so an update that
   breaks a dependant first tries to update the dependant too (``with_dependants``) and is only
   held back when that is impossible;
4. missing requirements, added as they are discovered (newest first).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from xfc_core.errors import VersionError
from xfc_core.versions import SpecifierSet, Version

from .errors import IntegrityError, ResolveError
from .index import Release, RemoteCatalog

MAX_STEPS = 20_000


@dataclass(frozen=True)
class Installed:
    """An active module as the resolver sees it."""

    id: str
    version: Version
    requires: Mapping[str, SpecifierSet]
    pinned: bool = False
    linked: bool = False


@dataclass(frozen=True)
class Context:
    platform: str  # linux | macos | windows
    python: Version  # the runtime's version
    channel: str = "stable"  # default channel
    channels: Mapping[str, str] = field(default_factory=dict)  # per-module channel


@dataclass(frozen=True)
class Change:
    id: str
    release: Release
    current: Version | None  # None: a new module
    reason: str  # "requested" | "update" | "dependency" | "dependant"

    @property
    def version(self) -> Version:
        return self.release.version


@dataclass
class Plan:
    changes: list[Change] = field(default_factory=list)  # requirements before dependants
    held_back: dict[str, str] = field(default_factory=dict)  # id -> why it isn't newer
    runtime: list[Any] = field(default_factory=list)  # runtime.RuntimeChange: uv, python, stub

    def __bool__(self) -> bool:
        return bool(self.changes or self.runtime)

    def get(self, module_id: str) -> Change | None:
        return next((c for c in self.changes if c.id == module_id), None)


@dataclass(frozen=True)
class _Keep:
    """The installed version, unchanged."""

    inst: Installed

    @property
    def version(self) -> Version:
        return self.inst.version

    @property
    def requires(self) -> Mapping[str, SpecifierSet]:
        return self.inst.requires


@dataclass(frozen=True)
class _Pick:
    release: Release

    @property
    def version(self) -> Version:
        return self.release.version

    @property
    def requires(self) -> Mapping[str, SpecifierSet]:
        return self.release.manifest().requires


_Choice = _Keep | _Pick


def _ok(spec: SpecifierSet, version: Version) -> bool:
    return spec.contains(version, prereleases=True)


class Resolver:
    def __init__(
        self, catalog: RemoteCatalog, installed: Mapping[str, Installed], context: Context
    ) -> None:
        self.catalog = catalog
        self.installed = dict(installed)
        self.ctx = context
        self._eligible: dict[str, list[Release]] = {}
        self.rejected: dict[str, list[str]] = {}  # id -> why releases were skipped

    # ---- candidates ---------------------------------------------------------------------

    def eligible(self, module_id: str) -> list[Release]:
        """Releases of ``module_id`` usable here (platform, Python, channel), newest first."""
        if module_id in self._eligible:
            return self._eligible[module_id]
        entry = self.catalog.get(module_id)
        out: list[Release] = []
        reasons = self.rejected.setdefault(module_id, [])
        if entry is not None:
            channel = self.ctx.channels.get(module_id) or entry.channel or self.ctx.channel
            for rel in entry.releases:
                if rel.prerelease and channel != "beta":
                    reasons.append(f"{rel.version} is a pre-release (channel {channel})")
                    continue
                try:
                    m = rel.manifest()
                except IntegrityError as e:
                    reasons.append(str(e))
                    continue
                if m.kind != entry.kind:
                    reasons.append(f"{rel.version} is a {m.kind} module, not {entry.kind}")
                    continue
                if m.platforms and self.ctx.platform not in m.platforms:
                    reasons.append(f"{rel.version} doesn't support {self.ctx.platform}")
                    continue
                if m.requires_python and not _python_ok(m.requires_python, self.ctx.python):
                    reasons.append(
                        f"{rel.version} needs Python {m.requires_python} "
                        f"(the runtime is {self.ctx.python})"
                    )
                    continue
                out.append(rel)
        self._eligible[module_id] = out
        return out

    # ---- resolve ------------------------------------------------------------------------

    def resolve(
        self,
        *,
        install: Mapping[str, SpecifierSet | None] | None = None,
        update: Iterable[str] | None = None,
    ) -> Plan:
        """``install``: modules to add (optionally with a version constraint; an installed
        module is changed only when the constraint excludes its version). ``update``: installed
        modules to bring up to date. Everything else stays as it is unless a requirement
        forces a change."""
        install = dict(install or {})
        update_ids = set(update or ())
        for mid in install:
            if mid not in self.installed and self.catalog.get(mid) is None:
                raise ResolveError(f"{mid} is not in any registry or source")
        for mid in update_ids:
            if mid not in self.installed:
                raise ResolveError(f"{mid} is not installed")

        domains: dict[str, list[_Choice]] = {}
        reasons: dict[str, str] = {}
        fixed, wanted, others = [], [], []
        for mid, inst in sorted(self.installed.items()):
            keep: list[_Choice] = [_Keep(inst)]
            if inst.linked or inst.pinned:
                domains[mid] = keep
                fixed.append(mid)
                if mid in install and install[mid] and not _ok(install[mid], inst.version):
                    why = "linked" if inst.linked else "pinned"
                    raise ResolveError(f"{mid} is {why} at {inst.version}")
                continue
            newer: list[_Choice] = [
                _Pick(r) for r in self.eligible(mid) if r.version > inst.version
            ]
            if mid in install and install[mid] is not None and not _ok(install[mid], inst.version):
                spec = install[mid]
                domains[mid] = [_Pick(r) for r in self.eligible(mid) if _ok(spec, r.version)]
                wanted.append(mid)
                reasons[mid] = "requested"
            elif mid in update_ids:
                domains[mid] = newer + keep
                wanted.append(mid)
                reasons[mid] = "update"
            elif newer:
                domains[mid] = keep + newer
                others.append(mid)
                reasons[mid] = "dependant"
            else:
                domains[mid] = keep
                fixed.append(mid)
        for mid, spec in sorted(install.items()):
            if mid in self.installed:
                continue
            cands = [r for r in self.eligible(mid) if spec is None or _ok(spec, r.version)]
            domains[mid] = [_Pick(r) for r in cands]
            wanted.append(mid)
            reasons[mid] = "requested"
        for mid in wanted:
            if not domains[mid]:
                raise ResolveError(self._no_release(mid, install.get(mid)))

        order = fixed + wanted + others
        self._steps = 0
        result = self._search(order, 0, {}, domains, reasons)
        if result is None:
            raise ResolveError(self._explain_failure(wanted, domains))
        assign = result

        plan = Plan()
        for mid in self._dependency_order(assign):
            choice = assign[mid]
            if isinstance(choice, _Pick):
                current = self.installed[mid].version if mid in self.installed else None
                if current is not None and current == choice.version:
                    continue
                plan.changes.append(Change(mid, choice.release, current, reasons[mid]))
        for mid in wanted:
            best = domains[mid][0]
            chosen = assign[mid]
            if chosen.version < best.version:
                plan.held_back[mid] = self._why_not(mid, best, assign)
        return plan

    def _search(
        self,
        order: list[str],
        i: int,
        assign: dict[str, _Choice],
        domains: dict[str, list[_Choice]],
        reasons: dict[str, str],
    ) -> dict[str, _Choice] | None:
        if i == len(order):
            return dict(assign)
        mid = order[i]
        for choice in domains[mid]:
            self._steps += 1
            if self._steps > MAX_STEPS:
                raise ResolveError("too many combinations to try; install fewer modules at once")
            try:
                reqs = choice.requires
            except IntegrityError:
                continue
            if not self._consistent(mid, choice, reqs, assign):
                continue
            missing = [r for r in sorted(reqs) if r not in domains]
            if any(self.catalog.get(r) is None for r in missing):
                continue  # requires a module that exists nowhere
            assign[mid] = choice
            new_order = order
            if missing:
                new_order = order + missing
                for r in missing:
                    domains[r] = [_Pick(rel) for rel in self.eligible(r)]
                    reasons[r] = "dependency"
            found = self._search(new_order, i + 1, assign, domains, reasons)
            if found is not None:
                return found
            del assign[mid]
            for r in missing:
                del domains[r]
                reasons.pop(r, None)
        return None

    @staticmethod
    def _consistent(
        mid: str, choice: _Choice, reqs: Mapping[str, SpecifierSet], assign: dict[str, _Choice]
    ) -> bool:
        for other, oc in assign.items():
            if isinstance(choice, _Keep) and isinstance(oc, _Keep):
                continue  # both unchanged: a conflict that already exists isn't ours to block
            spec = oc.requires.get(mid)
            if spec is not None and not _ok(spec, choice.version):
                return False
            mine = reqs.get(other)
            if mine is not None and not _ok(mine, oc.version):
                return False
        return True

    def _dependency_order(self, assign: dict[str, _Choice]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()

        def visit(mid: str, path: tuple[str, ...]) -> None:
            if mid in seen or mid in path or mid not in assign:
                return
            for r in sorted(assign[mid].requires):
                visit(r, (*path, mid))
            seen.add(mid)
            out.append(mid)

        for mid in sorted(assign):
            visit(mid, ())
        return out

    # ---- explanations -------------------------------------------------------------------

    def _no_release(self, mid: str, spec: SpecifierSet | None) -> str:
        reasons = self.rejected.get(mid) or []
        what = f"{mid} {spec}" if spec else mid
        if not reasons:
            return f"no release of {what} is available"
        return f"no usable release of {what}: " + "; ".join(reasons[:5])

    def _why_not(self, mid: str, best: _Choice, assign: dict[str, _Choice]) -> str:
        for other, oc in sorted(assign.items()):
            spec = oc.requires.get(mid)
            if other != mid and spec is not None and not _ok(spec, best.version):
                return f"{other} {oc.version} requires {mid} {spec}"
        try:
            reqs = best.requires
        except IntegrityError as e:
            return str(e)
        for req, spec in sorted(reqs.items()):
            if req in assign and not _ok(spec, assign[req].version):
                return f"{mid} {best.version} requires {req} {spec}, not {assign[req].version}"
            if req not in assign and self.catalog.get(req) is None:
                return f"{mid} {best.version} requires {req}, which is in no registry"
        return f"{mid} {best.version} conflicts with other installed modules"

    def _explain_failure(self, wanted: list[str], domains: dict[str, list[_Choice]]) -> str:
        parts = []
        for mid in wanted:
            best = domains[mid][0]
            try:
                reqs = best.requires
            except IntegrityError as e:
                parts.append(str(e))
                continue
            for req, spec in sorted(reqs.items()):
                if req in self.installed and not _ok(spec, self.installed[req].version):
                    parts.append(
                        f"{mid} {best.version} requires {req} {spec}, "
                        f"{self.installed[req].version} is installed"
                    )
                elif req not in self.installed and not any(
                    _ok(spec, r.version) for r in self.eligible(req)
                ):
                    parts.append(f"{mid} {best.version} requires {req} {spec}: no such release")
            for other, inst in sorted(self.installed.items()):
                spec = inst.requires.get(mid)
                if spec is not None and not any(_ok(spec, c.version) for c in domains[mid]):
                    parts.append(f"{other} {inst.version} requires {mid} {spec}")
        detail = "; ".join(dict.fromkeys(parts)) or "the requirements of the modules conflict"
        return f"can't satisfy every module's requirements: {detail}"


def _python_ok(spec_text: str, python: Version) -> bool:
    try:
        return SpecifierSet(spec_text).contains(python, prereleases=True)
    except VersionError:
        return True  # a spelling we don't understand (e.g. '>=3.13.0.post1'): let uv decide
