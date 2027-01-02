"""Source provenance and exact-commit file browsing."""

import httpx
import pytest

from ge_api.services.harness_sources import (
    is_exact_commit,
    package_source_files,
    repository_name,
    source_file,
    source_location,
)


def test_native_original_is_not_the_harbor_wrapper():
    """Codex source points to Codex; a closed implementation is not relabelled."""
    assert (
        source_location("codex", "original").repository
        == "https://github.com/openai/codex"
    )
    with pytest.raises(LookupError, match="Original implementation"):
        source_location("claude-code", "original")


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/a/b",
        "https://github.com.evil/a/b",
        "https://user@github.com/a/b",
        "https://github.com/a/b?x=1",
        "http://localhost/a/b",
    ],
)
def test_source_repository_is_not_an_arbitrary_fetch(url):
    """Repository metadata cannot redirect source reads to a different origin."""
    with pytest.raises(ValueError):
        repository_name(url)


@pytest.mark.anyio
async def test_file_read_uses_requested_commit():
    """The displayed file stays bound to the tree's immutable commit."""
    revision = "a" * 40

    def answer(request):
        """GitHub contents response with a Python file."""
        assert request.url.host == "raw.githubusercontent.com"
        assert request.url.path == f"/openai/codex/{revision}/main.py"
        return httpx.Response(200, content=b"print(1)\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        assert (
            await source_file(client, "codex", "original", revision, "main.py")
            == b"print(1)\n"
        )


def test_every_upgraded_harbor_entry_has_a_source_inventory_decision():
    """A Harbor upgrade cannot silently leave new source locations unaccounted for."""
    from harbor.agents.factory import AgentFactory

    from ge_core.harbor.harness_sources import (
        HARBOR_IMPLEMENTATIONS,
        ORIGINAL_REPOSITORIES,
    )

    native = {name.value for name in AgentFactory._AGENT_MAP}
    assert native == set(ORIGINAL_REPOSITORIES) | HARBOR_IMPLEMENTATIONS
    assert (
        source_location("pi", "original").repository
        == "https://github.com/earendil-works/pi"
    )
    assert (
        source_location("eve", "original").repository == "https://github.com/vercel/eve"
    )


def test_library_keeps_every_factory_harness_even_without_original_source():
    """Missing public source never removes a harness or hides its available adapter."""
    from harbor.agents.factory import AgentFactory

    from ge_api.services.agent_catalog import list_agent_catalog

    catalog = {item.id: item for item in list_agent_catalog().items}
    for name in AgentFactory._AGENT_MAP:
        assert name.value in catalog
        assert source_location(name.value, "adapter").kind == "harbor"
    assert "your chosen harness" in catalog["acp"].description


def _stub_native_discovery(monkeypatch, names):
    """Stub native roster and Harbor factory modules to avoid cold imports."""
    import importlib
    import sys
    from types import SimpleNamespace

    from ge_api.services import agent_catalog, harness_sources
    from ge_core.agent_catalog import AgentCatalog
    from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

    class _StubAgent:
        """Minimal Harbor agent stub for adapter-view resolution."""

        __module__ = "harbor.agents.installed.stub"

    definitions = tuple(
        NativeAgentDefinition(
            name=name,
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
        )
        for name in names
    )
    monkeypatch.setattr(agent_catalog, "native_agent_definitions", lambda: definitions)
    monkeypatch.setattr(
        agent_catalog, "load_agent_catalog", lambda: AgentCatalog(items=[])
    )
    monkeypatch.setattr(
        agent_catalog,
        "harbor_pin",
        lambda: SimpleNamespace(
            url="https://github.com/harbor-framework/harbor",
            commit="0" * 40,
            version="0.28.0",
        ),
    )
    monkeypatch.setattr(
        harness_sources, "native_agent_definitions", lambda: definitions
    )
    agent_map = {name: f"fake_harbor.{name}:Agent" for name in names}
    monkeypatch.setitem(sys.modules, "harbor", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "harbor.agents", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules,
        "harbor.agents.factory",
        SimpleNamespace(AgentFactory=SimpleNamespace(_AGENT_MAP=agent_map)),
    )
    monkeypatch.setitem(sys.modules, "harbor.models", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "harbor.models.agent", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules,
        "harbor.models.agent.name",
        SimpleNamespace(AgentName=lambda value: value),
    )
    real_import = importlib.import_module

    def fake_import(module_name, *args):
        """Return the stub module for fake_harbor entries."""
        if module_name.startswith("fake_harbor."):
            return SimpleNamespace(Agent=_StubAgent)
        return real_import(module_name, *args)

    monkeypatch.setattr(importlib, "import_module", fake_import)


