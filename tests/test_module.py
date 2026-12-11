import importlib
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def manifest() -> dict:
    with (ROOT / "pyproject.toml").open("rb") as f:
        return tomllib.load(f)


def test_identity() -> None:
    xfc = manifest()["tool"]["xfc"]
    assert xfc["id"] == "xfc.manager"
    assert xfc["kind"] == "manager"


def test_package_imports() -> None:
    importlib.import_module("xfc_manager")


def test_stdlib_only() -> None:
    assert manifest()["project"].get("dependencies", []) == []
