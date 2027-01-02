import importlib.util
import sys
import tomllib
import types
from pathlib import Path

import pytest

from ge_core.agent_catalog import AgentCatalog, load_agent_catalog
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS


def test_archipelago_browsing_revision_preserves_port_bindings():
    """Browsing links resolve at the new revision without moving port identities."""
    ids = {
        "archipelago-loop",
        "archipelago-loop-truncated-tools",
        "archipelago-react-toolbelt",
        "archipelago-singleshot",
        "archipelago-responses",
    }
    browsing_revision = "888cfeef61d2b2244e9db2abd33d4241aa155c85"
    port_revision = "5782671c5bfefb154fd13210b21705feb29e38f0"
    items = {item.id: item for item in load_agent_catalog().items if item.id in ids}
    bindings = {
        binding.name: binding
        for binding in CUSTOM_AGENT_BINDINGS
        if binding.name in ids
    }
    assert items.keys() == bindings.keys() == ids
    for item in items.values():
        assert item.upstream_revision == browsing_revision
        for path in item.source_paths:
            assert (
                f"{item.upstream_url}/blob/{browsing_revision}/{path}" in item.evidence
            )
    assert all(
        binding.upstream_revision == port_revision for binding in bindings.values()
    )


def test_catalog_has_reviewed_direct_policies_and_unique_ids():
    catalog = load_agent_catalog()
    ids = [item.id for item in catalog.items]
    assert len(ids) == len(set(ids))
    assert {
        "archipelago-loop",
        "archipelago-loop-truncated-tools",
        "archipelago-react-toolbelt",
        "archipelago-singleshot",
        "archipelago-responses",
        "handbook-openhands",
    } <= set(ids)
    root = Path(__file__).resolve().parents[3]
    assert all((root / item.docs_path).is_file() for item in catalog.items)


def test_duplicate_catalog_identity_is_rejected():
    item = load_agent_catalog().items[0]
    with pytest.raises(ValueError, match="duplicate"):
        AgentCatalog(items=[item, item])


def test_unknown_catalog_fields_are_rejected():
    item = load_agent_catalog().items[0].model_dump()
    item["install_runner"] = True
    with pytest.raises(ValueError):
        AgentCatalog.model_validate({"schema_version": 1, "items": [item]})


def test_malformed_packaged_catalog_is_rejected(monkeypatch):
    class MalformedCatalogResource:
        def joinpath(self, _name):
            return self

        def is_file(self):
            return True

        def read_text(self, *, encoding):
            assert encoding == "utf-8"
            return "{malformed"

    monkeypatch.setattr(
        "ge_core.agent_catalog.files", lambda _package: MalformedCatalogResource()
    )
    with pytest.raises(ValueError):
        load_agent_catalog()


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
HOOK_MODULES = (
    "hatchling",
    "hatchling.builders",
    "hatchling.builders.hooks",
    "hatchling.builders.hooks.plugin",
    "hatchling.builders.hooks.plugin.interface",
)


def _catalog_hook(monkeypatch):
    """The build hook class, loaded against a stand-in for hatchling's hook base."""
    for name in HOOK_MODULES:
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))

    class BuildHookInterface:
        """What hatchling gives a hook: a string root and the target being built."""

        def __init__(
            self, root, config, build_config, metadata, directory, target_name, app=None
        ):
            """Keep the root and the distribution being built, as hatchling does."""
            self.root = root
            self.target_name = target_name

    monkeypatch.setattr(
        sys.modules[HOOK_MODULES[-1]],
        "BuildHookInterface",
        BuildHookInterface,
        raising=False,
    )
    spec = importlib.util.spec_from_file_location(
        "ge_core_hatch_build", PACKAGE_ROOT / "hatch_build.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CustomBuildHook


# Review (2026-12-09), shown invalid: no sdist build runs here (it cost 2 s, STA-658
# ruling). These pin our hook and its registration; pyproject sets no sdist
# include or exclude, and hatchling's `force_include` is its own tested behavior.
@pytest.mark.parametrize(
    ("target", "destination"),
    [
        ("sdist", "src/ge_core/data/agent_catalog.json"),
        ("wheel", "ge_core/data/agent_catalog.json"),
    ],
)
@pytest.mark.parametrize("from_git_checkout", [True, False])
def test_build_hook_ships_the_catalog_in_each_distribution(
    tmp_path, monkeypatch, target, destination, from_git_checkout
):
    """A git build ships the canonical catalog; a build from an sdist, its own copy."""
    root = (
        tmp_path / "packages" / "ge-core"
        if from_git_checkout
        else tmp_path / "unpacked" / "ge_core-0.1.0"
    )
    packaged = root / "src/ge_core/data/agent_catalog.json"
    canonical = tmp_path / "okf/agents/catalog.json"
    for path in (packaged, canonical) if from_git_checkout else (packaged,):
        path.parent.mkdir(parents=True)
        path.write_text("{}")
    build_data: dict[str, dict[str, str]] = {"force_include": {}}

    _catalog_hook(monkeypatch)(
        str(root), {}, None, None, str(tmp_path), target
    ).initialize("standard", build_data)

    source = canonical if from_git_checkout else packaged
    assert build_data["force_include"] == {str(source): destination}


def test_build_hook_ships_the_catalog_the_library_loads(monkeypatch):
    """In this checkout the hook ships the catalog file the library loads."""
    build_data: dict[str, dict[str, str]] = {"force_include": {}}

    _catalog_hook(monkeypatch)(
        str(PACKAGE_ROOT), {}, None, None, str(PACKAGE_ROOT), "wheel"
    ).initialize("standard", build_data)

    [(source, destination)] = build_data["force_include"].items()
    assert destination == "ge_core/data/agent_catalog.json"
    shipped = AgentCatalog.model_validate_json(Path(source).read_text())
    assert shipped == load_agent_catalog()


def test_pyproject_registers_the_catalog_hook_for_every_distribution():
    """The custom hook is registered for every build target, not for one."""
    document = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text())
    build = document["tool"]["hatch"]["build"]
    assert build["hooks"]["custom"] == {"path": "hatch_build.py"}
    assert (PACKAGE_ROOT / "hatch_build.py").is_file()
    assert build["targets"]["wheel"]["packages"] == ["src/ge_core"]
