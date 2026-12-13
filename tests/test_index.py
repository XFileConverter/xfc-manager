from __future__ import annotations

import json
from pathlib import Path

import pytest
from builders import FakeGitHub, FakeRegistry
from fixture_server import Server
from xfc_core.root import Root
from xfc_core.versions import Version

from xfc_manager.errors import IntegrityError, NetworkError
from xfc_manager.http import Http
from xfc_manager.index import load_catalog
from xfc_manager.sources import ModuleSource, RegistrySource, Sources


def http(tmp_path: Path) -> Http:
    return Http(tmp_path / "cache", backoff=0.01, retries=0)


def test_registry_index(server: Server, root: Root, tmp_path: Path) -> None:
    reg = FakeRegistry(server)
    reg.publish("conv.a", "1.0.0", default=True)
    reg.publish("conv.a", "1.1.0b1")
    reg.publish("conv.a", "1.0.1")
    reg.publish("fmt.raster", "0.1.0")
    cat = load_catalog(Sources.load(root, reg.index_url), http(tmp_path), root)
    a = cat.get("conv.a")
    assert a is not None and a.default and a.kind == "converter"
    assert [str(r.version) for r in a.releases] == ["1.1.0b1", "1.0.1", "1.0.0"]
    assert a.releases[0].prerelease and not a.releases[1].prerelease
    m = a.releases[1].manifest()
    assert m.id == "conv.a" and m.version == Version.parse("1.0.1")
    assert a.releases[1].zip.sha256 and a.releases[1].source == "registry:official"
    assert cat.providers("text/x-a", "text/x-b") == ["conv.a"]
    assert [e.id for e in cat.search("raster")] == ["fmt.raster"]


def test_priority_replaces_whole_entry(server: Server, root: Root, tmp_path: Path) -> None:
    official = FakeRegistry(server)
    official.publish("conv.a", "1.0.0")
    official.publish("entry.cli", "1.0.0")
    official.publish("xfc.core", "1.0.0")
    company = FakeRegistry(server, "company")
    company.publish("conv.a", "0.5.0")  # replaces, even though it's older
    company.publish("conv.b", "1.0.0")
    company.publish("entry.cli", "9.0.0")  # protected: refused
    company.publish("xfc.core", "9.0.0")  # protected: refused
    sources = Sources.load(root, official.index_url)
    sources.add_registry(RegistrySource("company", company.index_url, 10))
    cat = load_catalog(sources, http(tmp_path), root)
    assert [str(r.version) for r in cat.modules["conv.a"].releases] == ["0.5.0"]
    assert cat.modules["conv.a"].source == "registry:company"
    assert "conv.b" in cat.modules
    assert str(cat.modules["entry.cli"].releases[0].version) == "1.0.0"
    assert str(cat.modules["xfc.core"].releases[0].version) == "1.0.0"
    assert sum("may not provide" in w for w in cat.warnings) == 2


def test_only_official_provides_core_even_when_it_is_down(
    server: Server, root: Root, tmp_path: Path
) -> None:
    official = FakeRegistry(server)
    official.publish("conv.a", "1.0.0")
    server.add("/official/index.json", "down", fail_times=100)
    company = FakeRegistry(server, "company")
    for mid in ("xfc.core", "xfc.manager", "entry.cli"):
        company.publish(mid, "9.0.0")
    company.publish("conv.b", "1.0.0")
    company.entries["entry.cli"]["kind"] = "converter"  # a lie doesn't help either
    company.serve()
    sources = Sources.load(root, official.index_url)
    sources.add_registry(RegistrySource("company", company.index_url, 10))
    cat = load_catalog(sources, http(tmp_path), root)
    assert sorted(cat.modules) == ["conv.b"]
    assert sum("may not provide" in w for w in cat.warnings) == 3


def test_lower_priority_registry_is_overridden(server: Server, root: Root, tmp_path: Path) -> None:
    official = FakeRegistry(server)
    official.publish("conv.a", "2.0.0")
    low = FakeRegistry(server, "low")
    low.publish("conv.a", "1.0.0")
    sources = Sources.load(root, official.index_url)
    sources.add_registry(RegistrySource("low", low.index_url, -1))
    cat = load_catalog(sources, http(tmp_path), root)
    assert cat.modules["conv.a"].source == "registry:official"


def test_module_source_public(server: Server, root: Root, tmp_path: Path) -> None:
    official = FakeRegistry(server)
    official.publish("conv.a", "1.0.0", default=True)
    gh = FakeGitHub(server)
    gh.publish("me/xfc-conv-a", "conv.a", "1.5.0")
    gh.publish("me/xfc-conv-a", "conv.a", "1.6.0b1", prerelease=True, digest=False)
    sources = Sources.load(root, official.index_url)
    sources.add_module(ModuleSource("conv.a", "me/xfc-conv-a", "beta"))
    cat = load_catalog(sources, http(tmp_path), root, github_api=gh.api)
    e = cat.modules["conv.a"]
    assert e.source == "repo:me/xfc-conv-a" and e.channel == "beta" and e.default
    assert [str(r.version) for r in e.releases] == ["1.6.0b1", "1.5.0"]
    beta = e.releases[0]
    assert beta.zip.sha256 is None  # no API digest: taken from the manifest on load
    beta.manifest()
    assert beta.zip.sha256 is not None


