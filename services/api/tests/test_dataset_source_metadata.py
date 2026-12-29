from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from ge_api.services.dataset_source_metadata import (
    resolve_source_metadata,
    source_upstream_url,
)


async def test_hugging_face_initial_release_in_changelog_beats_repo_creation() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CHANGELOG.md"):
            return httpx.Response(
                200,
                text=(
                    "# Changelog\n\n## v11 (2026-07-06)\nRefresh.\n\n"
                    "## v8 (2026-04-28)\nInitial public release (99 problems).\n"
                ),
            )
        return httpx.Response(
            200,
            json={
                "id": "Anthropic/BioMysteryBench-preview",
                "sha": "a" * 40,
                "createdAt": "2026-04-29T02:55:57.000Z",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "Anthropic/BioMysteryBench-preview", "a" * 40, client=client
        )

    assert result.upstream == (
        "https://huggingface.co/datasets/Anthropic/BioMysteryBench-preview"
    )
    assert result.published_at == datetime(2026, 4, 28, tzinfo=UTC)
    assert result.published_at_kind == "upstream_release"
    assert result.published_at_source == (
        "https://huggingface.co/datasets/Anthropic/BioMysteryBench-preview/"
        f"resolve/{'a' * 40}/CHANGELOG.md"
    )


async def test_hugging_face_uses_oldest_matching_initial_release_section() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CHANGELOG.md"):
            return httpx.Response(
                200,
                text=(
                    "# Changelog\n\n"
                    "## v12 (2026-07-10)\nNotes since the initial public release.\n\n"
                    "## v8 (2026-04-28)\nInitial public release.\n"
                ),
            )
        return httpx.Response(
            200,
            json={"sha": "a" * 40, "createdAt": "2026-04-29T02:55:57Z"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "example/dataset", "a" * 40, client=client
        )

    assert result.published_at == datetime(2026, 4, 28, tzinfo=UTC)


async def test_hugging_face_repo_creation_is_fallback_for_pinned_revision() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CHANGELOG.md"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": "ArtificialAnalysis/AA-Briefcase-Lite",
                "sha": "b" * 40,
                "createdAt": "2026-06-18T21:09:53.000Z",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "ArtificialAnalysis/AA-Briefcase-Lite", "b" * 40, client=client
        )

    assert result.published_at == datetime(2026, 6, 18, 21, 9, 53, tzinfo=UTC)
    assert result.published_at_kind == "upstream_repo_created"
    assert result.published_at_source == (
        "https://huggingface.co/datasets/ArtificialAnalysis/AA-Briefcase-Lite"
    )


async def test_hugging_face_missing_revision_uses_changelog_for_matching_repo_sha() -> (
    None
):
    source_id = "Apexintelligence-AI/ASI-Bench-seed31415"
    revision = "6192234d4b9fdd8657a8054ac12b4cbaa827ea26"

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/revision/{revision}"):
            return httpx.Response(404)
        if request.url.path.endswith(
            "/api/datasets/Apexintelligence-AI/ASI-Bench-seed31415"
        ):
            return httpx.Response(
                200,
                json={
                    "id": source_id,
                    "sha": revision,
                    "createdAt": "2026-07-28T09:59:52.000Z",
                },
            )
        if request.url.path.endswith("/CHANGELOG.md"):
            return httpx.Response(
                200,
                text="# Changelog\n\n## v1 (2026-07-25)\nInitial public release.\n",
            )
        raise AssertionError(f"unexpected metadata request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(source_id, revision, client=client)

    assert result.published_at == datetime(2026, 7, 25, tzinfo=UTC)


async def test_hugging_face_missing_revision_rejects_mismatched_repo_sha() -> None:
    source_id = "example/dataset"
    revision = "a" * 40

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/revision/{revision}"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": source_id,
                "sha": "b" * 40,
                "createdAt": "2026-07-28T09:59:52.000Z",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(source_id, revision, client=client)

    assert result.published_at is None


async def test_hugging_face_missing_revision_rejects_repo_without_sha() -> None:
    source_id = "example/dataset"
    revision = "a" * 40

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/revision/{revision}"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": source_id,
                "createdAt": "2026-07-28T09:59:52.000Z",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(source_id, revision, client=client)

    assert result.published_at is None


async def test_hugging_face_unpinned_fallback_requires_matching_dataset_id() -> None:
    revision = "a" * 40

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/revision/{revision}"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": "someone-else/dataset",
                "createdAt": "2026-07-28T09:59:52.000Z",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "example/dataset", revision, client=client
        )

    assert result.published_at is None


async def test_source_metadata_mismatch_does_not_claim_a_date() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CHANGELOG.md"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": "example/dataset",
                "sha": "c" * 40,
                "createdAt": "2026-01-02T03:04:05Z",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "example/dataset", "d" * 40, client=client
        )

    assert result.published_at is None


