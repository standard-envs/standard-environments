"""npm packument -> stable releases. Fixtures are trimmed copies of the
real `registry.npmjs.org` packuments for the three Harbor harness CLIs."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ge_core.adapters.npm_releases import (
    MAX_PACKUMENT_BYTES,
    fetch_npm_packument,
    stable_npm_releases,
)
from ge_core.harbor.harness_releases import HARNESS_RELEASES

FIXTURES = Path(__file__).parent / "fixtures" / "npm"


def _load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text())


def test_codex_fixture_keeps_only_stable_versions() -> None:
    payload = _load("codex-packument.json")
    releases = stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])

    versions = {release.version for release in releases}
    assert versions == {"0.156.1", "0.155.0", "0.154.0", "0.54.0"}
    assert "0.156.1-linux-x64" not in versions
    assert "0.158.0-alpha.3" not in versions


def test_gemini_fixture_keeps_only_the_stable_version() -> None:
    payload = _load("gemini-cli-packument.json")
    releases = stable_npm_releases(payload, row=HARNESS_RELEASES["gemini-cli"])

    versions = {release.version for release in releases}
    assert versions == {"0.60.0"}
    assert "0.61.0-preview.0" not in versions
    assert not any("nightly" in v for v in versions)


def test_claude_code_fixture_keeps_its_stable_versions() -> None:
    payload = _load("claude-code-packument.json")
    releases = stable_npm_releases(payload, row=HARNESS_RELEASES["claude-code"])

    versions = {release.version for release in releases}
    assert versions == {"2.1.0", "2.1.1", "2.1.10"}


def test_a_deprecated_version_is_flagged() -> None:
    payload = _load("codex-packument.json")
    releases = stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])

    by_version = {release.version: release for release in releases}
    assert by_version["0.54.0"].deprecated is True
    assert by_version["0.156.1"].deprecated is False


def test_published_at_comes_from_the_time_entry() -> None:
    payload = _load("codex-packument.json")
    releases = stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])

    by_version = {release.version: release for release in releases}
    assert by_version["0.156.1"].published_at == datetime(
        2026, 9, 23, 2, 45, 25, 210000, tzinfo=UTC
    )


@pytest.mark.parametrize("stamp", [None, "not-a-time", 12])
def test_an_admitted_version_without_a_publish_time_rejects_the_listing(
    stamp: object,
) -> None:
    """Codex, PR 489: a partial listing would withdraw the damaged version."""
    row = HARNESS_RELEASES["codex"]
    time = {"1.0.1": "2026-09-01T00:00:00.000Z"}
    if stamp is not None:
        time["1.0.0"] = stamp  # type: ignore[assignment]
    payload: dict[str, object] = {"versions": {"1.0.0": {}, "1.0.1": {}}, "time": time}
    with pytest.raises(ValueError, match="publish time"):
        stable_npm_releases(payload, row=row)


def test_an_unadmitted_version_without_a_publish_time_is_ignored() -> None:
    row = HARNESS_RELEASES["codex"]
    payload: dict[str, object] = {
        "versions": {"1.0.0-alpha.1": {}, "1.0.1": {}},
        "time": {"1.0.1": "2026-09-01T00:00:00.000Z"},
    }
    assert [r.version for r in stable_npm_releases(payload, row=row)] == ["1.0.1"]


@pytest.mark.parametrize("payload", [None, [], "not-a-packument", 42])
def test_a_non_object_packument_is_invalid(payload: object) -> None:
    with pytest.raises(ValueError, match="packument is invalid"):
        stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])


@pytest.mark.parametrize(
    "payload",
    [
        {"versions": "not-a-dict", "time": {}},
        {"versions": {}, "time": "not-a-dict"},
        {"versions": {}},
    ],
)
def test_a_packument_missing_versions_or_time_is_invalid(payload: object) -> None:
    with pytest.raises(ValueError, match="packument is invalid"):
        stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])


async def test_fetch_npm_packument_returns_the_parsed_json() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://registry.npmjs.org/@openai/codex"
        return httpx.Response(200, json={"name": "@openai/codex"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        payload = await fetch_npm_packument("@openai/codex", http=http)
    assert payload == {"name": "@openai/codex"}


async def test_fetch_npm_packument_rejects_an_http_error() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError, match="packument is unavailable"):
            await fetch_npm_packument("@openai/codex", http=http)


async def test_fetch_npm_packument_rejects_invalid_json() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError, match="packument is invalid"):
            await fetch_npm_packument("@openai/codex", http=http)


async def test_fetch_npm_packument_rejects_a_packument_over_the_size_cap() -> None:
    oversized = b"[" + b"0" * (MAX_PACKUMENT_BYTES + 1) + b"]"

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=oversized)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError, match="packument is too large"):
            await fetch_npm_packument("@openai/codex", http=http)


async def test_an_oversized_chunk_is_refused_before_it_is_buffered(monkeypatch) -> None:
    """Codex, PR 489: the cap bounds the buffer, not just the check after it."""
    from ge_core.adapters import npm_releases

    class Bounded(bytearray):
        def extend(self, chunk) -> None:  # type: ignore[override]
            assert len(self) + len(chunk) <= npm_releases.MAX_PACKUMENT_BYTES
            super().extend(chunk)

    monkeypatch.setattr(npm_releases, "bytearray", Bounded, raising=False)
    monkeypatch.setattr(npm_releases, "MAX_PACKUMENT_BYTES", 8)

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"versions": {}}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError, match="packument is too large"):
            await fetch_npm_packument("@openai/codex", http=http)


@pytest.mark.parametrize("meta", [None, "1.0.0", 3])
def test_non_object_version_metadata_rejects_the_listing(meta: object) -> None:
    """Codex, PR 489: a corrupt entry must not read as undeprecated."""
    payload = {
        "versions": {"1.0.0": meta, "1.0.1": {}},
        "time": {
            "1.0.0": "2026-09-01T00:00:00.000Z",
            "1.0.1": "2026-09-02T00:00:00.000Z",
        },
    }
    with pytest.raises(ValueError, match="1.0.0"):
        stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])


def test_a_publish_time_without_an_offset_rejects_the_listing() -> None:
    """Codex, PR 489: a naive time cannot be stored as timestamptz."""
    payload = {"versions": {"1.0.0": {}}, "time": {"1.0.0": "2026-09-01T00:00:00"}}
    with pytest.raises(ValueError, match="publish time"):
        stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])


def test_an_empty_deprecation_message_is_npms_undeprecate() -> None:
    """Codex, PR 489: `npm deprecate <pkg>@<v> ""` writes an empty message."""
    payload = {
        "versions": {"1.0.0": {"deprecated": ""}, "1.0.1": {"deprecated": "use 1.0.2"}},
        "time": {
            "1.0.0": "2026-09-01T00:00:00.000Z",
            "1.0.1": "2026-09-02T00:00:00.000Z",
        },
    }
    releases = {
        r.version: r.deprecated
        for r in stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])
    }
    assert releases == {"1.0.0": False, "1.0.1": True}


async def test_a_trickled_packument_hits_the_total_deadline(monkeypatch) -> None:
    """Codex, PR 489: HTTPX's timeout is per read, so a trickle never trips it."""
    import asyncio

    from ge_core.adapters import npm_releases

    monkeypatch.setattr(npm_releases, "FETCH_DEADLINE_SECONDS", 0.2)

    async def trickle():
        while True:
            await asyncio.sleep(0.05)
            yield b" "

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=trickle())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError, match="timed out"):
            await asyncio.wait_for(
                fetch_npm_packument("@openai/codex", http=http), timeout=5
            )


