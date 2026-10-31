"""Model setup bodies are bounded before JSON, dependencies and operation work."""

import json
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from pydantic import ValidationError
from test_leaderboard_model_groups import _group
from test_leaderboard_model_limits import _sized_groups

from ge_api.deps import get_current_user, get_session
from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.routers import leaderboard_model_groups
from ge_core.ports.identity import Principal, Role

REQUEST_BYTES = 5 * 1024 * 1024
LANES = [("custom-benchmarks", None), ("datasets", "custom"), ("datasets", "public")]
ACTIONS = [("POST", "preview"), ("PUT", "settings")]


def _body():
    """Use the real write shape, including a future identity and nullable reasoning."""
    return {
        "version": "current",
        "task_ids": [str(uuid4())],
        "groups": [_group(model_name="future-model", reasoning_effort=None)],
    }


@pytest.fixture
def boundary_app(monkeypatch):
    """Exercise production routes without database or authorization side effects."""
    app = FastAPI()
    app.include_router(leaderboard_model_groups.router)
    seen = []
    dependencies = []

    async def principal():
        """Record identity resolution after the request byte boundary."""
        dependencies.append("identity")
        return Principal(user_id="boundary-owner", role=Role.ADMIN)

    async def session():
        """Record session resolution without connecting to a database."""
        dependencies.append("session")
        yield None

    async def operation(*args, **kwargs):
        """Capture validated input instead of performing scoring or writes."""
        seen.append(kwargs["body"].model_dump(mode="json"))
        return Response(status_code=204)

    app.dependency_overrides[get_current_user] = principal
    app.dependency_overrides[get_session] = session
    monkeypatch.setattr(leaderboard_model_groups, "_operation", operation)
    return app, seen, dependencies


def _url(owner, kind, suffix):
    """Address all three audiences through their existing preview/save paths."""
    url = f"/{owner}/{uuid4()}/leaderboard/model-groups/{suffix}"
    return f"{url}?kind={kind}" if kind else url


@pytest.mark.parametrize("where", ["outer", "group"])
def test_schema_forbids_unknown_fields(where):
    """Outer and inherited nested model schemas must reject unknown keys."""
    body = _body()
    target = body if where == "outer" else body["groups"][0]
    target["padding"] = {"nested": "unrecognized"}
    with pytest.raises(ValidationError, match="extra_forbidden"):
        LeaderboardModelSettingsWrite.model_validate(body)


@pytest.mark.parametrize(("owner", "kind"), LANES)
@pytest.mark.parametrize(("method", "suffix"), ACTIONS)
@pytest.mark.parametrize("where", ["outer", "group"])
async def test_unknown_fields_rejected_before_operation(
    boundary_app, owner, kind, method, suffix, where
):
    """Neither outer nor nested padding can disappear during model dumping."""
    app, seen, _ = boundary_app
    body = _body()
    target = body if where == "outer" else body["groups"][0]
    target["padding"] = "x" * (256 * 1024 + 1)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.request(method, _url(owner, kind, suffix), json=body)
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["type"] == "extra_forbidden"
    assert seen == []


@pytest.mark.parametrize(("owner", "kind"), LANES)
@pytest.mark.parametrize(("method", "suffix"), ACTIONS)
@pytest.mark.parametrize("declared", ["oversized", "missing", "forged"])
async def test_oversized_body_rejected_before_json(
    boundary_app, monkeypatch, owner, kind, method, suffix, declared
):
    """Count actual streamed bytes and stop before parsing or dependency admission."""
    app, seen, dependencies = boundary_app
    chunks = []

    async def stream():
        """Leave a tail unread after crossing the limit in a separate chunk."""
        for chunk in (b" " * REQUEST_BYTES, b" ", b"tail"):
            chunks.append(len(chunk))
            yield chunk

    async def forbidden_json(self):
        """Refuse JSON parsing for input the byte boundary must already reject."""
        raise AssertionError("oversized body reached JSON parsing")

    monkeypatch.setattr(Request, "json", forbidden_json)
    headers = {"content-type": "application/json"}
    if declared != "missing":
        headers["content-length"] = (
            str(REQUEST_BYTES + 1) if declared == "oversized" else "1"
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.request(
            method, _url(owner, kind, suffix), headers=headers, content=stream()
        )
    assert response.status_code == 413, response.text
    assert chunks == ([] if declared == "oversized" else [REQUEST_BYTES, 1])
    assert seen == []
    assert dependencies == []


@pytest.mark.parametrize(("owner", "kind"), LANES)
@pytest.mark.parametrize(("method", "suffix"), ACTIONS)
async def test_normal_body_reaches_operation(boundary_app, owner, kind, method, suffix):
    """Valid future identities and nullable reasoning still reach all six routes."""
    app, seen, _ = boundary_app
    body = _body()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.request(method, _url(owner, kind, suffix), json=body)
    assert response.status_code == 204, response.text
    assert seen == [body]


async def test_maximum_membership_body_at_byte_boundary(boundary_app):
    """The full supported membership fits, and exactly the wire cap is admitted."""
    app, seen, _ = boundary_app
    body = _body()
    body["task_ids"] = [str(UUID(int=index + 1)) for index in range(100_000)]
    body["groups"] = _sized_groups(256 * 1024)
    content = json.dumps(body).encode()
    assert len(content) < REQUEST_BYTES
    content += b" " * (REQUEST_BYTES - len(content))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.put(
            _url("datasets", "custom", "settings"),
            content=content,
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 204, response.text
    assert seen == [body]
