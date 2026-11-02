"""GitHub releases -> stable releases with their linux artifacts. The fixture is the
real `google-antigravity/antigravity-cli` releases body recorded 2026-10-01."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ge_core.adapters.github_releases import (
    fetch_github_releases,
    stable_github_releases,
)
from ge_core.harbor.harness_releases import (
    HarnessRelease,
    ReleaseArtifact,
    ReleaseSource,
    harness_release,
)

FIXTURE = (
    Path(__file__).parent / "fixtures" / "cli_listing" / "agy-github-releases.json"
)
RELEASES_URL = (
    "https://api.github.com/repos/google-antigravity/antigravity-cli/releases"
)
_AGY = HarnessRelease(
    harness="antigravity-cli",
    version_kwarg="version",
    source=ReleaseSource.GITHUB,
    package="google-antigravity/antigravity-cli",
    version_shape=r"^\d+\.\d+\.\d+$",
    self_reports_version=False,
    artifact=ReleaseArtifact(
        member="antigravity",
        github_assets={
            "linux_x64": "agy_cli_linux_x64.tar.gz",
            "linux_x64_musl": "agy_cli_linux_x64_musl.tar.gz",
            "linux_arm64": "agy_cli_linux_arm64.tar.gz",
            "linux_arm64_musl": "agy_cli_linux_arm64_musl.tar.gz",
        },
    ),
    digests_kwarg="version_digests",
)


def _body() -> list[dict]:
    return json.loads(FIXTURE.read_text())


def test_the_recorded_body_yields_every_release_with_its_linux_artifact() -> None:
    releases = {r.version: r for r in stable_github_releases(_body(), row=_AGY)}

    assert len(releases) == 57
    assert {"1.0.4", "1.2.14"} <= set(releases)
    newest = releases["1.2.14"]
    assert newest.published_at == datetime(2026, 9, 30, 4, 3, 27, tzinfo=UTC)
    assert newest.deprecated is False
    assert newest.artifact is not None
    assert newest.artifact["url"] == (
        "https://github.com/google-antigravity/antigravity-cli/releases/download/"
        "1.2.14/agy_cli_linux_x64.tar.gz"
    )
    assert newest.artifact["digest"] == (
        "sha256:68cf4d221cb62e0289245439d3d37f599bdc8e0c4e1e3dae03f326463a0c26dc"
    )
    assert newest.artifact["member"] == "antigravity"


def test_trials_get_every_linux_digest_the_release_carries() -> None:
    releases = {r.version: r for r in stable_github_releases(_body(), row=_AGY)}

    newest = releases["1.2.14"].artifact
    assert newest is not None
    assert set(newest["platform_digests"]) == {
        "linux_x64",
        "linux_x64_musl",
        "linux_arm64",
        "linux_arm64_musl",
    }
    oldest = releases["1.0.4"].artifact
    assert oldest is not None
    assert set(oldest["platform_digests"]) == {"linux_x64", "linux_arm64"}


def test_the_live_row_records_the_musl_builds_a_release_ships() -> None:
    """The registry row, not a test double, names every linux asset agy publishes."""
    row = harness_release("antigravity-cli")
    assert row is not None
    newest = {r.version: r for r in stable_github_releases(_body(), row=row)}["1.2.14"]

    assert newest.artifact is not None
    assert set(newest.artifact["platform_digests"]) == {
        "linux_x64",
        "linux_x64_musl",
        "linux_arm64",
        "linux_arm64_musl",
    }


@pytest.mark.parametrize("flag", ["draft", "prerelease"])
def test_a_draft_or_prerelease_is_skipped(flag: str) -> None:
    body = copy.deepcopy(_body())
    body[0][flag] = True

    versions = {r.version for r in stable_github_releases(body, row=_AGY)}
    assert "1.2.14" not in versions


def test_a_tag_outside_the_version_shape_is_skipped() -> None:
    body = copy.deepcopy(_body())
    body[0]["tag_name"] = "1.2.15-beta"

    versions = {r.version for r in stable_github_releases(body, row=_AGY)}
    assert "1.2.15-beta" not in versions
    assert len(versions) == 56


def test_a_release_whose_linux_build_is_not_uploaded_yet_is_skipped() -> None:
    """Review finding (2026-10-02): cataloged without digests it became the default
    pick and every agy launch was refused; the next sync adds it once uploaded."""
    body = copy.deepcopy(_body())
    body[0]["assets"] = [
        a for a in body[0]["assets"] if a["name"] != "agy_cli_linux_x64.tar.gz"
    ]

    versions = {r.version for r in stable_github_releases(body, row=_AGY)}
    assert "1.2.14" not in versions
    assert len(versions) == 56


def test_an_asset_digest_that_is_not_sha256_rejects_the_listing() -> None:
    body = copy.deepcopy(_body())
    body[0]["assets"][0]["digest"] = "md5:abc"

    with pytest.raises(ValueError, match="1.2.14"):
        stable_github_releases(body, row=_AGY)


def test_a_release_without_a_publish_time_rejects_the_listing() -> None:
    body = copy.deepcopy(_body())
    body[0]["published_at"] = None

    with pytest.raises(ValueError, match="1.2.14"):
        stable_github_releases(body, row=_AGY)


@pytest.mark.parametrize("payload", [{}, None, "x", [1]])
def test_a_body_that_is_not_a_release_list_is_invalid(payload: object) -> None:
    with pytest.raises(ValueError, match="invalid"):
        stable_github_releases(payload, row=_AGY)


async def test_fetch_follows_pages_until_a_short_one() -> None:
    body = _body()
    pages = {1: body[:30] * 4, 2: body[:3]}
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        page = int(request.url.params["page"])
        return httpx.Response(200, json=pages[page][:100])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        releases = await fetch_github_releases(
            "google-antigravity/antigravity-cli", http=http
        )

    assert len(releases) == 103
    assert seen == [
        f"{RELEASES_URL}?per_page=100&page=1",
        f"{RELEASES_URL}?per_page=100&page=2",
    ]


async def test_fetch_sends_the_token_a_build_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An image build authenticates, so it spends no anonymous quota at its address."""
    monkeypatch.setenv("GE_RELEASES_TOKEN", "build-token")
    seen: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await fetch_github_releases("google-antigravity/antigravity-cli", http=http)

    assert seen == ["Bearer build-token"]


async def test_fetch_stays_anonymous_without_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker's hourly release sync carries no token and still reads the listing."""
    monkeypatch.delenv("GE_RELEASES_TOKEN", raising=False)
    seen: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await fetch_github_releases("google-antigravity/antigravity-cli", http=http)

    assert seen == [None]


async def test_fetch_ignores_a_gh_login_in_the_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GH_TOKEN belongs to `gh` and git's logins, so the lookup never reads it."""
    monkeypatch.delenv("GE_RELEASES_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "someone-elses-login")
    seen: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await fetch_github_releases("google-antigravity/antigravity-cli", http=http)

    assert seen == [None]


async def test_fetch_rejects_an_http_error() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError, match="unavailable"):
            await fetch_github_releases("google-antigravity/antigravity-cli", http=http)


async def test_fetch_rejects_a_body_that_is_not_a_list() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "Not Found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError, match="invalid"):
            await fetch_github_releases("google-antigravity/antigravity-cli", http=http)