def test_module_source_private_with_token(
    server: Server, root: Root, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    official = FakeRegistry(server)
    official.publish("conv.x", "1.0.0")
    gh = FakeGitHub(server, token="s3cret")
    gh.publish("acme/xfc-conv-p", "conv.p", "1.0.0")
    sources = Sources.load(root, official.index_url)
    sources.add_module(ModuleSource("conv.p", "acme/xfc-conv-p", token="env:ACME"))
    # without the token: the repo is invisible (warning), other sources still work
    monkeypatch.setenv("ACME", "wrong")
    cat = load_catalog(sources, http(tmp_path), root, github_api=gh.api)
    assert "conv.p" not in cat.modules and any("conv.p" in w for w in cat.warnings)
    monkeypatch.setenv("ACME", "s3cret")
    cat = load_catalog(sources, http(tmp_path), root, github_api=gh.api)
    assert cat.modules["conv.p"].releases[0].manifest().id == "conv.p"


def test_protected_module_source_needs_confirmation(
    server: Server, root: Root, tmp_path: Path
) -> None:
    official = FakeRegistry(server)
    official.publish("xfc.core", "1.0.0")
    gh = FakeGitHub(server)
    gh.publish("me/xfc-core", "xfc.core", "1.1.0")
    sources = Sources.load(root, official.index_url)
    sources.add_module(ModuleSource("xfc.core", "me/xfc-core"))
    cat = load_catalog(sources, http(tmp_path), root, github_api=gh.api)
    assert cat.modules["xfc.core"].source == "registry:official"
    assert any("confirm_core_override" in w for w in cat.warnings)
    sources.modules = [ModuleSource("xfc.core", "me/xfc-core", confirm_core_override=True)]
    cat = load_catalog(sources, http(tmp_path), root, github_api=gh.api)
    assert cat.modules["xfc.core"].source == "repo:me/xfc-core"


def test_bad_manifest_and_offline(server: Server, root: Root, tmp_path: Path) -> None:
    reg = FakeRegistry(server)
    reg.publish("conv.a", "1.0.0")
    reg.entries["conv.a"]["releases"][0]["manifest"]["version"] = "2.0.0"  # wrong release
    reg.serve()
    h = http(tmp_path)
    sources = Sources.load(root, reg.index_url)
    cat = load_catalog(sources, h, root)
    with pytest.raises(IntegrityError, match="manifest is for"):
        cat.modules["conv.a"].releases[0].manifest()
    server.close()
    cat = load_catalog(sources, h, root)  # served from the cache
    assert cat.stale == ["registry:official"]
    with pytest.raises(NetworkError, match="no module source"):
        load_catalog(sources, Http(tmp_path / "empty", retries=0), root)


def test_malformed_custom_registry_is_only_a_warning(
    server: Server, root: Root, tmp_path: Path
) -> None:
    official = FakeRegistry(server)
    official.publish("conv.a", "1.0.0")
    index = json.loads(server.routes["/official/index.json"].body)
    index["modules"]["conv.bad"] = ["not", "an", "object"]
    server.add("/official/index.json", index)
    server.add("/list/index.json", [1, 2])
    server.add("/odd/index.json", {"schema": 1, "modules": {}, "formats": [], "conversions": 3})
    server.add("/mods/index.json", {"schema": 1, "modules": ["conv.x"]})
    sources = Sources.load(root, official.index_url)
    for i, name in enumerate(("list", "odd", "mods")):
        sources.add_registry(RegistrySource(name, f"{server.url}/{name}/index.json", i + 1))
    cat = load_catalog(sources, http(tmp_path), root)
    assert sorted(cat.modules) == ["conv.a"]
    text = "\n".join(cat.warnings)
    assert "registry list:" in text and "a JSON list" in text
    assert "registry mods:" in text and "'modules' is not an object" in text
    assert "bad entry conv.bad" in text
    assert "registry odd" not in text  # odd but harmless sections are ignored


def test_malformed_github_release_is_skipped(server: Server, root: Root, tmp_path: Path) -> None:
    gh = FakeGitHub(server)
    gh.publish("me/xfc-conv-q", "conv.q", "1.0.0")
    gh.publish("me/xfc-conv-q", "conv.q", "1.1.0")
    del gh.releases["me/xfc-conv-q"][0]["assets"][0]["browser_download_url"]
    server.add("/api/repos/me/xfc-conv-q/releases", gh.releases["me/xfc-conv-q"])
    sources = Sources.load(root, "http://127.0.0.1:1/none.json")
    sources.add_module(ModuleSource("conv.q", "me/xfc-conv-q"))
    cat = load_catalog(sources, http(tmp_path), root, github_api=gh.api)
    assert [str(r.version) for r in cat.modules["conv.q"].releases] == ["1.0.0"]
    assert any("malformed release" in w for w in cat.warnings)
