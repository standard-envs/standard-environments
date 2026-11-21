"""Source provenance and exact-commit file browsing."""

import httpx
import pytest
import sqlalchemy as sa

from ge_api.db.tables import HarnessUpstreamTree
from ge_api.services.harness_sources import (
    is_exact_commit,
    repository_name,
    source_file,
    source_location,
)


async def stored_sizes(session, repo: str, revision: str) -> dict[str, int] | None:
    """The file sizes stored for one commit, or None before its first listing."""
    return await session.scalar(
        sa.select(HarnessUpstreamTree.sizes).where(
            HarnessUpstreamTree.repo == repo, HarnessUpstreamTree.revision == revision
        )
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


async def test_packaged_adapter_identity_and_contents(session):
    """A GE adapter exposes its shipped Python files under their content identity."""
    from ge_api.services.harness_sources import source_tree

    async with httpx.AsyncClient() as client:
        tree = await source_tree(session, client, "archipelago-singleshot", "adapter")
        assert tree.revision.startswith("sha256:")
        assert tree.entrypoints
        content = await source_file(
            client,
            "archipelago-singleshot",
            "adapter",
            tree.revision,
            tree.entrypoints[0],
        )
        assert len(content) == tree.sizes[tree.entrypoints[0]]
        assert b"class " in content
        with pytest.raises(ValueError, match="changed"):
            await source_file(
                client,
                "archipelago-singleshot",
                "adapter",
                "sha256:" + "0" * 64,
                tree.entrypoints[0],
            )


@pytest.mark.parametrize(
    "name,view",
    [
        ("terminus-2", "original"),
        ("oracle", "original"),
        ("codex", "adapter"),
        ("claude-code", "adapter"),
    ],
)
async def test_installed_harbor_source_needs_no_github_access(session, name, view):
    """Installed implementations and adapters need no GitHub access."""
    from ge_api.services.harness_sources import source_tree

    def unavailable(request):
        """The private Harbor fork cannot be read anonymously."""
        raise AssertionError("Installed source must not make a GitHub request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as client:
        tree = await source_tree(session, client, name, view)
        assert tree.entrypoints
        assert tree.revision.startswith("sha256:")
        path = next(path for path in tree.entrypoints if tree.sizes[path] > 0)
        content = await source_file(client, name, view, tree.revision, path)
        assert content
        assert len(content) == tree.sizes[path]
        with pytest.raises(ValueError, match="changed"):
            await source_file(client, name, view, "sha256:" + "0" * 64, path)
        with pytest.raises(LookupError):
            await source_file(
                client, name, view, tree.revision, "src/harbor/missing.py"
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


async def test_public_tree_uses_git_refs_and_stored_archive_metadata(session):
    """Many file reads consume no anonymous GitHub REST quota."""
    from ge_api.services.harness_sources import source_tree
    from ge_core.harness_package import pack

    revision = "b" * 40
    calls = []

    def answer(request):
        """Serve Git's advertised HEAD, its archive, and raw immutable source."""
        calls.append(request.url.host)
        if request.url.host == "github.com":
            return httpx.Response(
                200,
                content=b"003f"
                + revision.encode()
                + b" HEAD\x00symref=HEAD:refs/heads/main\n",
            )
        if request.url.host == "codeload.github.com":
            assert request.url.path.endswith(revision)
            return httpx.Response(
                200, content=pack({"repo-root/main.py": b"print(1)\n"})
            )
        assert request.url.host == "raw.githubusercontent.com"
        return httpx.Response(200, content=b"print(1)\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        tree = await source_tree(session, client, "codex", "original")
        assert tree.paths == ["main.py"]
        assert tree.kind == "github"
        await source_tree(
            session, client, "codex", "original", requested_revision=tree.revision
        )
        assert (
            await source_file(client, "codex", "original", tree.revision, "main.py")
            == b"print(1)\n"
        )
    assert calls == ["github.com", "codeload.github.com", "raw.githubusercontent.com"]


async def test_large_public_tree_uses_stored_metadata_fallback(session, monkeypatch):
    """Media-heavy repositories remain browsable without per-file API requests."""
    from ge_api.services import harness_upstream

    monkeypatch.setattr(harness_upstream, "MAX_ARCHIVE", 1)
    hosts = []

    def answer(request):
        """An oversized archive falls back to one exact-commit metadata response."""
        hosts.append(request.url.host)
        if request.url.host == "codeload.github.com":
            return httpx.Response(200, content=b"too big")
        assert request.url.path.endswith("a" * 40)
        return httpx.Response(
            200,
            json={
                "tree": [
                    {"path": "main.py", "type": "blob", "mode": "100644", "size": 9}
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        for _ in range(2):
            assert await harness_upstream.tree_sizes(
                session, client, "example/source", "a" * 40, store=True
            ) == {"main.py": 9}
    assert hosts == ["codeload.github.com", "api.github.com"]
    assert await stored_sizes(session, "example/source", "a" * 40) == {"main.py": 9}


async def test_public_tree_fallback_bounds_metadata_entries(session, monkeypatch):
    """Oversized metadata trees are refused before constructing or storing paths."""
    from ge_api.services import harness_upstream

    monkeypatch.setattr(harness_upstream, "MAX_ARCHIVE", 1)
    monkeypatch.setattr(harness_upstream, "MAX_TREE_ENTRIES", 1, raising=False)

    def answer(request):
        """Require metadata fallback, with more entries than its browsing budget."""
        if request.url.host == "codeload.github.com":
            return httpx.Response(200, content=b"too big")
        return httpx.Response(
            200,
            json={
                "tree": [
                    {"path": "one.py", "type": "blob", "mode": "100644", "size": 1},
                    {"path": "two.py", "type": "blob", "mode": "100644", "size": 1},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        with pytest.raises(ValueError, match="count"):
            await harness_upstream.tree_sizes(
                session, client, "example/large", "a" * 40, store=True
            )
    assert await stored_sizes(session, "example/large", "a" * 40) is None


@pytest.mark.parametrize(
    "name", ["pathology-json-agent", "digital-hospital-role-agent"]
)
def test_external_source_provider_has_an_actionable_unavailable_message(name):
    """Catalog sources outside GitHub remain discoverable without invalid fetches."""
    with pytest.raises(
        LookupError, match="Browse the upstream source at https://huggingface.co/"
    ):
        source_location(name, "original")


async def test_fallback_tree_parsing_runs_off_the_event_loop(session, monkeypatch):
    """Fallback JSON decoding and path validation do not occupy the API loop."""
    import threading

    from ge_api.services import harness_upstream

    loop_thread = threading.get_ident()
    parsing_threads = []
    original_loads = harness_upstream.json.loads
    original_safe_path = harness_upstream.safe_path

    def decode(data):
        """Record where potentially large JSON payloads are decoded."""
        parsing_threads.append(threading.get_ident())
        return original_loads(data)

    def validate(path):
        """Record the thread for per-entry metadata validation."""
        parsing_threads.append(threading.get_ident())
        return original_safe_path(path)

    async def read(client, url, limit):
        """Force the bounded metadata fallback without external requests."""
        if "codeload" in url:
            raise harness_upstream.SourceBudgetExceeded("archive budget")
        return b'{"tree":[{"path":"main.py","type":"blob","mode":"100644","size":9}]}'

    monkeypatch.setattr(harness_upstream, "read_bounded", read)
    monkeypatch.setattr(harness_upstream.json, "loads", decode)
    monkeypatch.setattr(harness_upstream, "safe_path", validate)
    async with httpx.AsyncClient() as client:
        assert await harness_upstream.tree_sizes(
            session, client, "example/thread", "a" * 40
        ) == {"main.py": 9}
    assert len(parsing_threads) == 2
    assert all(thread != loop_thread for thread in parsing_threads)


async def test_packaged_adapter_tree_rejects_stale_revision(session):
    """A saved adapter link cannot silently switch to newly installed source."""
    from ge_api.services.harness_sources import source_tree

    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="installed adapter changed"):
            await source_tree(
                session,
                client,
                "archipelago-singleshot",
                "adapter",
                requested_revision="sha256:" + "0" * 64,
            )


@pytest.mark.parametrize("operation", ["tree", "file", "archive"])
async def test_packaged_source_reads_run_off_loop(session, monkeypatch, operation):
    """Hashing and package reads use workers in every public source operation."""
    import threading
    from importlib.resources import files
    from pathlib import Path

    from ge_api.routers.harnesses import source_archive
    from ge_api.services.harness_sources import source_tree
    from ge_core.harbor.custom_agent_loader import custom_agent_binding
    from ge_core.harbor.source_identity import custom_agent_source_paths
    from ge_core.harness_package import unpack

    binding = custom_agent_binding("archipelago-singleshot")
    expected = {
        path: files("ge_core").joinpath(path).read_bytes()
        for path in custom_agent_source_paths(binding)
    }
    revision = source_location("archipelago-singleshot", "adapter").revision
    loop_thread = threading.get_ident()
    reads = []
    original_read = Path.read_bytes

    def read(path):
        """Observe all filesystem reads, including the source identity closure."""
        reads.append(threading.get_ident())
        return original_read(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    async with httpx.AsyncClient() as client:
        if operation == "tree":
            tree = await source_tree(
                session, client, "archipelago-singleshot", "adapter"
            )
            assert tree.kind == "ge"
            assert tree.repository == "ge-package"
            assert tree.revision == revision
            assert set(tree.paths) == set(expected)
        elif operation == "file":
            await source_file(
                client,
                "archipelago-singleshot",
                "adapter",
                revision,
                "benchmark_agents/model.py",
            )
        else:
            tree = await source_tree(
                session, client, "archipelago-singleshot", "adapter"
            )
            response = await source_archive(
                None, "archipelago-singleshot", tree.revision, "adapter"
            )
            contents = unpack(bytes(response.body))
            assert set(contents) == set(tree.paths) == set(expected)
            assert contents == expected
            assert tree.sizes == {
                path: len(content) for path, content in contents.items()
            }
            assert response.media_type == "application/gzip"
    assert reads
    assert all(thread != loop_thread for thread in reads)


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


@pytest.mark.parametrize("budget", ["members", "expanded"])
@pytest.mark.parametrize("truncated", [False, True])
async def test_archive_tree_budget_fallback_never_stores_rejected_metadata(
    session, monkeypatch, budget, truncated
):
    """Only successful fallback metadata can enter a commit's stored tree."""
    from ge_api.services import harness_upstream

    data = oversized_metadata_archive(monkeypatch, budget)
    key = ("example/budget", "d" * 40)
    requests = []

    def answer(request):
        """Return an oversized archive followed by independent GitHub metadata."""
        requests.append(request.url.host)
        if request.url.host == "codeload.github.com":
            return httpx.Response(200, content=data)
        return httpx.Response(
            200,
            json={
                "truncated": truncated,
                "tree": [
                    {
                        "path": "fallback.py",
                        "type": "blob",
                        "mode": "100644",
                        "size": 1,
                    },
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        if truncated:
            with pytest.raises(ValueError, match="incomplete"):
                await harness_upstream.tree_sizes(session, client, *key, store=True)
            assert await stored_sizes(session, *key) is None
        else:
            assert await harness_upstream.tree_sizes(
                session, client, *key, store=True
            ) == {"fallback.py": 1}
            assert await stored_sizes(session, *key) == {"fallback.py": 1}
    assert requests == ["codeload.github.com", "api.github.com"]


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
