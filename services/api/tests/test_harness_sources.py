"""Source provenance and exact-commit file browsing."""

import base64

import httpx
import pytest

from ge_api.services.harness_sources import (
    repository_name,
    source_file,
    source_location,
)


def test_native_original_is_not_the_harbor_wrapper():
    """Codex source points to Codex; a closed implementation is not relabelled."""
    assert source_location("codex", "original")[0] == "https://github.com/openai/codex"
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
        assert request.url.params["ref"] == revision
        assert request.url.path == "/repos/openai/codex/contents/main.py"
        return httpx.Response(
            200,
            json={
                "type": "file",
                "size": 9,
                "encoding": "base64",
                "content": base64.b64encode(b"print(1)\n").decode(),
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        assert (
            await source_file(client, "codex", "original", revision, "main.py")
            == b"print(1)\n"
        )


async def test_packaged_adapter_identity_and_contents():
    """A GE adapter exposes its shipped Python files under their content identity."""
    from ge_api.services.harness_sources import source_tree

    async with httpx.AsyncClient() as client:
        tree = await source_tree(client, "archipelago-singleshot", "adapter")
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
async def test_installed_harbor_source_needs_no_github_access(name, view):
    """Installed implementations and adapters need no GitHub access."""
    from ge_api.services.harness_sources import source_tree

    def unavailable(request):
        """The private Harbor fork cannot be read anonymously."""
        raise AssertionError("Installed source must not make a GitHub request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as client:
        tree = await source_tree(client, name, view)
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
        source_location("pi", "original")[0] == "https://github.com/earendil-works/pi"
    )
    assert source_location("eve", "original")[0] == "https://github.com/vercel/eve"


def test_library_keeps_every_factory_harness_even_without_original_source():
    """Missing public source never removes a harness or hides its available adapter."""
    from harbor.agents.factory import AgentFactory

    from ge_api.services.agent_catalog import list_agent_catalog

    catalog = {item.id: item for item in list_agent_catalog().items}
    for name in AgentFactory._AGENT_MAP:
        assert name.value in catalog
        assert source_location(name.value, "adapter")[0] == "harbor-package"
    assert "your chosen harness" in catalog["acp"].description
