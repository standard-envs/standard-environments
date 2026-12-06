"""Source provenance and exact-commit file browsing."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ge_api.services.harness_sources import (
    is_exact_commit,
    repository_name,
    source_file,
    source_location,
)


@pytest.fixture
def stored_session():
    """Supply the persisted catalog shape without discovery or a real database."""
    from harbor.agents.factory import AgentFactory

    from ge_api.services.agent_catalog import HarnessCatalog, HarnessCatalogItem
    from ge_core.agent_catalog import load_agent_catalog
    from ge_core.harbor.harness_sources import source_description

    maintained = load_agent_catalog().items
    native = [
        maintained[0].model_copy(
            update={
                "id": name.value,
                "name": name.value,
                "origin": "harbor_native",
                "description": source_description(name.value),
            }
        )
        for name in AgentFactory._AGENT_MAP
    ]
    catalog = HarnessCatalog(
        items=[
            HarnessCatalogItem.model_validate(item.model_dump())
            for item in [*native, *maintained]
        ]
    )
    return SimpleNamespace(
        scalar=AsyncMock(return_value=catalog.model_dump(mode="json")),
        commit=AsyncMock(),
    )


@pytest.mark.anyio
async def test_native_original_is_not_the_harbor_wrapper(stored_session):
    """Codex source points to Codex; a closed implementation is not relabelled."""
    assert (
        await source_location(stored_session, "codex", "original")
    ).repository == "https://github.com/openai/codex"
    with pytest.raises(LookupError, match="Original implementation"):
        await source_location(stored_session, "claude-code", "original")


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
async def test_file_read_uses_requested_commit(stored_session):
    """The displayed file stays bound to the tree's immutable commit."""
    revision = "a" * 40

    def answer(request):
        """GitHub contents response with a Python file."""
        assert request.url.host == "raw.githubusercontent.com"
        assert request.url.path == f"/openai/codex/{revision}/main.py"
        return httpx.Response(200, content=b"print(1)\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        assert (
            await source_file(
                stored_session, client, "codex", "original", revision, "main.py"
            )
            == b"print(1)\n"
        )


@pytest.mark.anyio
async def test_every_upgraded_harbor_entry_has_a_source_inventory_decision(
    stored_session,
):
    """A Harbor upgrade cannot silently leave new source locations unaccounted for."""
    from harbor.agents.factory import AgentFactory

    from ge_core.harbor.harness_sources import (
        HARBOR_IMPLEMENTATIONS,
        ORIGINAL_REPOSITORIES,
    )

    native = {name.value for name in AgentFactory._AGENT_MAP}
    assert native == set(ORIGINAL_REPOSITORIES) | HARBOR_IMPLEMENTATIONS
    assert (
        await source_location(stored_session, "pi", "original")
    ).repository == "https://github.com/earendil-works/pi"
    assert (
        await source_location(stored_session, "eve", "original")
    ).repository == "https://github.com/vercel/eve"


@pytest.mark.anyio
async def test_library_keeps_every_factory_harness_even_without_original_source(
    stored_session,
):
    """Missing public source never removes a harness or hides its available adapter."""
    from harbor.agents.factory import AgentFactory

    from ge_api.services import agent_catalog
    from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

    definitions = tuple(
        NativeAgentDefinition(
            name=name.value,
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
        )
        for name in AgentFactory._AGENT_MAP
    )
    catalog = {
        item.id: item for item in agent_catalog.list_agent_catalog(definitions).items
    }
    for name in AgentFactory._AGENT_MAP:
        assert name.value in catalog
        assert (
            await source_location(stored_session, name.value, "adapter")
        ).kind == "harbor"
    assert "your chosen harness" in catalog["acp"].description


@pytest.mark.parametrize(
    "name", ["pathology-json-agent", "digital-hospital-role-agent"]
)
@pytest.mark.anyio
async def test_external_source_provider_has_an_actionable_unavailable_message(
    name, stored_session
):
    """Catalog sources outside GitHub remain discoverable without invalid fetches."""
    with pytest.raises(
        LookupError, match="Browse the upstream source at https://huggingface.co/"
    ):
        await source_location(stored_session, name, "original")


