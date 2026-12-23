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


async def test_adapter_id_reports_its_folder_and_claims_no_date() -> None:
    """An adapter has no dataset to date, and its link is still the adapter folder."""
    transport = httpx.MockTransport(lambda request: httpx.Response(404))

    async with httpx.AsyncClient(transport=transport) as client:
        result = await resolve_source_metadata(
            "adapter:example", "a" * 40, client=client
        )

    assert result.upstream == (
        "https://github.com/harbor-framework/harbor/tree/main/adapters/example"
    )
    assert result.published_at is None
