"""Owner-only hosted Eval Planner proxy contract."""

import json
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from jsonschema import validate
from pydantic import SecretStr
from test_repo_tree_scan import _ARCHIVE, _OWNER, _SHA, _SOURCE_ID, _archive
from test_repo_tree_scan import github as github  # noqa: F401 -- fixture
from test_repo_tree_scan import public_github as public_github  # noqa: F401 -- fixture
from test_repo_tree_scan import session as session  # noqa: F401 -- fixture

from ge_api import deps
from ge_api.main import create_app
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal, Role

REQUEST_ID = "0b076ca4-6a46-47bc-aefa-a66e7458d103"
WORKFLOW_ID = "12402b0d-41c1-4ceb-8fdc-93ea72337c72"


def _settings(pem: str) -> ApiSettings:
    """Use an isolated configuration with the test's signing key."""
    values: dict[str, Any] = {
        "_env_file": None,
        "refinement_service_url": "http://upstream",
        "refinement_claim_private_key": SecretStr(pem),
    }
    return ApiSettings(**values)


@pytest.mark.asyncio
async def test_catalog_uses_a_read_only_owner_claim() -> None:
    """A catalog read signs its owner without permission to act."""
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    settings = _settings(pem)
    claims = []

    def upstream(request: httpx.Request) -> httpx.Response:
        """Verify the actual claim and return the catalog."""
        claims.append(
            jwt.decode(
                request.headers["x-refinement-claim"],
                key.public_key(),
                algorithms=["EdDSA"],
                audience="ge-refinement",
            )
        )
        return httpx.Response(200, json={"format": 1, "catalog": {}})

    production = create_app()
    app = FastAPI()
    app.include_router(production.router)
    app.state.api_settings = settings
    app.state.refinement_service = RefinementService(
        settings, httpx.MockTransport(upstream)
    )
    app.dependency_overrides[deps.get_current_user] = lambda: Principal(
        user_id="owner", role=Role.CONTRIBUTOR
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        answer = await client.get("/refinement/eval-planner/catalog")
    assert answer.status_code == 200
    assert (claims[0]["owner"], claims[0]["sub"], claims[0]["may_act"]) == (
        "owner",
        "owner",
        False,
    )


@pytest.fixture
def planner(monkeypatch: pytest.MonkeyPatch):
    """An app with signed calls, an upstream fake and an observable session."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers import refinement_eval_planner

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    settings = _settings(pem)
    state = SimpleNamespace(
        calls=[],
        claims=[],
        commits_at_call=[],
        notices=[],
        response=httpx.Response(200, json={"format": 1}),
    )

    def upstream(request: httpx.Request) -> httpx.Response:
        """Verify and retain the upstream request."""
        state.commits_at_call.append(state.session.commit.await_count)
        state.calls.append(request)
        state.claims.append(
            jwt.decode(
                request.headers["x-refinement-claim"],
                key.public_key(),
                algorithms=["EdDSA"],
                audience="ge-refinement",
            )
        )
        return state.response

    async def notice(_session, *, evals_of: str) -> None:
        """Record the recipient of the notification."""
        state.notices.append(evals_of)

    monkeypatch.setattr(refinement_eval_planner, "notify_refinement", notice)
    state.session = SimpleNamespace(commit=AsyncMock())
    app = FastAPI()
    app.include_router(refinement_eval_planner.router)
    app.state.api_settings = settings
    app.state.refinement_service = RefinementService(
        settings, httpx.MockTransport(upstream)
    )
    app.state.services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="se_")),
        runner=None,
        runners={},
    )
    app.dependency_overrides[deps.get_current_user] = lambda: Principal(
        user_id="owner", role=Role.CONTRIBUTOR
    )
    app.dependency_overrides[deps.get_session] = lambda: state.session
    state.app = app
    return state


@pytest.mark.parametrize("action", ["traces", "scope"])
async def test_owned_workflow_releases_session_before_upstream(
    planner, monkeypatch, action
) -> None:
    """Release the ownership lookup before waiting for the service."""
    from unittest.mock import AsyncMock

    from ge_api.routers import refinement_eval_planner

    monkeypatch.setattr(
        refinement_eval_planner, "opens_workflow", AsyncMock(return_value=True)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        if action == "traces":
            answer = await client.get(
                "/refinement/eval-planner/traces", params={"workflow_id": WORKFLOW_ID}
            )
        else:
            answer = await client.post(
                "/refinement/eval-planner/plans/p/scope",
                json={"workflow_id": WORKFLOW_ID},
            )
    assert answer.status_code == 200
    assert planner.commits_at_call == [1]


@pytest.mark.parametrize(
    "path", ["/catalog", "/catalog/search", "/plans", "/plans/plan-1"]
)
async def test_reads_are_scoped_and_do_not_notify(planner, path: str) -> None:
    """Reads send the caller's identity and cannot mutate drafts."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get(
            "/refinement/eval-planner" + path, params={"owner": "foreign"}
        )
    assert answer.status_code == 200
    assert planner.calls[0].url.path == "/v1/eval-planner" + path
    assert (
        planner.claims[0]["owner"],
        planner.claims[0]["sub"],
        planner.claims[0]["may_act"],
        planner.claims[0]["workflows"],
    ) == ("owner", "owner", False, [])
    assert planner.notices == []
    planner.session.commit.assert_not_awaited()


