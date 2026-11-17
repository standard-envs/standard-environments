"""The control-plane image's baked CLIs: each listing CLI's newest release, as rows
the stdlib installer reads; fixtures are the registries' recorded responses."""

from __future__ import annotations

import json
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ge_core.baked_clis import IMAGE_PLATFORM, baked_rows, newest_release, render_rows
from ge_core.harbor.harness_releases import CatalogRelease
from ge_core.pinned_clis import _row, pinned_cli

FIXTURES = Path(__file__).parent / "fixtures"
CODEX = json.loads((FIXTURES / "npm" / "codex-packument.json").read_text())
AGY = json.loads((FIXTURES / "cli_listing" / "agy-github-releases.json").read_text())


def _registries(request: httpx.Request) -> httpx.Response:
    """The npm registry and GitHub's releases API, as they answered when recorded."""
    if (
        request.url.host == "registry.npmjs.org"
        and request.url.path == "/@openai/codex"
    ):
        return httpx.Response(200, json=CODEX)
    if request.url.path == "/repos/google-antigravity/antigravity-cli/releases":
        page = int(request.url.params["page"])
        return httpx.Response(200, json=AGY if page == 1 else [])
    return httpx.Response(404)


async def _rows() -> list[dict]:
    """The rows `baked_rows` resolves against the recorded registries."""
    async with httpx.AsyncClient(transport=httpx.MockTransport(_registries)) as http:
        return await baked_rows(http)


async def test_each_listing_cli_bakes_its_newest_release() -> None:
    """codex from npm and agy from GitHub, each at its newest live release."""
    rows = {row["name"]: row for row in await _rows()}

    # claude-code and grok list over HTTP. cursor's channel names no linux
    # digest, so the image bakes the digest-pinned package.
    assert set(rows) == {"codex", "agy", "cursor"}
    pinned = pinned_cli("cursor")
    assert pinned is not None
    assert rows["cursor"]["version"] == pinned.version
    assert rows["cursor"]["artifacts"][IMAGE_PLATFORM] == {
        "url": pinned.artifacts[IMAGE_PLATFORM].url,
        "digest": pinned.artifacts[IMAGE_PLATFORM].digest,
        "member": "cursor-agent",
        "tree": "dist-package",
    }
    assert rows["codex"]["version"] == "0.156.1"
    assert rows["codex"]["artifacts"][IMAGE_PLATFORM] == {
        "url": "https://registry.npmjs.org/@openai/codex/-/codex-0.156.1-linux-x64.tgz",
        "digest": "sha512:d9e3e8d3080e72738d2acbb3a7cbc18ce98d63e21db0a6a8b9a0c3"
        "21d88aabd1ce58db95fc6236d8e7977edd80ff519aa0bef589cb4ed3fa4b02c0849d0eb07b",
        "member": "package/vendor/x86_64-unknown-linux-musl/bin/codex",
        "helpers": [
            "package/vendor/x86_64-unknown-linux-musl/bin/codex-code-mode-host"
        ],
    }
    assert rows["agy"]["version"] == "1.2.14"
    assert rows["agy"]["artifacts"][IMAGE_PLATFORM]["digest"] == (
        "sha256:68cf4d221cb62e0289245439d3d37f599bdc8e0c4e1e3dae03f326463a0c26dc"
    )


async def test_a_baked_row_keeps_its_clis_run_fields() -> None:
    """agy's auto-update switch and sign-in path come from its pinned row only."""
    agy = next(row for row in await _rows() if row["name"] == "agy")
    pinned = pinned_cli("agy")
    assert pinned is not None

    assert agy["env"] == dict(pinned.env)
    assert agy["signin_file"] == pinned.signin_file
    assert agy["signin_refusal"] == pinned.signin_refusal


async def test_the_rendered_rows_load_as_the_installers_rows() -> None:
    """The rendered document passes the stdlib installer's own row validation."""
    rows = await _rows()

    parsed = [_row(raw) for raw in tomllib.loads(render_rows(rows))["cli"]]

    assert [(cli.name, cli.version) for cli in parsed] == [
        (row["name"], row["version"]) for row in rows
    ]
    agy = next(cli for cli in parsed if cli.name == "agy")
    assert dict(agy.env) == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    assert agy.artifacts[IMAGE_PLATFORM].member == "antigravity"
    codex = next(cli for cli in parsed if cli.name == "codex")
    assert codex.artifacts[IMAGE_PLATFORM].helpers == (
        "package/vendor/x86_64-unknown-linux-musl/bin/codex-code-mode-host",
    )
    cursor = next(cli for cli in parsed if cli.name == "cursor")
    assert cursor.artifacts[IMAGE_PLATFORM].tree == "dist-package"


def _release(version: str, day: int, *, deprecated=False, artifact=True):
    """A catalog release published on day `day` of October 2026."""
    return CatalogRelease(
        version=version,
        published_at=datetime(2026, 10, day, tzinfo=UTC),
        deprecated=deprecated,
        artifact={"url": "https://x", "digest": "sha256:0", "member": "b"}
        if artifact
        else None,
    )


def test_newest_skips_deprecated_and_buildless_releases() -> None:
    """Deprecated releases and releases with no linux build are never baked."""
    releases = [
        _release("1.0.0", 1),
        _release("1.1.0", 3, deprecated=True),
        _release("1.0.1", 2),
        _release("1.2.0", 4, artifact=False),
    ]

    newest = newest_release(releases)

    assert newest is not None and newest.version == "1.0.1"
    assert newest_release([]) is None


async def test_a_channel_cli_without_a_pinned_package_fails_the_build(
    monkeypatch,
) -> None:
    """A catalog CLI with no linux build and no pin stops the image, not the listing."""
    real = pinned_cli

    def missing_cursor(name: str):
        """Every pin but Cursor's."""
        return None if name == "cursor" else real(name)

    monkeypatch.setattr("ge_core.baked_clis.pinned_cli", missing_cursor)
    with pytest.raises(LookupError, match="cursor-cli"):
        await _rows()


async def test_a_cli_with_no_linux_build_fails_the_build() -> None:
    """A silent skip would ship an image whose sweep has no CLI to run."""

    def no_builds(request: httpx.Request) -> httpx.Response:
        """Registries whose agy releases are all still uploading their builds."""
        if request.url.path.startswith("/repos/"):
            stripped = [{**r, "assets": []} for r in AGY]
            return httpx.Response(
                200, json=stripped if request.url.params["page"] == "1" else []
            )
        return _registries(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_builds)) as http:
        with pytest.raises(LookupError, match="antigravity-cli"):
            await baked_rows(http)
