from __future__ import annotations

from typing import Any

import pytest
from builders import pyproject
from xfc_core.manifest import Manifest, kind_of_id
from xfc_core.versions import SpecifierSet, Version

from xfc_manager.errors import ResolveError
from xfc_manager.index import Asset, ModuleEntry, Release, RemoteCatalog
from xfc_manager.resolver import Context, Installed, Resolver

CTX = Context("linux", Version.parse("3.13.5"))


class Cat:
    """An in-memory catalog: ``cat.add("conv.a", "1.0.0", requires={...})``."""

    def __init__(self) -> None:
        self.catalog = RemoteCatalog()

    def add(self, module_id: str, version: str, **kw: Any) -> Cat:
        m = Manifest.from_dict(pyproject(module_id, version, **kw))
        entry = self.catalog.modules.setdefault(
            module_id, ModuleEntry(module_id, kind_of_id(module_id) or "", "o/r", "registry:t")
        )
        v = Version.parse(version)
        entry.releases.append(
            Release(
                module_id,
                v,
                f"v{version}",
                v.is_prerelease,
                "",
                "registry:t",
                "o/r",
                {"module.zip": Asset("module.zip", "u", sha256="x")},
                _manifest=m,
            )
        )
        entry.releases.sort(key=lambda r: r.version, reverse=True)
        return self


def inst(module_id: str, version: str, requires: dict[str, str] | None = None, **kw) -> Installed:  # type: ignore[no-untyped-def]
    reqs = {k: SpecifierSet(v) for k, v in (requires or {}).items()}
    return Installed(module_id, Version.parse(version), reqs, **kw)


def summary(plan) -> dict[str, tuple[str, str]]:  # type: ignore[no-untyped-def]
    return {c.id: (str(c.version), c.reason) for c in plan.changes}


def base() -> Cat:
    return Cat().add("xfc.core", "1.0.0").add("xfc.core", "1.1.0")


CORE = inst("xfc.core", "1.0.0")


def test_install_with_dependencies_in_order() -> None:
    cat = base()
    cat.add("fmt.raster", "1.0.0").add("fmt.raster", "1.2.0")
    cat.add("conv.a", "2.0.0", requires={"fmt.raster": ">=1.1,<2", "xfc.core": ">=1"})
    plan = Resolver(cat.catalog, {"xfc.core": CORE}, CTX).resolve(install={"conv.a": None})
    assert summary(plan) == {
        "fmt.raster": ("1.2.0", "dependency"),
        "conv.a": ("2.0.0", "requested"),
    }
    assert [c.id for c in plan.changes] == ["fmt.raster", "conv.a"]
    assert not plan.held_back


def test_installed_module_not_reinstalled() -> None:
    cat = base().add("conv.a", "1.0.0").add("conv.a", "1.1.0")
    installed = {"xfc.core": CORE, "conv.a": inst("conv.a", "1.0.0", {"xfc.core": ">=0"})}
    r = Resolver(cat.catalog, installed, CTX)
    assert not r.resolve(install={"conv.a": None})
    plan = r.resolve(install={"conv.a": SpecifierSet("==1.1.0")})
    assert summary(plan) == {"conv.a": ("1.1.0", "requested")}


def test_update_newest_and_channel() -> None:
    cat = base().add("conv.a", "1.0.0").add("conv.a", "1.1.0").add("conv.a", "1.2.0b1")
    installed = {"xfc.core": CORE, "conv.a": inst("conv.a", "1.0.0", {"xfc.core": ">=0"})}
    plan = Resolver(cat.catalog, installed, CTX).resolve(update=["conv.a"])
    assert summary(plan) == {"conv.a": ("1.1.0", "update")}
    beta = Context("linux", CTX.python, channels={"conv.a": "beta"})
    plan = Resolver(cat.catalog, installed, beta).resolve(update=["conv.a"])
    assert summary(plan) == {"conv.a": ("1.2.0b1", "update")}


def test_update_everything() -> None:
    cat = base().add("conv.a", "1.0.0").add("conv.a", "1.1.0")
    installed = {"xfc.core": CORE, "conv.a": inst("conv.a", "1.0.0", {"xfc.core": ">=0"})}
    plan = Resolver(cat.catalog, installed, CTX).resolve(update=list(installed))
    assert summary(plan) == {"xfc.core": ("1.1.0", "update"), "conv.a": ("1.1.0", "update")}


def test_dependant_updated_together() -> None:
    cat = base()
    cat.add("fmt.raster", "1.0.0").add("fmt.raster", "2.0.0")
    cat.add("conv.a", "1.0.0", requires={"fmt.raster": ">=1,<2"})
    cat.add("conv.a", "1.1.0", requires={"fmt.raster": ">=2,<3"})
    installed = {
        "xfc.core": CORE,
        "fmt.raster": inst("fmt.raster", "1.0.0"),
        "conv.a": inst("conv.a", "1.0.0", {"fmt.raster": ">=1,<2"}),
    }
    plan = Resolver(cat.catalog, installed, CTX).resolve(update=["fmt.raster"])
    assert summary(plan) == {
        "fmt.raster": ("2.0.0", "update"),
        "conv.a": ("1.1.0", "dependant"),
    }


def test_held_back_with_reason() -> None:
    cat = base()
    cat.add("fmt.raster", "1.0.0").add("fmt.raster", "1.5.0").add("fmt.raster", "2.0.0")
    cat.add("conv.a", "1.0.0", requires={"fmt.raster": ">=1,<2"})  # no newer conv.a
    installed = {
        "xfc.core": CORE,
        "fmt.raster": inst("fmt.raster", "1.0.0"),
        "conv.a": inst("conv.a", "1.0.0", {"fmt.raster": ">=1,<2"}),
    }
    plan = Resolver(cat.catalog, installed, CTX).resolve(update=["fmt.raster"])
    assert summary(plan) == {"fmt.raster": ("1.5.0", "update")}
    assert plan.held_back == {"fmt.raster": "conv.a 1.0.0 requires fmt.raster >=1,<2"}