@pytest.mark.anyio
async def test_adapter_browser_and_hash_share_canonical_source_paths(
    monkeypatch, stored_session
):
    """Browser paths use the hash closure, retaining direct entrypoint order."""
    from ge_core.harbor import source_identity
    from ge_core.harbor.custom_agent_loader import custom_agent_binding

    binding = custom_agent_binding("archipelago-singleshot")
    paths = source_identity.custom_agent_source_paths(binding)
    assert paths[: len(binding.direct_source_paths)] == binding.direct_source_paths
    assert len(paths) == len(set(paths))
    assert (
        await source_location(stored_session, binding.name, "adapter")
    ).paths == list(paths)
    monkeypatch.setattr(
        source_identity, "custom_agent_source_paths", lambda _: ("missing.py",)
    )
    with pytest.raises(ValueError, match="source path is invalid"):
        source_identity.custom_agent_source_sha256(binding)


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
@pytest.mark.anyio
async def test_source_location_names_lane_and_repository(
    name, view, kind, repository, stored_session
):
    """Source lane selection is separate from its displayed repository identity."""
    location = await source_location(stored_session, name, view)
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


@pytest.mark.anyio
async def test_source_location_reads_stored_catalog_before_work(monkeypatch):
    """Source authority comes from the current stored row and releases its read."""
    from ge_api.services import harness_sources
    from ge_api.services.agent_catalog import HarnessCatalog, HarnessCatalogItem
    from ge_core.agent_catalog import load_agent_catalog

    item = (
        load_agent_catalog()
        .items[0]
        .model_copy(
            update={
                "id": "stored-only",
                "origin": "benchmark_native",
                "upstream_url": "https://github.com/example/stored",
                "upstream_revision": "a" * 40,
                "source_paths": ["src"],
            }
        )
    )
    session = SimpleNamespace(commit=AsyncMock())
    read = AsyncMock(
        return_value=HarnessCatalog(
            items=[HarnessCatalogItem.model_validate(item.model_dump())]
        )
    )
    monkeypatch.setattr(harness_sources, "require_harness_catalog", read, raising=False)
    location = await source_location(session, "stored-only", "original")
    assert location.repository == "https://github.com/example/stored"
    assert location.revision == "a" * 40
    assert location.paths == ["src"]
    read.assert_awaited_once_with(session)
    session.commit.assert_awaited_once()
    with pytest.raises(LookupError, match="Harness not found"):
        await source_location(session, "codex", "original")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "handler", ["tree", "file", "source_archive", "source_archive_head"]
)
@pytest.mark.parametrize("missing_catalog", [False, True])
async def test_source_routes_distinguish_missing_catalog_from_unknown_harness(
    handler, missing_catalog, stored_session, monkeypatch
):
    """Every public source route returns unavailable for no row and 404 for no item."""
    from fastapi import HTTPException

    from ge_api.routers import harnesses
    from ge_api.services import agent_catalog

    def rebuild():
        """Forbid discovery on a source request, including its failure paths."""
        raise AssertionError("request rebuilt the catalog")

    monkeypatch.setattr(agent_catalog, "list_agent_catalog", rebuild)
    if missing_catalog:
        stored_session.scalar.return_value = None
    args = {
        "principal": SimpleNamespace(user_id="viewer"),
        "session": stored_session,
        "name": "absent-from-stored-row",
        "revision": "a" * 40,
    }
    if handler == "file":
        args["path"] = "main.py"
    with pytest.raises(HTTPException) as error:
        await getattr(harnesses, handler)(**args)
    assert error.value.status_code == (503 if missing_catalog else 404)
    assert (
        "catalog is unavailable" if missing_catalog else "Harness not found"
    ) in str(error.value.detail)
    stored_session.scalar.assert_awaited_once()


