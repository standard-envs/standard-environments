"""Who may download a round's patch, and how the app passes it on."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from test_refinement_presses import Rows
from test_refinement_routes import (
    ADMIN,
    ONE,
    OWNER,
    SERVICE_URL,
    SHAREE,
    STRANGER,
    UNAVAILABLE,
    WORKFLOW,
    World,
    _claim,
    _Google,
)

from ge_api import deps
from ge_api.services import refinement_service
from ge_core.ports.identity import Principal

ROUND = "run-0123456789abcdef"
PATH = f"{ONE}/rounds/{ROUND}/patch"
# One byte no text decoding takes, so a patch re-encoded on the way shows.
PATCH = b"diff --git a/caf\xe9.py b/caf\xe9.py\n<script>not a page</script>\n"


def _patch(request: httpx.Request) -> httpx.Response:
    """The service's answer for a round that kept a patch."""
    return httpx.Response(
        200, content=PATCH, headers={"Content-Type": "text/plain; charset=utf-8"}
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """An app, a service that holds a patch, and Google."""
    monkeypatch.setattr(refinement_service, "CloudRunIdentityTokenProvider", _Google)
    # `require_session` reads the services off the request, not through a dependency.
    settings = SimpleNamespace(identity=SimpleNamespace(api_key_prefix="se_"))
    monkeypatch.setattr(
        deps, "get_services", lambda _request: SimpleNamespace(settings=settings)
    )
    made = World()
    made.store = Rows()
    made.answer = _patch
    return made


async def test_the_owner_gets_the_patch_as_a_file_no_browser_shows(
    world: World,
) -> None:
    """Break: bytes changed, shown as a page, or a claim for more than one workflow."""
    answer = await world.get(OWNER, PATH)
    (call,) = world.calls
    claim = _claim(call)
    assert str(call.url) == f"{SERVICE_URL}/v1/rounds/{ROUND}/patch"
    assert (claim["may_act"], claim["workflows"]) == (True, [str(WORKFLOW)])
    assert (answer.status_code, answer.content) == (200, PATCH)
    assert answer.headers["content-disposition"] == (
        f'attachment; filename="{ROUND}.patch"'
    )
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert answer.headers["content-type"].startswith("text/plain")


@pytest.mark.parametrize(
    "viewer", [SHAREE, STRANGER, ADMIN], ids=["sharee", "stranger", "admin"]
)
async def test_only_the_owner_downloads(world: World, viewer: Principal) -> None:
    """Break: the owner check dropped for the read rule."""
    answer = await world.get(viewer, PATH)
    assert (answer.status_code, world.calls) == (404, [])


async def test_an_api_key_of_the_owner_downloads_nothing(world: World) -> None:
    """Break: a key saved on a developer's machine taking the code."""
    answer = await world.get(
        OWNER, PATH, headers={"Authorization": "Bearer se_workflow.key"}
    )
    assert (answer.status_code, world.calls) == (403, [])


@pytest.mark.parametrize(
    ("status", "body", "answered", "detail"),
    [
        (404, {"error": "not_found"}, 404, "Patch not found"),
        (503, {"error": "unavailable"}, 503, UNAVAILABLE),
    ],
    ids=["none kept", "the bucket is down"],
)
async def test_no_patch_is_never_an_empty_file(
    world: World, status: int, body: dict, answered: int, detail: str
) -> None:
    """Break: the service's refusal saved to disk as if it were the patch."""
    world.answer = lambda _request: httpx.Response(status, json=body)
    answer = await world.get(OWNER, PATH)
    assert (answer.status_code, answer.json()) == (answered, {"detail": detail})