def test_fabric_maps_to_nemo_fabric_original_and_adapter(monkeypatch):
    """Fabric browses NVIDIA/NeMo-Fabric and keeps its adapter and execution blocker."""
    from ge_core.harbor.provider_support import (
        PINNED_HARNESS_PROVIDER_SUPPORT,
        GateKind,
    )

    _stub_native_discovery(monkeypatch, ("fabric",))
    original = source_location("fabric", "original")
    assert original.kind == "github"
    assert original.repository == "https://github.com/NVIDIA/NeMo-Fabric"
    assert original.revision is None
    assert source_location("fabric", "adapter").kind == "harbor"
    support = PINNED_HARNESS_PROVIDER_SUPPORT["fabric"]
    assert support.gate_kind is GateKind.UNDETERMINED
    assert support.gateway_blocker is not None
    assert "fabric extra" in support.gateway_blocker


def test_every_gateway_blocked_native_harness_lists_its_blocker(monkeypatch):
    """Each built-in the gateway cannot run says why and stays discovered."""
    from ge_api.services.agent_catalog import list_agent_catalog
    from ge_core.harbor.custom_agent_loader import custom_agent_binding
    from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT

    expected = {
        name: [row.gateway_blocker] if row.gateway_blocker else []
        for name, row in PINNED_HARNESS_PROVIDER_SUPPORT.items()
        if custom_agent_binding(name) is None
    }
    assert expected["fabric"] and expected["cursor-cli"] and not expected["codex"]
    _stub_native_discovery(monkeypatch, (*expected, "unlisted-harness"))
    items = list_agent_catalog().items
    assert {item.id: item.blockers for item in items} == {
        **expected,
        "unlisted-harness": [],
    }
    assert {item.status for item in items} == {"discovered"}


def test_discovery_failure_precedes_the_gateway_blocker(monkeypatch):
    """A built-in that also fails to load is blocked and lists both reasons."""
    from dataclasses import replace

    from ge_api.services import agent_catalog

    _stub_native_discovery(monkeypatch, ("fabric",))
    (definition,) = agent_catalog.native_agent_definitions()
    failed = replace(definition, error="ImportError while loading")
    monkeypatch.setattr(agent_catalog, "native_agent_definitions", lambda: (failed,))
    (item,) = agent_catalog.list_agent_catalog().items
    assert item.status == "blocked"
    assert item.blockers[0] == "ImportError while loading"
    assert len(item.blockers) == 2
    assert "needs Harbor's fabric extra" in item.blockers[1]


def test_archived_native_harnesses_note_successors_and_keep_ids(monkeypatch):
    """Archived repos keep historical IDs and point users to successors."""
    from ge_api.services.agent_catalog import list_agent_catalog
    from ge_core.harbor.harness_sources import (
        ORIGINAL_REPOSITORIES,
        source_description,
    )

    _stub_native_discovery(monkeypatch, ("kimi-cli", "nemo-agent"))
    catalog = {item.id: item for item in list_agent_catalog().items}
    expected = {
        "kimi-cli": (
            "https://github.com/MoonshotAI/kimi-cli",
            ("archived", "kimi-code"),
        ),
        "nemo-agent": (
            "https://github.com/NVIDIA/NeMo-Agent-Toolkit",
            ("archived", "fabric", "Integration details", "NeMo-Relay"),
        ),
    }
    for name, (repository, terms) in expected.items():
        assert name in ORIGINAL_REPOSITORIES
        assert name in catalog
        assert source_location(name, "original").repository == repository
        description = source_description(name)
        assert catalog[name].description == description
        assert "Browse and download the original project" in description
        for term in terms:
            assert term in description, (name, term, description)


@pytest.mark.parametrize(
    "name", ["pathology-json-agent", "digital-hospital-role-agent"]
)
def test_external_source_provider_has_an_actionable_unavailable_message(name):
    """Catalog sources outside GitHub remain discoverable without invalid fetches."""
    with pytest.raises(
        LookupError, match="Browse the upstream source at https://huggingface.co/"
    ):
        source_location(name, "original")


def test_adapter_browser_and_hash_share_canonical_source_paths(monkeypatch):
    """Browser paths use the hash closure, retaining direct entrypoint order."""
    from ge_core.harbor import source_identity
    from ge_core.harbor.custom_agent_loader import custom_agent_binding

    binding = custom_agent_binding("archipelago-singleshot")
    paths = source_identity.custom_agent_source_paths(binding)
    assert paths[: len(binding.direct_source_paths)] == binding.direct_source_paths
    assert len(paths) == len(set(paths))
    assert source_location(binding.name, "adapter").paths == list(paths)
    monkeypatch.setattr(
        source_identity, "custom_agent_source_paths", lambda _: ("missing.py",)
    )
    with pytest.raises(ValueError, match="source path is invalid"):
        source_identity.custom_agent_source_sha256(binding)