def test_two_converters_conflict_on_format() -> None:
    cat = base()
    cat.add("fmt.raster", "1.0.0").add("fmt.raster", "2.0.0")
    cat.add("conv.a", "1.0.0", requires={"fmt.raster": ">=2"})
    installed = {
        "xfc.core": CORE,
        "fmt.raster": inst("fmt.raster", "1.0.0", pinned=True),
        "conv.b": inst("conv.b", "1.0.0", {"fmt.raster": "<2"}),
    }
    with pytest.raises(ResolveError, match="requires fmt.raster >=2"):
        Resolver(cat.catalog, installed, CTX).resolve(install={"conv.a": None})


def test_backtracks_to_older_release() -> None:
    cat = base()
    cat.add("fmt.raster", "1.0.0")
    cat.add("conv.a", "1.0.0", requires={"fmt.raster": ">=1,<2"})
    cat.add("conv.a", "2.0.0", requires={"fmt.raster": ">=2"})  # needs a raster that doesn't exist
    plan = Resolver(cat.catalog, {"xfc.core": CORE}, CTX).resolve(install={"conv.a": None})
    assert summary(plan) == {
        "fmt.raster": ("1.0.0", "dependency"),
        "conv.a": ("1.0.0", "requested"),
    }
    assert "conv.a" in plan.held_back


def test_pinned_and_linked_never_change() -> None:
    cat = base().add("conv.a", "1.0.0").add("conv.a", "2.0.0")
    for flag in ("pinned", "linked"):
        installed = {"xfc.core": CORE, "conv.a": inst("conv.a", "1.0.0", **{flag: True})}
        r = Resolver(cat.catalog, installed, CTX)
        assert not r.resolve(update=["conv.a"])
        with pytest.raises(ResolveError, match=flag):
            r.resolve(install={"conv.a": SpecifierSet("==2.0.0")})


def test_core_update_respects_installed_ranges() -> None:
    cat = Cat().add("xfc.core", "1.0.0").add("xfc.core", "2.0.0")
    cat.add("conv.a", "1.0.0", requires={"xfc.core": ">=1,<2"})
    installed = {
        "xfc.core": CORE,
        "conv.a": inst("conv.a", "1.0.0", {"xfc.core": ">=1,<2"}),
    }
    plan = Resolver(cat.catalog, installed, CTX).resolve(update=["xfc.core"])
    assert not plan
    assert plan.held_back == {"xfc.core": "conv.a 1.0.0 requires xfc.core >=1,<2"}


def test_platform_and_python_filters() -> None:
    cat = base()
    cat.add("conv.win", "1.0.0", platforms=["windows"])
    cat.add("conv.new", "1.0.0", requires_python=">=3.14")
    r = Resolver(cat.catalog, {"xfc.core": CORE}, CTX)
    with pytest.raises(ResolveError, match="doesn't support linux"):
        r.resolve(install={"conv.win": None})
    with pytest.raises(ResolveError, match="needs Python >=3.14"):
        r.resolve(install={"conv.new": None})
    with pytest.raises(ResolveError, match="not in any registry"):
        r.resolve(install={"conv.nothing": None})
    with pytest.raises(ResolveError, match="not installed"):
        r.resolve(update=["conv.win"])


def test_prerelease_only_on_beta() -> None:
    cat = base().add("conv.a", "1.0.0b1")
    with pytest.raises(ResolveError, match="pre-release"):
        Resolver(cat.catalog, {"xfc.core": CORE}, CTX).resolve(install={"conv.a": None})
    beta = Context("linux", CTX.python, channel="beta")
    plan = Resolver(cat.catalog, {"xfc.core": CORE}, beta).resolve(install={"conv.a": None})
    assert summary(plan) == {"conv.a": ("1.0.0b1", "requested")}


def test_missing_requirement_skips_release() -> None:
    cat = base()
    cat.add("conv.a", "1.0.0")
    cat.add("conv.a", "2.0.0", requires={"lib.gone": ">=1"})
    plan = Resolver(cat.catalog, {"xfc.core": CORE}, CTX).resolve(install={"conv.a": None})
    assert summary(plan) == {"conv.a": ("1.0.0", "requested")}
    assert plan.held_back["conv.a"] == "conv.a 2.0.0 requires lib.gone, which is in no registry"


def test_existing_conflict_between_unchanged_modules_is_ignored() -> None:
    # e.g. a dev root whose linked checkouts disagree: updates of other modules still work
    cat = base().add("conv.a", "1.0.0").add("conv.a", "1.1.0")
    installed = {
        "xfc.core": inst("xfc.core", "0.1.0", linked=True),
        "xfc.manager": inst("xfc.manager", "0.1.0", {"xfc.core": ">=0.2"}, linked=True),
        "conv.a": inst("conv.a", "1.0.0", {"xfc.core": ">=0"}),
    }
    plan = Resolver(cat.catalog, installed, CTX).resolve(update=["conv.a"])
    assert summary(plan) == {"conv.a": ("1.1.0", "update")}
    # but a change must not create a new violation
    cat.add("conv.a", "1.2.0", requires={"xfc.core": ">=0.5"})
    plan = Resolver(cat.catalog, installed, CTX).resolve(update=["conv.a"])
    assert summary(plan) == {"conv.a": ("1.1.0", "update")}
    assert "conv.a" in plan.held_back
