"""Private edge routes must not be stored by shared caches."""

import asyncio
from collections.abc import Iterator

import pytest
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.types import Message

from ge_api.main import _apply_private_cache_boundary, create_app


@pytest.mark.parametrize(
    "method", ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
)
@pytest.mark.parametrize(
    "path",
    [
        "/admin",
        "/admin/users",
        "/settings",
        "/settings/profile",
        "/identity",
        "/identity/me",
        "/organizations",
        "/organizations/1/members",
        "/health/whoami",
    ],
)
def test_principal_edge_paths_are_private(method: str, path: str) -> None:
    """Protect both reads and writes on each principal-scoped boundary."""
    request = Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "scheme": "http",
        }
    )
    response = _apply_private_cache_boundary(
        request, Response(headers={"Vary": "Accept"})
    )
    assert response.headers["cache-control"] == "private, no-store"
    assert set(response.headers["vary"].split(", ")) == {"Accept", "X-Dev-User"}


@pytest.mark.parametrize(
    "path",
    [
        "/administrator",
        "/settings-extra",
        "/identity-other",
        "/organizations-x",
        "/health/whoami-extra",
    ],
)
def test_nearby_public_paths_are_unchanged(path: str) -> None:
    """Do not apply private cache headers to unrelated prefixes."""
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "scheme": "http",
        }
    )
    assert (
        "cache-control"
        not in _apply_private_cache_boundary(request, Response()).headers
    )


async def test_an_answer_that_fails_midway_does_not_end_as_a_whole_one() -> None:
    """The server closes the connection only on an answer the app left unfinished."""
    app = create_app()

    def pieces() -> Iterator[bytes]:
        """One piece, then what a lost bucket read raises."""
        yield b"first"
        raise OSError("gone")

    app.add_api_route("/settings/made-up", lambda: StreamingResponse(pieces()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/settings/made-up",
        "headers": [],
        "query_string": b"",
    }
    asked = [{"type": "http.request", "body": b"", "more_body": False}]
    sent: list[Message] = []

    async def receive() -> Message:
        """A GET with no body, from a reader who then stays."""
        return asked.pop() if asked else await asyncio.Future()

    async def send(message: Message) -> None:
        """Keep what the server would be given."""
        sent.append(message)

    with pytest.raises(OSError, match="gone"):
        await app(scope, receive, send)
    assert (b"cache-control", b"private, no-store") in sent[0]["headers"]
    assert [(each["body"], each["more_body"]) for each in sent[1:]] == [
        (b"first", True)
    ]
