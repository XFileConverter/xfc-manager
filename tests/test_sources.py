from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest
from xfc_core.root import Root

from xfc_manager.errors import SourceError
from xfc_manager.sources import (
    OFFICIAL,
    ModuleSource,
    RegistrySource,
    Sources,
    read_secrets,
    resolve_token,
    set_secret,
)


def write(root: Root, text: str) -> None:
    root.sources_file.parent.mkdir(parents=True, exist_ok=True)
    root.sources_file.write_text(text)


def test_defaults(root: Root) -> None:
    s = Sources.load(root, "http://x/index.json")
    assert [(r.name, r.index, r.priority) for r in s.registries] == [
        (OFFICIAL, "http://x/index.json", 0)
    ]
    assert s.modules == []


def test_load_and_order(root: Root) -> None:
    write(
        root,
        """
[[registry]]
name = "high"
index = "https://h/index.json"
priority = 20

[[registry]]
name = "low"
index = "https://l/index.json"
priority = -5
token = "env:LOW"

[[module]]
id = "conv.pillow"
repo = "me/xfc-conv-pillow"
channel = "beta"
token = "secret:me"
""",
    )
    s = Sources.load(root)
    assert [r.name for r in s.registries] == ["low", OFFICIAL, "high"]
    assert s.modules == [ModuleSource("conv.pillow", "me/xfc-conv-pillow", "beta", "secret:me")]
    assert s.modules[0].label == "repo:me/xfc-conv-pillow"
    assert s.registries[0].label == "registry:low"


@pytest.mark.parametrize(
    "text, match",
    [
        ('[[registry]]\nname = "official"\nindex = "https://x"', "invalid name"),
        ('[[registry]]\nname = "a"\nindex = "ftp://x"', "http"),
        ('[[registry]]\nname = "a"\nindex = "https://x"\ntoken = "ghp_abc"', "reference"),
        ('[[registry]]\nname = "a"', "missing"),
        ('[[registry]]\nname = "a"\nindex = "https://x"\nextra = 1', "unknown keys"),
        ('[[module]]\nid = "nope"\nrepo = "a/b"', "invalid module id"),
        ('[[module]]\nid = "conv.a"\nrepo = "ab"', "owner/name"),
        ('[[module]]\nid = "conv.a"\nrepo = "a/b"\nchannel = "nightly"', "channel"),
        ('[[module]]\nid = "conv.a"\nrepo = "a/b"\n[[module]]\nid = "conv.a"\nrepo = "c/d"', "one"),
        ("[github]\ntoken = 1", "unknown tables"),
        ("not toml [", "can't read"),
    ],
)
def test_invalid(root: Root, text: str, match: str) -> None:
    write(root, text)
    with pytest.raises(SourceError, match=match):
        Sources.load(root)


def test_edit_and_save_roundtrip(root: Root) -> None:
    s = Sources.load(root)
    s.add_registry(RegistrySource("company", "https://c/index.json", 10, "env:C"))
    s.add_module(ModuleSource("conv.x", "me/xfc-conv-x", None, None, True))
    with pytest.raises(SourceError):
        s.add_registry(RegistrySource("company", "https://other", 1))
    with pytest.raises(SourceError):
        s.add_module(ModuleSource("conv.x", "a/b"))
    s.save(root)
    again = Sources.load(root)
    assert again.registries == s.registries and again.modules == s.modules
    again.remove("company")
    again.remove("conv.x")
    with pytest.raises(SourceError):
        again.remove("conv.x")
    with pytest.raises(SourceError):
        again.remove(OFFICIAL)


def test_tokens(root: Root, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert resolve_token(None, root) is None
    monkeypatch.setenv("XFC_T", "from-env")
    assert resolve_token("env:XFC_T", root) == "from-env"
    monkeypatch.delenv("XFC_T")
    with pytest.raises(SourceError, match="not set"):
        resolve_token("env:XFC_T", root)
    (root.path / "tok.txt").write_text("from-file\n")
    assert resolve_token("file:tok.txt", root) == "from-file"
    with pytest.raises(SourceError, match="can't read"):
        resolve_token("file:missing.txt", root)
    set_secret(root, "me", "from-secrets")
    assert resolve_token("secret:me", root) == "from-secrets"
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(root.secrets_file).st_mode) == 0o600
    with pytest.raises(SourceError, match="not found"):
        resolve_token("secret:other", root)
    set_secret(root, "me", None)
    assert read_secrets(root) == {}
    with pytest.raises(SourceError):
        resolve_token("plain-token", root)


def test_keyring_missing(root: Root, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "keyring", None)  # makes the import fail
    with pytest.raises(SourceError, match="keyring"):
        resolve_token("keyring:x", root)