@pytest.mark.parametrize("deprecated", [False, None, 3, ["x"]])
def test_a_malformed_deprecation_field_rejects_the_listing(deprecated: object) -> None:
    """Codex, PR 489: a corrupt field must not re-enable a withdrawn release."""
    payload = {
        "versions": {"1.0.0": {"deprecated": deprecated}},
        "time": {"1.0.0": "2026-09-01T00:00:00.000Z"},
    }
    with pytest.raises(ValueError, match="deprecation"):
        stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])


def test_a_release_with_a_linux_build_carries_its_listing_artifact() -> None:
    """The main VM installs the npm platform build Harbor's installer resolves."""
    payload = _load("codex-packument.json")
    releases = stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])

    artifact = {r.version: r.artifact for r in releases}["0.156.1"]
    assert artifact == {
        "url": "https://registry.npmjs.org/@openai/codex/-/codex-0.156.1-linux-x64.tgz",
        # The registry's base64 sha512 `integrity`, as hex.
        "digest": "sha512:"
        "d9e3e8d3080e72738d2acbb3a7cbc18ce98d63e21db0a6a8b9a0c321d88aabd1"
        "ce58db95fc6236d8e7977edd80ff519aa0bef589cb4ed3fa4b02c0849d0eb07b",
        "member": "package/vendor/x86_64-unknown-linux-musl/bin/codex",
        "helpers": [
            "package/vendor/x86_64-unknown-linux-musl/bin/codex-code-mode-host"
        ],
    }


def test_a_release_without_a_linux_build_has_no_artifact() -> None:
    """115 of 197 stable codex releases predate the per-platform builds (2026-10-01)."""
    payload = _load("codex-packument.json")
    releases = stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])

    assert {r.version: r.artifact for r in releases}["0.155.0"] is None


def test_a_row_without_an_artifact_recipe_records_none() -> None:
    """Claude Code lists over Anthropic's API, so its releases carry no artifact."""
    payload = _load("claude-code-packument.json")
    releases = stable_npm_releases(payload, row=HARNESS_RELEASES["claude-code"])

    assert all(release.artifact is None for release in releases)


def test_a_linux_build_with_a_malformed_integrity_rejects_the_listing() -> None:
    """A digest that cannot be checked must not reach the catalog."""
    payload = _load("codex-packument.json")
    payload["versions"]["0.156.1-linux-x64"]["dist"]["integrity"] = "sha1-abc"

    with pytest.raises(ValueError, match="0.156.1"):
        stable_npm_releases(payload, row=HARNESS_RELEASES["codex"])