def test_adapter_browser_reads_every_hashed_file_ge_cli_core_included():
    """The browser reads each closure file the hash reads, `harbor/pin.py` from
    ge-cli-core, so no listed adapter file is missing from the viewer."""
    from pathlib import Path

    from ge_cli_core.harbor import pin
    from ge_core.harbor import source_identity
    from ge_core.harbor.custom_agent_loader import custom_agent_binding

    binding = custom_agent_binding("archipelago-singleshot")
    paths = list(source_identity.custom_agent_source_paths(binding))
    contents = package_source_files(paths)
    assert list(contents) == paths
    assert contents["harbor/pin.py"] == Path(pin.__file__).read_bytes()


def oversized_metadata_archive(monkeypatch, budget):
    """Build tiny archives that independently exceed one metadata guard."""
    import io
    import tarfile

    from ge_api.services import harness_upstream

    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        if budget == "members":
            for index in range(3):
                member = tarfile.TarInfo(f"root/folder-{index}")
                member.type = tarfile.DIRTYPE
                archive.addfile(member)
            monkeypatch.setattr(harness_upstream, "MAX_FILES", 1)
        else:
            for index in range(2):
                member = tarfile.TarInfo(f"root/file-{index}.py")
                member.size = 3
                archive.addfile(member, io.BytesIO(b"abc"))
            monkeypatch.setattr(harness_upstream, "MAX_UNPACKED", 4)
    return data.getvalue()


@pytest.mark.parametrize("budget", ["members", "expanded"])
def test_archive_tree_rejects_metadata_budget(monkeypatch, budget):
    """Archive metadata rejects member and cumulative byte excess independently."""
    from ge_api.services import harness_upstream

    data = oversized_metadata_archive(monkeypatch, budget)
    message = "file count" if budget == "members" else "expanded"
    with pytest.raises(harness_upstream.SourceBudgetExceeded, match=message):
        harness_upstream.archive_tree(data)


@pytest.mark.parametrize(
    "revision,expected",
    [
        ("0123456789abcdef" * 2 + "01234567", True),
        ("a" * 39, False),
        ("a" * 41, False),
        ("A" * 40, False),
        ("g" * 40, False),
        ("main", False),
        ("a" * 40 + "\n", False),
    ],
)
def test_exact_commit_predicate(revision, expected):
    """Tree, file and archive routes share the same full lowercase commit rule."""
    assert is_exact_commit(revision) is expected


@pytest.mark.parametrize(
    "name,view,kind,repository",
    [
        ("codex", "original", "github", "https://github.com/openai/codex"),
        ("terminus-2", "original", "harbor", "Installed Harbor source"),
        ("archipelago-singleshot", "adapter", "ge", "ge-package"),
    ],
)
def test_source_location_names_lane_and_repository(name, view, kind, repository):
    """Source lane selection is separate from its displayed repository identity."""
    location = source_location(name, view)
    assert location.kind == kind
    assert location.repository == repository
    assert isinstance(location.paths, list)
    if kind == "ge":
        assert location.revision.startswith("sha256:")
        assert location.paths
    else:
        assert location.revision is None


@pytest.mark.parametrize("view", ["original", "adapter", "private"])
def test_source_tree_view_schema_matches_supported_views(view):
    """Every source lane validates against the same closed response schema."""
    from ge_api.services.harness_sources import SourceTree

    tree = SourceTree(
        repository="source", revision="revision", paths=[], entrypoints=[], view=view
    )
    assert tree.view == view
    assert SourceTree.model_json_schema()["properties"]["view"]["enum"] == [
        "original",
        "adapter",
        "private",
    ]


def test_source_tree_refuses_unknown_view():
    """A response cannot silently introduce a view the source browser rejects."""
    from pydantic import ValidationError

    from ge_api.services.harness_sources import SourceTree

    with pytest.raises(ValidationError, match="view"):
        SourceTree(
            repository="source",
            revision="revision",
            paths=[],
            entrypoints=[],
            view="unknown",
        )


@pytest.fixture
def pinned_source_catalog(monkeypatch):
    """Load the checked-in benchmarks without discovering installed Harbor agents."""
    from ge_api.services import harness_sources
    from ge_core.agent_catalog import load_agent_catalog

    monkeypatch.setattr(harness_sources, "list_agent_catalog", load_agent_catalog)


