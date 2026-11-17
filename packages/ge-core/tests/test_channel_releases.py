"""A channel pointer, as `x.ai/cli/stable` answered on 2026-10-19, is one release."""

from datetime import UTC, datetime

import httpx
import pytest

from ge_core.adapters.channel_releases import (
    _MAX_CHANNEL_BYTES,
    fetch_channel_pointer,
    stable_channel_releases,
)
from ge_core.adapters.release_sources import fetch_releases
from ge_core.harbor.harness_releases import ReleaseSource, harness_release

GROK = harness_release("grok-build")
#: The recorded response: body `1.0.62` with no newline, text/plain.
LAST_MODIFIED = "Fri, 16 Oct 2026 19:18:08 GMT"


def _pointer(body: str = "1.0.62", headers: dict | None = None) -> httpx.MockTransport:
    """Serve the pointer URL only, as x.ai does."""

    def respond(request: httpx.Request) -> httpx.Response:
        """The pointer's body and headers; any other URL fails the test."""
        assert str(request.url) == "https://x.ai/cli/stable"
        return httpx.Response(
            200,
            text=body,
            headers={"last-modified": LAST_MODIFIED} if headers is None else headers,
        )

    return httpx.MockTransport(respond)


async def test_the_recorded_pointer_is_one_stable_release():
    """The pointer's version, dated by when it last moved."""
    assert GROK is not None and GROK.source is ReleaseSource.CHANNEL
    async with httpx.AsyncClient(transport=_pointer()) as http:
        releases = await fetch_releases(GROK, http)
    assert [(r.version, r.published_at, r.deprecated) for r in releases] == [
        ("1.0.62", datetime(2026, 10, 16, 19, 18, 8, tzinfo=UTC), False)
    ]


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        ("1.0.62-alpha.3", None),
        ("", None),
        ("1.0.62; id", None),
        ("1.0.62", {}),
        ("1.0.62", {"last-modified": "yesterday"}),
    ],
)
async def test_a_damaged_pointer_is_refused_not_read_as_a_release(body, headers):
    """A prerelease, empty or unsafe version, or no publish time, lists nothing."""
    async with httpx.AsyncClient(transport=_pointer(body, headers)) as http:
        payload = await fetch_channel_pointer(GROK.package, http=http)
    with pytest.raises(ValueError):
        stable_channel_releases(payload, row=GROK)


def test_only_a_channel_pointer_keeps_releases_it_no_longer_names():
    """npm and GitHub list every live release; a pointer names only the newest."""
    assert {s: s.lists_every_release for s in ReleaseSource} == {
        ReleaseSource.NPM: True,
        ReleaseSource.GITHUB: True,
        ReleaseSource.CHANNEL: False,
    }


async def test_the_cursor_install_script_names_its_embedded_lab_version():
    """The script is the pointer: one lab version, dated by the day it starts with."""
    cursor = harness_release("cursor-cli")
    assert cursor is not None
    script = (
        'DOWNLOAD_URL="https://downloads.cursor.com/lab/2026.11.13-eacade1/'
        '${OS}/${ARCH}/agent-cli-package.tar.gz"\n'
        'FINAL_DIR="$HOME/.local/share/cursor-agent/versions/2026.11.13-eacade1"\n'
    )

    def respond(request: httpx.Request) -> httpx.Response:
        """The install script, which publishes no Last-Modified."""
        assert str(request.url) == "https://cursor.com/install"
        return httpx.Response(200, text=script)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        releases = await fetch_releases(cursor, http)

    assert [(r.version, r.published_at, r.artifact) for r in releases] == [
        ("2026.11.13-eacade1", datetime(2026, 11, 13, tzinfo=UTC), None)
    ]


async def test_a_plain_pointer_does_not_scrape_a_version_out_of_a_page():
    """Grok's pointer is the version itself. One semver in a page is not a release."""
    grok = harness_release("grok-build")
    assert grok is not None
    with pytest.raises(ValueError):
        stable_channel_releases(
            {"text": "footer 1.0.62\n", "last_modified": LAST_MODIFIED}, row=grok
        )


async def test_a_longer_token_is_not_read_as_its_prefix():
    """A prerelease or a `-preview` suffix is not the stable version inside it."""
    grok = harness_release("grok-build")
    cursor = harness_release("cursor-cli")
    assert grok is not None and cursor is not None
    with pytest.raises(ValueError):
        stable_channel_releases(
            {"text": "1.0.62-alpha.3\n", "last_modified": None}, row=grok
        )
    with pytest.raises(ValueError):
        stable_channel_releases(
            {
                "text": "lab/2026.11.13-eacade1-preview/agent\n",
                "last_modified": None,
            },
            row=cursor,
        )


async def test_an_install_script_that_names_two_versions_is_refused():
    """Two lab versions in one pointer is not a single current release."""
    cursor = harness_release("cursor-cli")
    assert cursor is not None
    script = "2026.11.13-eacade1\n2026.11.14-abcdef1\n"
    with pytest.raises(ValueError):
        stable_channel_releases({"text": script, "last_modified": None}, row=cursor)


async def test_an_endless_pointer_stops_at_the_longest_admissible_version():
    """A pointer longer than any admissible version is refused mid-download."""
    sent = 0

    class Endless(httpx.AsyncByteStream):
        """A body that never ends, counting the chunks the client pulled."""

        async def __aiter__(self):
            nonlocal sent
            while sent < 10_000:
                sent += 1
                yield b"9" * 1024

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, stream=Endless(), headers={"last-modified": LAST_MODIFIED}
        )
    )
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(ValueError):
            await fetch_channel_pointer(GROK.package, http=http)
    assert sent * 1024 <= _MAX_CHANNEL_BYTES + 1024
