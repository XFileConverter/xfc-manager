"""Create a root: layout, uv, the Python runtime, core, manager and the default modules
(DESIGN.md §8, M2)."""

from __future__ import annotations

from pathlib import Path

from xfc_core import config as core_config
from xfc_core.root import Root

from . import envs
from .errors import ManagerError
from .launch import write_launchers
from .manager import ActivateResult, Manager, StageProgress, StageResult, current_platform
from .resolver import Plan
from .state import InstalledState, ManagerLock

LAYOUT = ("runtime", "modules", "config", "data", "cache", "state", "logs")


def init_root(
    path: Path | str,
    *,
    registry: str | None = None,
    modules: list[str] | None = None,
    defaults: bool = True,
    uv: Path | None = None,
    progress: StageProgress | None = None,
    manager_factory=Manager,  # type: ignore[no-untyped-def]
) -> tuple[Plan, StageResult, ActivateResult, list[Path]]:
    root_path = Path(path).resolve()
    if root_path.exists() and any(root_path.iterdir()):
        if not (root_path / "state" / "installed.json").exists():
            raise ManagerError(f"{root_path} exists and is not empty")
    root_path.mkdir(parents=True, exist_ok=True)
    root = Root(root_path)
    for d in LAYOUT:
        (root.path / d).mkdir(exist_ok=True)

    envs.copy_uv_into(root, uv)
    with ManagerLock(root):
        state = InstalledState.load(root)
        if not state.runtime:
            state.runtime = envs.Uv(root).install_runtime()
            state.save(root)

    manager = manager_factory(root)
    if registry:
        if manager.manifest is None:
            raise ManagerError("can't store the registry URL: the manager's manifest is missing")
        core_config.save_config(root, manager.manifest, {"official_index": registry})
        manager = manager_factory(root)

    specs = ["xfc.core", "xfc.manager"]
    if defaults:
        platform = current_platform()
        for entry in manager.catalog().modules.values():
            if entry.default and (not entry.platforms or platform in entry.platforms):
                specs.append(entry.id)
    specs += modules or []
    plan, staged, activated = manager.install(dict.fromkeys(specs))
    if staged.failed:
        failed = "; ".join(f"{k}: {v}" for k, v in staged.failed.items())
        raise ManagerError(f"some modules could not be installed: {failed}")
    launchers = write_launchers(root, InstalledState.load(root))
    return plan, staged, activated, launchers