@pytest.mark.anyio
@pytest.mark.parametrize("refresh", [False, True], ids=["default", "refresh"])
async def test_pinned_github_location_without_revision_resolves_head(
    monkeypatch, pinned_source_catalog, refresh
):
    """An unnamed revision lists and stores HEAD while retaining this repo's pins."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services import harness_sources

    name = "mcp-atlas-reference"
    repo = "scaleapi/mcp-atlas"
    pin = "f24ba3fb0bfa484c86acb28431fad6d7282455f9"
    other_pin = "5e39dbe398fefccd1590e4f8b2c71a47bca11ec1"
    head = "a" * 40
    session = AsyncMock(spec=AsyncSession)
    tree_sizes = AsyncMock(return_value={"README.md": 7})
    monkeypatch.setattr(harness_sources.harness_upstream, "tree_sizes", tree_sizes)

    def advertise(request: httpx.Request) -> httpx.Response:
        """Return the current HEAD of the catalog repository via protocol v2 ls-refs."""
        assert request.method == "POST"
        assert request.url.path == f"/{repo}.git/git-upload-pack"
        assert request.headers["Git-Protocol"] == "version=2"
        assert (
            request.headers["Content-Type"] == "application/x-git-upload-pack-request"
        )
        assert request.content == b"0014command=ls-refs\n00010014ref-prefix HEAD\n0000"
        return httpx.Response(200, content=f"0032{head} HEAD\n0000".encode())

    async with httpx.AsyncClient(transport=httpx.MockTransport(advertise)) as client:
        tree = await harness_sources.source_tree(
            session, client, name, "original", refresh
        )

    assert tree.revision == head
    assert tree.paths == ["README.md"]
    listing = tree_sizes.await_args
    assert listing is not None
    assert listing.args[2:] == (repo, head)
    assert listing.kwargs["store"] is True
    assert listing.kwargs["keep"]() == {pin, other_pin}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("revision", "store"),
    [("f24ba3fb0bfa484c86acb28431fad6d7282455f9", True), ("b" * 40, False)],
    ids=["catalog-pin", "arbitrary-commit"],
)
@pytest.mark.parametrize("refresh", [False, True], ids=["default", "refresh"])
async def test_pinned_github_location_lists_named_revision(
    monkeypatch, pinned_source_catalog, revision, store, refresh
):
    """A named commit wins over Refresh and only the location's pin can be stored."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services import harness_sources

    session = AsyncMock(spec=AsyncSession)
    tree_sizes = AsyncMock(return_value={"previous.py": 9})
    monkeypatch.setattr(harness_sources.harness_upstream, "tree_sizes", tree_sizes)

    def unexpected_lookup(request: httpx.Request) -> httpx.Response:
        """Fail if an explicit revision triggers a HEAD lookup."""
        pytest.fail(f"Unexpected request for a named revision: {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected_lookup)
    ) as client:
        tree = await harness_sources.source_tree(
            session, client, "mcp-atlas-reference", "original", refresh, revision
        )

    assert tree.revision == revision
    assert tree.paths == ["previous.py"]
    listing = tree_sizes.await_args
    assert listing is not None
    assert listing.args[2:] == ("scaleapi/mcp-atlas", revision)
    assert listing.kwargs == {"store": store, "keep": None}


@pytest.mark.anyio
@pytest.mark.parametrize("archived", [False, True], ids=["reviewed", "head"])
async def test_ale_claw_entrypoints_resolve_both_reviewed_and_head(
    monkeypatch, pinned_source_catalog, archived
):
    """Both historical and moved catalog paths identify the actual ALE entrypoints."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services import harness_sources

    prefix = "archive/v1.1/" if archived else ""
    paths = [
        prefix + "ale_run/agents/ale_claw/harness/agent_loop.py",
        prefix + "ale_run/agents/ale_claw/harness/model/unified_loop.py",
    ]
    monkeypatch.setattr(
        harness_sources.harness_upstream,
        "tree_sizes",
        AsyncMock(return_value={path: 10 for path in paths} | {"README.md": 5}),
    )
    async with httpx.AsyncClient() as client:
        tree = await harness_sources.source_tree(
            AsyncMock(spec=AsyncSession),
            client,
            "ale-claw",
            "original",
            requested_revision="a" * 40,
        )
    assert tree.entrypoints == sorted(paths)


@pytest.mark.anyio
async def test_atlas_head_without_historical_paths_has_no_entrypoint(
    monkeypatch, pinned_source_catalog
):
    """Missing Atlas Python paths do not select unrelated source as an entrypoint."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services import harness_sources

    monkeypatch.setattr(
        harness_sources.harness_upstream,
        "tree_sizes",
        AsyncMock(return_value={"README.md": 5, "policy.ts": 10}),
    )
    async with httpx.AsyncClient() as client:
        tree = await harness_sources.source_tree(
            AsyncMock(spec=AsyncSession),
            client,
            "mcp-atlas-lhaw-python",
            "original",
            requested_revision="a" * 40,
        )
    assert tree.entrypoints == []
    assert tree.paths == ["README.md", "policy.ts"]