async def test_search_forwards_every_filter(planner) -> None:
    """Search retains all user-selected filters and pagination."""
    params = {
        "q": "hello world",
        "tier": "test",
        "backend": "python",
        "limit": "12",
        "offset": "5",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get(
            "/refinement/eval-planner/catalog/search", params=params
        )
    assert answer.status_code == 200
    assert dict(planner.calls[0].url.params) == params


async def test_traces_sign_owned_workflow(planner, monkeypatch) -> None:
    """Trace search names the owned workflow in a read-only claim."""
    from unittest.mock import AsyncMock

    from ge_api.routers import refinement_eval_planner

    monkeypatch.setattr(
        refinement_eval_planner,
        "opens_workflow",
        AsyncMock(return_value=True),
        raising=False,
    )
    params = {
        "workflow_id": WORKFLOW_ID,
        "lane": "dev",
        "run": "trial",
        "q": "word",
        "limit": "7",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get(
            "/refinement/eval-planner/traces",
            params=params,
            headers={"Authorization": "Bearer se_example"},
        )
    assert answer.status_code == 200
    assert dict(planner.calls[0].url.params) == params
    assert planner.claims[0]["workflows"] == [WORKFLOW_ID]
    assert planner.claims[0]["may_act"] is False
    assert planner.notices == []
    planner.session.commit.assert_awaited_once()


@pytest.mark.parametrize("owned", [False, None])
@pytest.mark.parametrize("action", ["traces", "scope"])
async def test_foreign_workflow_is_not_forwarded(
    planner, monkeypatch, owned, action
) -> None:
    """Shared and inaccessible workflows cannot be named in planner claims."""
    from unittest.mock import AsyncMock

    from ge_api.routers import refinement_eval_planner

    monkeypatch.setattr(
        refinement_eval_planner, "opens_workflow", AsyncMock(return_value=owned)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        if action == "traces":
            answer = await client.get(
                "/refinement/eval-planner/traces", params={"workflow_id": WORKFLOW_ID}
            )
        else:
            answer = await client.post(
                "/refinement/eval-planner/plans/p/scope",
                json={"workflow_id": WORKFLOW_ID},
            )
    assert (answer.status_code, answer.json()) == (
        404,
        {"detail": "Workflow not found"},
    )
    assert planner.calls == []
    assert planner.notices == []
    planner.session.commit.assert_not_awaited()


@pytest.mark.parametrize("workflow", [WORKFLOW_ID, None])
async def test_scope_names_only_selected_workflow(
    planner, monkeypatch, workflow
) -> None:
    """Scope signs the selected owned workflow, or no workflow when absent."""
    from unittest.mock import AsyncMock

    from ge_api.routers import refinement_eval_planner

    owned = AsyncMock(return_value=True)
    monkeypatch.setattr(refinement_eval_planner, "opens_workflow", owned)
    body = {"request_id": REQUEST_ID, "expected_version": 4, "workflow_id": workflow}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post("/refinement/eval-planner/plans/p/scope", json=body)
    assert answer.status_code == 200
    assert planner.claims[0]["workflows"] == ([WORKFLOW_ID] if workflow else [])
    assert planner.claims[0]["may_act"] is True
    assert owned.await_count == (1 if workflow else 0)
    assert planner.notices == ["owner"]
    assert planner.session.commit.await_count == (2 if workflow else 1)


@pytest.mark.parametrize("action", ["scope", "convert", "checks"])
async def test_actions_forward_and_notify(planner, action) -> None:
    """Each draft action sends its input and one notice to its owner."""
    import json

    body = {"request_id": REQUEST_ID, "expected_version": 4, "id": "check-1"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            f"/refinement/eval-planner/plans/p/{action}", json=body
        )
    assert answer.status_code == 200
    assert planner.calls[0].url.path == f"/v1/eval-planner/plans/p/{action}"
    assert json.loads(planner.calls[0].content) == body
    assert planner.claims[0]["may_act"] is True
    assert planner.notices == ["owner"]
    planner.session.commit.assert_awaited_once()


@pytest.mark.parametrize("action", ["brief", "scaffold-preview", "gym-preview"])
async def test_previews_are_read_only_for_api_keys(planner, action) -> None:
    """An API-key preview forwards the payload without a notice or commit."""
    import json

    body = {"stage": "scaffold_gaps"} if action == "brief" else {"world": "captured"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            f"/refinement/eval-planner/plans/p/{action}",
            json=body,
            headers={"Authorization": "Bearer se_example"},
        )
    assert answer.status_code == 200
    assert planner.calls[0].url.path == f"/v1/eval-planner/plans/p/{action}"
    assert json.loads(planner.calls[0].content) == body
    assert planner.claims[0]["may_act"] is False
    assert planner.claims[0]["workflows"] == []
    assert planner.notices == []
    planner.session.commit.assert_not_awaited()


@pytest.mark.parametrize("action", ["scope", "convert", "checks"])
async def test_actions_reject_api_keys(planner, action) -> None:
    """Draft mutations require a signed-in browser session."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            f"/refinement/eval-planner/plans/p/{action}",
            json={},
            headers={"Authorization": "Bearer se_example"},
        )
    assert answer.status_code == 403
    assert planner.calls == []


@pytest.mark.parametrize("action", ["scope", "convert", "checks"])
@pytest.mark.parametrize("error", ["newer_version", "different_form"])
async def test_action_conflicts_preserve_structure(planner, action, error) -> None:
    """The draft conflict and current version reach the caller."""
    planner.response = httpx.Response(
        409, json={"error": error, "summary": "Conflict.", "version": 7}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            f"/refinement/eval-planner/plans/p/{action}", json={}
        )
    assert answer.status_code == 409
    assert answer.json() == {
        "detail": {"error": error, "summary": "Conflict.", "version": 7}
    }
    path = f"/refinement/eval-planner/plans/{{plan_id}}/{action}"
    schema = planner.app.openapi()["paths"][path]["post"]["responses"]["409"][
        "content"
    ]["application/json"]["schema"]
    validate(answer.json(), schema)
    assert planner.notices == []


@pytest.mark.parametrize("action", ["scope", "convert", "checks"])
async def test_action_unreadable_success_notifies(planner, action) -> None:
    """A successful action with an unreadable body may have changed the draft."""
    planner.response = httpx.Response(200, content=b"{")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            f"/refinement/eval-planner/plans/p/{action}", json={}
        )
    assert answer.status_code == 503
    assert planner.notices == ["owner"]
    planner.session.commit.assert_awaited_once()


@pytest.mark.parametrize(
    "action",
    [
        "traces",
        "scope",
        "convert",
        "checks",
        "brief",
        "scaffold-preview",
        "gym-preview",
    ],
)
@pytest.mark.parametrize("code", [404, 422, 503])
async def test_new_routes_propagate_refusals(
    planner, monkeypatch, action, code
) -> None:
    """Each new route preserves upstream missing, invalid and unavailable statuses."""
    from unittest.mock import AsyncMock

    from ge_api.routers import refinement_eval_planner

    monkeypatch.setattr(
        refinement_eval_planner, "opens_workflow", AsyncMock(return_value=True)
    )
    error = "not_found" if code == 404 else "bad_request"
    planner.response = httpx.Response(
        code, json={"error": error, "summary": "Refused."}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        if action == "traces":
            answer = await client.get(
                "/refinement/eval-planner/traces", params={"workflow_id": WORKFLOW_ID}
            )
        else:
            answer = await client.post(
                f"/refinement/eval-planner/plans/p/{action}", json={}
            )
    assert answer.status_code == code
    path = (
        "/refinement/eval-planner/traces"
        if action == "traces"
        else f"/refinement/eval-planner/plans/{{plan_id}}/{action}"
    )
    method = "get" if action == "traces" else "post"
    responses = planner.app.openapi()["paths"][path][method]["responses"]
    assert str(code) in responses
    if code == 422:
        validate(
            answer.json(), responses["422"]["content"]["application/json"]["schema"]
        )


@pytest.mark.parametrize("workflow", ["bad", 23, [], {}])
async def test_scope_rejects_invalid_workflow(planner, workflow) -> None:
    """A workflow selector must be a UUID before it can be signed."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            "/refinement/eval-planner/plans/p/scope", json={"workflow_id": workflow}
        )
    assert answer.status_code == 422
    assert planner.calls == []


@pytest.mark.parametrize(
    "path", ["/plans", "/plans/plan-1/update", "/plans/plan-1/delete"]
)
async def test_writes_forward_body_and_notify_once(planner, path: str) -> None:
    """Every draft mutation sends its exact payload and tells the owner."""
    import json

    body: dict[str, Any] = {"request_id": REQUEST_ID}
    if path == "/plans":
        body["name"] = "Draft"
    else:
        body["expected_version"] = 4
        body["confirm" if path.endswith("/delete") else "name"] = (
            True if path.endswith("/delete") else "Updated"
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post("/refinement/eval-planner" + path, json=body)
    assert answer.status_code == 200
    assert planner.calls[0].url.path == "/v1/eval-planner" + path
    assert json.loads(planner.calls[0].content) == body
    assert planner.claims[0]["may_act"] is True
    assert planner.notices == ["owner"]
    planner.session.commit.assert_awaited_once()


@pytest.mark.parametrize(
    "path", ["/plans/BAD", "/plans/bad.id/update", "/plans/bad.id/delete"]
)
async def test_invalid_plan_id_is_not_forwarded(planner, path: str) -> None:
    """A malformed identifier is indistinguishable from a missing plan."""
    method = "GET" if path == "/plans/BAD" else "POST"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.request(
            method,
            "/refinement/eval-planner" + path,
            json={} if method == "POST" else None,
        )
    assert (answer.status_code, answer.json()) == (404, {"detail": "Plan not found"})
    assert planner.calls == []
    assert planner.notices == []


@pytest.mark.parametrize("version", [7, True, "7"])
async def test_conflict_preserves_only_integer_version(planner, version) -> None:
    """Stale draft conflicts retain valid version without reflecting invalid data."""
    planner.response = httpx.Response(
        409, json={"error": "newer_version", "version": version}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            "/refinement/eval-planner/plans/p/update",
            json={"request_id": REQUEST_ID, "expected_version": 4, "name": "Draft"},
        )
    detail = answer.json()["detail"]
    assert answer.status_code == 409
    assert detail["error"] == "newer_version"
    assert detail.get("version") == (7 if type(version) is int else None)
    assert planner.notices == []


@pytest.mark.parametrize(
    "code,body,expected",
    [
        (404, {"error": "not_found"}, 404),
        (422, {"error": "bad_request"}, 422),
        (503, {"error": "unavailable"}, 503),
    ],
)
async def test_upstream_refusals(planner, code, body, expected) -> None:
    """The service's missing, invalid and unavailable replies stay distinct."""
    planner.response = httpx.Response(code, json=body)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            "/refinement/eval-planner/plans/p/update",
            json={"request_id": REQUEST_ID, "expected_version": 4, "name": "Draft"},
        )
    assert answer.status_code == expected
    if code == 404:
        assert answer.json() == {"detail": "Plan not found"}


async def test_unconfigured_service_is_404(planner) -> None:
    """An installation without refinement retains the existing unavailable gate."""
    planner.app.state.api_settings.refinement_service_url = ""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get("/refinement/eval-planner/catalog")
    assert answer.status_code == 404
    assert planner.calls == []


async def test_api_key_cannot_write(planner) -> None:
    """A session-only mutation refuses API-key authentication."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            "/refinement/eval-planner/plans",
            json={},
            headers={"Authorization": "Bearer se_example"},
        )
    assert answer.status_code == 403
    assert planner.calls == []


async def test_unauthenticated_caller_is_refused(planner) -> None:
    """An unauthenticated caller cannot read a planner catalog."""
    from unittest.mock import AsyncMock

    del planner.app.dependency_overrides[deps.get_current_user]
    planner.app.state.services.identity = AsyncMock()
    planner.app.state.services.identity.authenticate.return_value = None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get("/refinement/eval-planner/catalog")
    assert answer.status_code == 401
    assert planner.calls == []


async def test_another_user_claims_only_their_own_drafts(planner) -> None:
    """A different viewer cannot name another owner in the upstream claim."""
    planner.app.dependency_overrides[deps.get_current_user] = lambda: Principal(
        user_id="other", role=Role.CONTRIBUTOR
    )
    planner.response = httpx.Response(404, json={"error": "not_found"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get(
            "/refinement/eval-planner/plans/plan-1", params={"owner": "owner"}
        )
    assert (answer.status_code, answer.json()) == (404, {"detail": "Plan not found"})
    assert (planner.claims[0]["sub"], planner.claims[0]["owner"]) == ("other", "other")


def test_sign_cannot_grant_nonowner_action() -> None:
    """An explicit acting request cannot widen access to another owner."""
    from ge_api.services.refinement_claim import OwnedWorkflows, sign

    key = Ed25519PrivateKey.generate()
    token = sign("viewer", OwnedWorkflows("owner", ()), key, may_act=True)
    claim = jwt.decode(
        token, key.public_key(), algorithms=["EdDSA"], audience="ge-refinement"
    )
    assert claim["may_act"] is False


@pytest.mark.parametrize(
    "params",
    [
        {"q": "a\0b"},
        {"tier": "a\0b"},
        {"backend": "a\0b"},
        {"limit": "0"},
        {"offset": "-1"},
    ],
)
async def test_invalid_search_is_not_forwarded(planner, params) -> None:
    """Search rejects invalid text and pagination below the app's lower bounds."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get(
            "/refinement/eval-planner/catalog/search", params=params
        )
    assert answer.status_code == 422
    assert planner.calls == []


def test_search_rejects_surrogates() -> None:
    """A surrogate cannot be encoded for the upstream service."""
    from fastapi import HTTPException

    from ge_api.routers.refinement_eval_planner import _search_text

    with pytest.raises(HTTPException) as caught:
        _search_text("\ud800")
    assert caught.value.status_code == 422


async def test_upstream_read_422_remains_422(planner) -> None:
    """An upstream validation refusal is not reported as an outage."""
    planner.response = httpx.Response(422, json={"error": "bad_request"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get("/refinement/eval-planner/catalog/search")
    assert answer.status_code == 422
    assert len(planner.calls) == 1


@pytest.mark.parametrize(
    "method,path,template",
    [
        ("GET", "/catalog", "/catalog"),
        ("GET", "/catalog/search", "/catalog/search"),
        ("GET", "/plans", "/plans"),
        ("GET", "/plans/p", "/plans/{plan_id}"),
        ("POST", "/plans", "/plans"),
        ("POST", "/plans/p/update", "/plans/{plan_id}/update"),
        ("POST", "/plans/p/delete", "/plans/{plan_id}/delete"),
    ],
)
async def test_openapi_covers_upstream_422(planner, method, path, template) -> None:
    """Every planner operation documents the service's refusal sentence."""
    planner.response = httpx.Response(
        422, json={"error": "bad_request", "summary": "Invalid draft."}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.request(
            method,
            "/refinement/eval-planner" + path,
            json={} if method == "POST" else None,
        )
    assert (answer.status_code, answer.json()) == (422, {"detail": "Invalid draft."})
    responses = planner.app.openapi()["paths"]["/refinement/eval-planner" + template][
        method.lower()
    ]["responses"]
    assert "422" in responses
    schema = responses["422"]["content"]["application/json"]["schema"]
    validate(answer.json(), schema)


@pytest.mark.parametrize(
    "method,path,template",
    [
        ("GET", "/catalog/search?limit=0", "/catalog/search"),
        ("POST", "/plans", "/plans"),
        ("POST", "/plans/p/update", "/plans/{plan_id}/update"),
        ("POST", "/plans/p/delete", "/plans/{plan_id}/delete"),
    ],
)
async def test_openapi_covers_request_validation_422(
    planner, method, path, template
) -> None:
    """Request validation arrays remain valid under the documented schema."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.request(
            method,
            "/refinement/eval-planner" + path,
            json=[] if method == "POST" else None,
        )
    assert answer.status_code == 422
    assert isinstance(answer.json()["detail"], list)
    schema = planner.app.openapi()["paths"]["/refinement/eval-planner" + template][
        method.lower()
    ]["responses"]["422"]["content"]["application/json"]["schema"]
    validate(answer.json(), schema)


async def test_unreadable_success_still_notifies_owner(planner) -> None:
    """An action may have committed even when its 200 response is unreadable."""
    planner.response = httpx.Response(200, content=b"{")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            "/refinement/eval-planner/plans",
            json={"request_id": REQUEST_ID, "name": "Draft"},
        )
    assert answer.status_code == 503
    assert planner.notices == ["owner"]
    planner.session.commit.assert_awaited_once()


async def test_large_search_limit_is_forwarded(planner) -> None:
    """The service decides how to handle a limit above its page size."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get(
            "/refinement/eval-planner/catalog/search", params={"limit": 201}
        )
    assert answer.status_code == 200
    assert planner.calls[0].url.params["limit"] == "201"


async def test_long_plan_id_is_forwarded_to_service(planner) -> None:
    """The service decides whether a portable long plan ID exists."""
    planner.response = httpx.Response(404, json={"error": "not_found"})
    plan_id = "a" * 65
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.get("/refinement/eval-planner/plans/" + plan_id)
    assert (answer.status_code, answer.json()) == (404, {"detail": "Plan not found"})
    assert planner.calls[0].url.path.endswith("/" + plan_id)


async def test_unreadable_success_with_change_header_notifies_once(planner) -> None:
    """A change header and a broken body do not duplicate the notification."""
    planner.response = httpx.Response(
        200, content=b"{", headers={"X-Refinement-Changed": "evals"}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        answer = await client.post(
            "/refinement/eval-planner/plans",
            json={"request_id": REQUEST_ID, "name": "Draft"},
        )
    assert answer.status_code == 503
    assert planner.notices == ["owner"]
    planner.session.commit.assert_awaited_once()


def test_openapi_describes_planner_conflicts() -> None:
    """Draft writes advertise both structured conflicts and other refusals."""
    from ge_api.routers.refinement_eval_planner import router

    app = FastAPI()
    app.include_router(router)
    paths = app.openapi()["paths"]
    for path in (
        "/refinement/eval-planner/plans",
        "/refinement/eval-planner/plans/{plan_id}/update",
        "/refinement/eval-planner/plans/{plan_id}/delete",
    ):
        assert "409" in paths[path]["post"]["responses"]
        schema = paths[path]["post"]["responses"]["409"]["content"]["application/json"][
            "schema"
        ]
        detail = schema["properties"]["detail"]["oneOf"]
        assert {choice["type"] for choice in detail} == {"string", "object"}
        structured = next(choice for choice in detail if choice["type"] == "object")
        assert structured["properties"]["error"]["enum"] == [
            "newer_version",
            "different_form",
        ]
        assert structured["properties"]["version"]["type"] == "integer"


PLANS = "/refinement/eval-planner/plans"
RESCAN = f"{PLANS}/p/rescan"
ROOT = {"repo_source_id": str(_SOURCE_ID)}
APP = {**ROOT, "folder": "app", "ref": "topic/ui", "role": "backend"}
CREATE = {"request_id": REQUEST_ID, "name": "Draft", "sources": [ROOT, APP]}
REFRESH = {"request_id": REQUEST_ID, "expected_version": 4, "sources": [APP]}


@pytest.fixture
async def connected_planner(planner, github, session):
    """Use the archive scanner's owner row and GitHub transport."""
    from unittest.mock import AsyncMock

    session.scalar = AsyncMock(wraps=session.scalar)
    planner.session = session
    planner.app.dependency_overrides[deps.get_current_user] = lambda: _OWNER
    planner.app.state.github_app = github.app
    planner.app.state.services.settings.identity.api_key_prefix = "acme-sk-"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.parametrize("path", [PLANS, RESCAN])
async def test_scan_forwards_pinned_trees(
    planner, connected_planner, github, path
) -> None:
    """A root and a branch folder share a commit but keep their separate identities."""
    synthetic = "acme-sk-0123456789ab." + "x" * 32
    github.routes[_ARCHIVE] = (
        200,
        _archive(
            {
                "app/main.py": b"pass",
                "app/.env": b"SECRET=private",
                "app/config.py": f"key = '{synthetic}'".encode(),
                f"app/{synthetic}.py": b"pass",
            }
        ),
    )
    metadata: dict[str, str | int] = (
        {
            "name": "Draft",
            "plan_id": "p",
            "description": "demo",
            "base_gym": "shop",
            "goal": "test",
            "preset": "smart_default",
        }
        if path == PLANS
        else {"expected_version": 4}
    )
    body = {"request_id": REQUEST_ID, "auto_convert": False, **metadata}
    result = await connected_planner.post(path, json={**body, "sources": [ROOT, APP]})
    assert result.status_code == 200
    (call,) = planner.calls
    assert call.url.path == path.replace("/refinement", "/v1")
    shared = {
        "repo_name": "owner/repo",
        "source_id": str(_SOURCE_ID),
        "commit_sha": _SHA,
        "symlinks": [],
    }
    assert json.loads(call.content) == {
        **body,
        "sources": [
            {
                **shared,
                "logical_path": f"{_SOURCE_ID}/default",
                "folder": None,
                "files": {"app/main.py": "pass"},
            },
            {
                **shared,
                "logical_path": f"{_SOURCE_ID}/branch/topic%2Fui",
                "folder": "app",
                "role": "backend",
                "files": {"main.py": "pass"},
            },
        ],
    }
    (claim,) = planner.claims
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        "alice",
        "alice",
        True,
        [],
    )
    assert (github.archives, github.revoked, planner.notices) == (
        1,
        1,
        ["alice"],
    )


@pytest.mark.parametrize("path,body", [(PLANS, CREATE), (RESCAN, REFRESH)])
@pytest.mark.parametrize(
    "sources",
    [
        [],
        [ROOT, {**ROOT, "ref": "main", "folder": ""}],
        [APP, {**APP, "ref": "other", "role": "other"}],
        [{**ROOT, "files": {"main.py": "injected"}}],
        [{**ROOT, "folder": str(i)} for i in range(101)],
        [{**ROOT, "folder": str(i), "ref": str(i)} for i in range(21)],
    ],
    ids=["empty", "root", "same-folder", "file-map", "folders", "refs"],
)
async def test_bad_scan_never_opens_source(
    planner, connected_planner, path, body, sources
) -> None:
    """Refuse duplicate, forged and over-budget selections before lookup."""
    result = await connected_planner.post(path, json={**body, "sources": sources})
    assert result.status_code == 422
    planner.session.scalar.assert_not_awaited()
    assert not planner.calls


@pytest.mark.parametrize("path,body", [(PLANS, CREATE), (RESCAN, REFRESH)])
async def test_only_owner_session_can_scan(
    planner, connected_planner, github, path, body
) -> None:
    """An API key and a different user's browser cannot fetch a private archive."""
    key = await connected_planner.post(
        path, json=body, headers={"Authorization": "Bearer acme-sk-example"}
    )
    assert key.status_code == 403
    planner.app.dependency_overrides[deps.get_current_user] = lambda: Principal(
        user_id="other", role=Role.ADMIN
    )
    other = await connected_planner.post(path, json=body)
    assert other.status_code == 404
    assert not planner.calls and not github.revoked


@pytest.mark.parametrize("code", [402, 409, 422])
async def test_scan_refusals_hide_code(planner, connected_planner, code) -> None:
    """Keep the stale version but do not quote private files in a refusal."""
    planner.response = httpx.Response(
        code,
        json={
            "error": "newer_version",
            "version": 8,
            "summary": "Private file contents.",
        },
    )
    result = await connected_planner.post(RESCAN, json=REFRESH)
    assert result.status_code == code
    assert "Private file contents" not in result.text
    if code == 409:
        detail = result.json()["detail"]
        assert (detail["error"], detail["version"]) == ("newer_version", 8)
    assert not planner.notices


async def test_blank_draft_needs_no_github(planner) -> None:
    """Omitted or null sources use blank creation even without GitHub."""
    body = {"request_id": REQUEST_ID, "name": "Draft"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app), base_url="http://test"
    ) as client:
        blank = await client.post(PLANS, json={**body, "sources": None})
        scan = await client.post(PLANS, json=CREATE)
    assert (blank.status_code, scan.status_code) == (200, 503)
    (call,) = planner.calls
    assert json.loads(call.content) == body


@pytest.mark.parametrize("path", [PLANS, f"{PLANS}/{{plan_id}}/rescan"])
def test_planner_scan_responses(planner, path) -> None:
    """Document both scanner and draft failures."""
    responses = planner.app.openapi()["paths"][path]["post"]["responses"]
    assert {"402", "404", "409", "422", "429", "502", "503"} <= responses.keys()


@pytest.mark.parametrize("plan_id", ["Bad.ID", "bad/path", "-lead", "plan\n"])
async def test_bad_create_id_stops_before_scan(
    planner, connected_planner, github, plan_id
) -> None:
    """Reject malformed draft IDs before looking up or reading a connection."""
    result = await connected_planner.post(PLANS, json={**CREATE, "plan_id": plan_id})
    assert result.status_code == 422
    planner.session.scalar.assert_not_awaited()
    assert github.archives == 0
    assert not planner.calls


@pytest.mark.parametrize("path,body", [(PLANS, CREATE), (RESCAN, REFRESH)])
async def test_public_plan_without_an_app(
    planner, public_github, path, body, monkeypatch
) -> None:
    """Public URLs supply a pinned tree without a connection or repository token."""
    monkeypatch.setenv("NO_PROXY", "localhost,[::1]")
    monkeypatch.delenv("no_proxy", raising=False)
    source = {"public_repo": "https://github.com/org/project.git", "folder": "app"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=planner.app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        result = await client.post(path, json={**body, "sources": [source]})
    assert result.status_code == 200
    (call,) = planner.calls
    assert json.loads(call.content)["sources"] == [
        {
            "repo_name": "Org/Project",
            "source_id": "github-public-42",
            "commit_sha": _SHA,
            "logical_path": "github-public-42/default",
            "symlinks": [],
            "folder": "app",
            "files": {".env.dev.example": "SERVICE_TOKEN=changeme\n"},
        }
    ]
