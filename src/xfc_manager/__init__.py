"""XFileConverter module manager and updater.

Registry and GitHub client, installs, staged updates, rollback and uv environments. Standard
library only. See DESIGN.md in the xfc-manager repository.
"""

from __future__ import annotations

import tomllib
from pathlib import Path


def _read_version() -> str:
    pyproject = Path(__file__).resolve().parent.parent.parent / "pyproject.toml"
    try:
        with pyproject.open("rb") as f:
            project = tomllib.load(f).get("project", {})
        if project.get("name") == "xfc-manager":
            return str(project["version"])
    except (OSError, tomllib.TOMLDecodeError, KeyError):
        pass
    try:
        from importlib.metadata import version

        return version("xfc-manager")
    except Exception:  # noqa: BLE001 - any failure means "unknown"
        return "0.0.0"


__version__ = _read_version()

# The public API is imported lazily, so ``import xfc_manager`` stays cheap for entry points
# that only need it now and then.
_API = {
    "Manager": "manager",
    "Update": "manager",
    "StageResult": "manager",
    "ActivateResult": "manager",
    "ModuleInfo": "manager",
    "describe_plan": "manager",
    "parse_spec": "manager",
    "Plan": "resolver",
    "Change": "resolver",
    "restart": "launch",
    "resume_state": "launch",
}


def __getattr__(name: str):  # type: ignore[no-untyped-def]
    if name in _API:
        import importlib

        return getattr(importlib.import_module(f".{_API[name]}", __name__), name)
    raise AttributeError(name)


__all__ = ["__version__", *_API]