async def test_invalid_source_url_does_not_block_metadata_resolution() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        del request
        raise httpx.InvalidURL("invalid source URL")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "example/dataset", "a" * 40, client=client
        )

    assert result.upstream == "https://huggingface.co/datasets/example/dataset"
    assert result.published_at is None


async def test_github_repo_creation_requires_the_pinned_revision() -> None:
    revision = "e" * 40

    def respond(request: httpx.Request) -> httpx.Response:
        if f"/commits/{revision}" in request.url.path:
            return httpx.Response(200, json={"sha": "f" * 40})
        raise AssertionError(
            "repository metadata must not be read for a mismatched commit"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "github:example/dataset", revision, client=client
        )

    assert result.upstream == "https://github.com/example/dataset"
    assert result.published_at is None


async def test_github_repo_creation_is_used_for_a_valid_pinned_revision() -> None:
    revision = "e" * 40

    def respond(request: httpx.Request) -> httpx.Response:
        if f"/commits/{revision}" in request.url.path:
            return httpx.Response(200, json={"sha": revision})
        return httpx.Response(200, json={"created_at": "2026-01-02T03:04:05Z"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "github:example/dataset", revision, client=client
        )

    assert result.published_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert result.published_at_kind == "upstream_repo_created"
    assert result.published_at_source == "https://github.com/example/dataset"


@pytest.mark.parametrize(
    ("source_id", "url"),
    [
        ("example/dataset", "https://huggingface.co/datasets/example/dataset"),
        ("example/dataset (splits)", "https://huggingface.co/datasets/example/dataset"),
        ("github:example/repo", "https://github.com/example/repo"),
        ("github:example/repo @ main", "https://github.com/example/repo"),
        (
            "adapter:example",
            "https://github.com/harbor-framework/harbor/tree/main/adapters/example",
        ),
    ],
)
def test_upstream_url_follows_the_first_word(source_id: str, url: str) -> None:
    """The stored link names the source's own host and drops the words after the id."""
    assert source_upstream_url(source_id) == url


@pytest.mark.parametrize(
    ("source_id", "path", "upstream"),
    [
        (
            "example/dataset (splits)",
            f"/api/datasets/example/dataset/revision/{'a' * 40}",
            "https://huggingface.co/datasets/example/dataset",
        ),
        (
            "github:example/repo @ main",
            f"/repos/example/repo/commits/{'a' * 40}",
            "https://github.com/example/repo",
        ),
    ],
)
async def test_date_lookup_drops_the_words_after_the_id(
    source_id: str, path: str, upstream: str
) -> None:
    """The date is asked for under the id alone, so a noted id keeps its date."""
    asked: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        created = "2026-01-02T03:04:05Z"
        return httpx.Response(
            200, json={"sha": "a" * 40, "createdAt": created, "created_at": created}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(source_id, "a" * 40, client=client)

    assert asked[0] == path
    assert result.upstream == upstream
    assert result.published_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert result.published_at_kind == "upstream_repo_created"
    assert result.published_at_source == upstream


async def test_adapter_id_reports_its_folder_and_claims_no_date() -> None:
    """An adapter without a pinned upstream makes no HTTP call and claims no date."""
    asked: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record any unexpected HTTP request."""
        asked.append(str(request.url))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "adapter:example", "a" * 40, client=client
        )

    assert asked == []
    assert result.upstream == (
        "https://github.com/harbor-framework/harbor/tree/main/adapters/example"
    )
    assert result.published_at is None
    assert result.published_at_source is None
    assert result.published_at_kind is None


async def test_adapter_with_pinned_hf_upstream_resolves_date_with_provenance() -> None:
    """An adapter naming a pinned HF dataset resolves its date, not adapter:*."""
    asked: list[str] = []
    sha = "9" * 40

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve the pinned HF dataset revision and changelog 404."""
        asked.append(request.url.path)
        if (
            request.url.path
            == f"/api/datasets/CodeConflict/cooperbench-dataset/revision/{sha}"
        ):
            return httpx.Response(
                200,
                json={"sha": sha, "createdAt": "2026-04-12T10:20:30Z"},
            )
        if request.url.path.endswith("/CHANGELOG.md"):
            return httpx.Response(404)
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "adapter:cooperbench (harbor/adapters/cooperbench)",
            f"harbor HEAD 2cbe1c06; HF dataset CodeConflict/cooperbench-dataset@{sha}",
            client=client,
        )

    assert asked[0] == f"/api/datasets/CodeConflict/cooperbench-dataset/revision/{sha}"
    assert all("adapter" not in path for path in asked)
    assert result.upstream == (
        "https://github.com/harbor-framework/harbor/tree/main/adapters/cooperbench"
    )
    assert result.published_at == datetime(2026, 4, 12, 10, 20, 30, tzinfo=UTC)
    assert (
        result.published_at_source
        == "https://huggingface.co/datasets/CodeConflict/cooperbench-dataset"
    )
    assert result.published_at_kind == "upstream_repo_created"


async def test_adapter_with_pinned_github_upstream_resolves_date_with_provenance() -> (
    None
):
    """An adapter naming a GitHub repo with a 40-hex revision verifies that commit."""
    asked: list[str] = []
    sha = "b" * 40

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve the pinned GitHub commit and repository creation timestamp."""
        asked.append(request.url.path)
        if request.url.path == f"/repos/PatrickHua/ResearchCodeBench/commits/{sha}":
            return httpx.Response(200, json={"sha": sha})
        if request.url.path == "/repos/PatrickHua/ResearchCodeBench":
            return httpx.Response(200, json={"created_at": "2026-03-10T08:00:00Z"})
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "adapter:research-code-bench "
            "(upstream github.com/PatrickHua/ResearchCodeBench.)",
            sha,
            client=client,
        )

    assert asked == [
        f"/repos/PatrickHua/ResearchCodeBench/commits/{sha}",
        "/repos/PatrickHua/ResearchCodeBench",
    ]
    assert result.upstream == (
        "https://github.com/harbor-framework/harbor/tree/main/adapters/research-code-bench"
    )
    assert result.published_at == datetime(2026, 3, 10, 8, 0, 0, tzinfo=UTC)
    assert (
        result.published_at_source == "https://github.com/PatrickHua/ResearchCodeBench"
    )
    assert result.published_at_kind == "upstream_repo_created"


@pytest.mark.parametrize(
    ("source_id", "revision"),
    [
        ("adapter:dacode (github.com/yiyihum/da-code)", "UNPINNED"),
        (
            "adapter:example (github.com/harbor-framework/harbor)",
            "c" * 40,
        ),
        (
            "adapter:example",
            "harbor-registry/example (github.com/laude-institute/harbor-datasets)",
        ),
    ],
)
async def test_adapter_ignores_unpinned_or_harbor_repo_references(
    source_id: str, revision: str
) -> None:
    """Unpinned adapters and Harbor repo refs make no HTTP requests."""
    asked: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record any unexpected HTTP request."""
        asked.append(str(request.url))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(source_id, revision, client=client)

    assert asked == []
    assert result.published_at is None
    assert result.published_at_source is None
    assert result.published_at_kind is None


async def test_adapter_with_mismatched_pinned_sha_claims_no_date() -> None:
    """An adapter whose pinned upstream SHA disagrees claims no date or provenance."""
    sha = "d" * 40

    def respond(request: httpx.Request) -> httpx.Response:
        """Return a different commit SHA for the pinned GitHub repository."""
        if request.url.path == f"/repos/org/bench/commits/{sha}":
            return httpx.Response(200, json={"sha": "e" * 40})
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve_source_metadata(
            "adapter:bench (github.com/org/bench)", sha, client=client
        )

    assert result.upstream == (
        "https://github.com/harbor-framework/harbor/tree/main/adapters/bench"
    )
    assert result.published_at is None
    assert result.published_at_source is None
    assert result.published_at_kind is None