@pytest.mark.anyio
async def test_file_request_reloads_stored_source_authority(
    stored_session, monkeypatch
):
    """A later request follows a changed stored repository without process caching."""
    from ge_api.services import harness_upstream

    first = stored_session.scalar.return_value
    changed = {**first, "items": [dict(item) for item in first["items"]]}
    original = next(
        item for item in changed["items"] if item["id"] == "pathology-json-agent"
    )
    original["upstream_url"] = "https://github.com/example/replacement"
    first = {
        **first,
        "items": [dict(original, upstream_url="https://github.com/example/first")],
    }
    stored_session.scalar.side_effect = [first, changed]
    fetches = []

    async def read(client, repo, revision, path):
        """Observe server-selected repositories after the read transaction ended."""
        assert stored_session.commit.await_count == len(fetches) + 1
        assert revision == "a" * 40
        assert path == "src/main.py"
        fetches.append(repo)
        return b"source\n"

    monkeypatch.setattr(harness_upstream, "file_bytes", read)
    async with httpx.AsyncClient() as client:
        for _ in range(2):
            assert (
                await source_file(
                    stored_session,
                    client,
                    "pathology-json-agent",
                    "original",
                    "a" * 40,
                    "src/main.py",
                )
                == b"source\n"
            )
    assert fetches == ["example/first", "example/replacement"]
    assert stored_session.scalar.await_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("head", [False, True])
async def test_stored_archive_preserves_immutable_redirect_and_head_headers(
    stored_session, head
):
    """GET and HEAD authorize the stored entry and preserve its commit archive URL."""
    from ge_api.routers import harnesses

    handler = harnesses.source_archive_head if head else harnesses.source_archive
    response = await handler(
        SimpleNamespace(user_id="viewer"), stored_session, "codex", "a" * 40
    )
    assert response.status_code == 303
    assert (
        response.headers["location"]
        == "https://github.com/openai/codex/archive/" + "a" * 40 + ".tar.gz"
    )
    assert response.body == b""
    stored_session.scalar.assert_awaited_once()
    stored_session.commit.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["tree", "file", "archive"])
async def test_stored_entry_still_checks_installed_adapter_revision(
    operation, stored_session, monkeypatch
):
    """Stored metadata cannot make an old installed adapter revision readable."""
    from fastapi import HTTPException

    from ge_api.routers import harnesses
    from ge_api.services import harness_sources

    def no_files(*args):
        """Revision validation must reject before package contents are needed."""
        raise AssertionError("read bytes for an obsolete adapter")

    monkeypatch.setattr(harness_sources, "package_source_files", no_files)
    async with httpx.AsyncClient() as client:
        if operation == "tree":
            with pytest.raises(ValueError, match="installed adapter changed"):
                await harness_sources.source_tree(
                    stored_session,
                    client,
                    "archipelago-singleshot",
                    "adapter",
                    requested_revision="sha256:old",
                )
        elif operation == "file":
            with pytest.raises(ValueError, match="installed adapter changed"):
                await source_file(
                    stored_session,
                    client,
                    "archipelago-singleshot",
                    "adapter",
                    "sha256:old",
                    "missing.py",
                )
        else:
            monkeypatch.setattr(harnesses, "package_source_files", lambda _: {})
            with pytest.raises(HTTPException) as error:
                await harnesses.source_archive(
                    SimpleNamespace(user_id="viewer"),
                    stored_session,
                    "archipelago-singleshot",
                    "sha256:old",
                    "adapter",
                )
            assert error.value.status_code == 422
            assert "Installed source changed" in error.value.detail


@pytest.mark.anyio
@pytest.mark.parametrize("refresh", [False, True])
async def test_stored_tree_keeps_requested_revision_ahead_of_refresh(
    stored_session, monkeypatch, refresh
):
    """A saved exact revision avoids HEAD and keeps stored source provenance."""
    from ge_api.services import harness_sources, harness_upstream

    sizes = AsyncMock(return_value={"main.py": 7})
    head = AsyncMock(side_effect=AssertionError("resolved HEAD for a saved revision"))
    monkeypatch.setattr(harness_upstream, "tree_sizes", sizes)
    monkeypatch.setattr(harness_upstream, "head_commit", head)
    async with httpx.AsyncClient() as client:
        tree = await harness_sources.source_tree(
            stored_session, client, "codex", "original", refresh, "b" * 40
        )
    assert tree.repository == "https://github.com/openai/codex"
    assert tree.revision == "b" * 40
    assert tree.paths == ["main.py"]
    assert tree.sizes == {"main.py": 7}
    assert tree.kind == "github"
    assert tree.view == "original"
    assert sizes.await_args.args[2:] == ("openai/codex", "b" * 40)
    assert sizes.await_args.kwargs == {"store": False, "keep": None}
    stored_session.commit.assert_awaited_once()
    head.assert_not_awaited()
