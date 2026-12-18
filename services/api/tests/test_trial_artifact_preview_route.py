"""Route tests for the `empty_if_unavailable` opt-in on the raw artifact preview."""

from __future__ import annotations

from pathlib import PurePath
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from ge_api.deps import (
    get_artifact_storage,
    get_current_user,
    get_lane_output_storage,
    get_original_artifact_storage,
    get_services,
    get_session,
)
from ge_api.routers import trials
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    TrialArtifactContent,
)
from ge_core.ports.identity import Principal, Role

USER = Principal(user_id="user-contrib", role=Role.CONTRIBUTOR)
COMBINED = "agent/trajectory.json"
ROOT = "agent/root-trajectory.json"
STEP = "steps/step-1/agent/trajectory.json"
TRAJECTORY_PATHS = [COMBINED, ROOT, STEP]


def _make_app() -> FastAPI:
    """Mount the trials router with every dependency the preview route takes mocked."""
    app = FastAPI()
    app.include_router(trials.router)

    async def _user() -> Principal:
        """Return the test principal."""
        return USER

    async def _db():
        """Yield a session stand-in; the resolver is patched out."""
        yield SimpleNamespace()

    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_session] = _db
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(secrets=None)
    app.dependency_overrides[get_artifact_storage] = lambda: None
    app.dependency_overrides[get_original_artifact_storage] = lambda: None
    app.dependency_overrides[get_lane_output_storage] = lambda: None
    return app


def _resolved(*, purged: bool = False) -> tuple[ResolvedTrialArtifacts, AsyncMock]:
    """A resolved tree whose bucket client close is observable."""
    close = AsyncMock()
    resolved = ResolvedTrialArtifacts(
        uuid4(),
        PurePath("trial"),
        PurePath("job"),
        "codex",
        reference=SimpleNamespace(close=close),  # type: ignore[arg-type]
        purged=purged,
    )
    return resolved, close


def _content(**overrides: Any) -> TrialArtifactContent:
    """One readable preview, scrubbed text and all."""
    fields: dict[str, Any] = {
        "name": COMBINED,
        "kind": "agent-trajectory",
        "media_type": "application/json",
        "size_bytes": 2,
        "modified_at": None,
        "truncated": False,
        "text": "{}",
    }
    return TrialArtifactContent(**{**fields, **overrides})


async def _get(monkeypatch, name: str, *, resolved, reader, query: str = "") -> Any:
    """GET one preview with the resolver and reader patched to the given outcomes."""
    monkeypatch.setattr(
        trials,
        "_resolve_trial_artifacts",
        resolved
        if isinstance(resolved, AsyncMock)
        else AsyncMock(return_value=resolved),
    )
    monkeypatch.setattr(trials, "read_artifact", reader)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_make_app()), base_url="http://test"
    ) as client:
        return await client.get(f"/trials/{uuid4()}/artifacts/{name}{query}")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", TRAJECTORY_PATHS)
async def test_opted_in_unavailable_trajectory_is_a_bodyless_204(
    monkeypatch, name: str
) -> None:
    """The reader's generic unavailable value is an empty 204 on a trajectory scope."""
    resolved, close = _resolved()
    response = await _get(
        monkeypatch,
        name,
        resolved=resolved,
        reader=MagicMock(return_value=None),
        query="?empty_if_unavailable=true",
    )
    assert response.status_code == 204
    assert response.content == b""
    close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", TRAJECTORY_PATHS)
@pytest.mark.parametrize("query", ["", "?empty_if_unavailable=false"])
async def test_default_and_false_keep_the_404(
    monkeypatch, name: str, query: str
) -> None:
    """Without the opt-in the same unavailable read is the 404 it always was."""
    resolved, _ = _resolved()
    response = await _get(
        monkeypatch,
        name,
        resolved=resolved,
        reader=MagicMock(return_value=None),
        query=query,
    )
    assert response.status_code == 404
    assert response.json()["detail"].startswith(f"no artifact {name!r} for trial ")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "harbor.log",
        "verifier/reward-details.json",
        f"steps/{'x' * 256}/agent/trajectory.json",
        "steps/step-1/agent/trajectory.json/extra",
        "agent/other-trajectory.json",
    ],
)
async def test_the_opt_in_never_reaches_other_artifacts(monkeypatch, name: str) -> None:
    """A name that is not a valid trajectory scope keeps its 404 with the flag set."""
    resolved, _ = _resolved()
    response = await _get(
        monkeypatch,
        name,
        resolved=resolved,
        reader=MagicMock(return_value=None),
        query="?empty_if_unavailable=true",
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_an_unresolved_or_denied_trial_keeps_its_404(monkeypatch) -> None:
    """No resolved tree is the 'no trial' answer, never an empty one."""
    reader = MagicMock(return_value=None)
    response = await _get(
        monkeypatch,
        COMBINED,
        resolved=None,
        reader=reader,
        query="?empty_if_unavailable=true",
    )
    assert response.status_code == 404
    assert response.json()["detail"].startswith("no trial ")
    reader.assert_not_called()


@pytest.mark.asyncio
async def test_a_purged_job_keeps_its_404(monkeypatch) -> None:
    """A purged run answers as before even though its local-path tree resolved."""
    resolved, close = _resolved(purged=True)
    response = await _get(
        monkeypatch,
        COMBINED,
        resolved=resolved,
        reader=MagicMock(return_value=None),
        query="?empty_if_unavailable=true",
    )
    assert response.status_code == 404
    assert response.json()["detail"].startswith("no artifact ")
    close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "?empty_if_unavailable=true"])
@pytest.mark.parametrize("truncated", [False, True])
async def test_readable_content_is_unchanged_by_the_opt_in(
    monkeypatch, query: str, truncated: bool
) -> None:
    """A whole or truncated preview is the same 200 body with or without the flag."""
    resolved, _ = _resolved()
    content = _content(truncated=truncated)
    response = await _get(
        monkeypatch,
        COMBINED,
        resolved=resolved,
        reader=MagicMock(return_value=content),
        query=query,
    )
    assert response.status_code == 200
    assert response.json() == content.model_dump(mode="json")


@pytest.mark.asyncio
async def test_a_thrown_read_error_is_never_an_empty_response(monkeypatch) -> None:
    """The reader raising stays a server error and the tree is still closed."""
    resolved, close = _resolved()
    app_error = RuntimeError("store fault")
    monkeypatch.setattr(
        trials, "_resolve_trial_artifacts", AsyncMock(return_value=resolved)
    )
    monkeypatch.setattr(trials, "read_artifact", MagicMock(side_effect=app_error))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_make_app(), raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.get(
            f"/trials/{uuid4()}/artifacts/{COMBINED}?empty_if_unavailable=true"
        )
    assert response.status_code == 500
    close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        HTTPException(status_code=503, detail="the job's bucket could not be read"),
        HTTPException(status_code=503, detail="files withheld"),
    ],
)
async def test_an_outage_or_unmaskable_credentials_stay_a_503(
    monkeypatch, refusal: HTTPException
) -> None:
    """The resolver's 503 passes through the opt-in untouched."""
    response = await _get(
        monkeypatch,
        COMBINED,
        resolved=AsyncMock(side_effect=refusal),
        reader=MagicMock(return_value=None),
        query="?empty_if_unavailable=true",
    )
    assert response.status_code == 503
    assert response.json() == {"detail": refusal.detail}


@pytest.mark.asyncio
async def test_artifact_pages_reauthorize_and_list_local_groups(monkeypatch, tmp_path):
    """Follow the route cursor with a real step and team member in separate pages."""
    from ge_api.services import trial_artifacts

    trial = tmp_path / "trial"
    paths = {"steps/one/agent/trajectory.json", "agent/lead/trajectory.json"}
    for path in paths:
        (trial / path).parent.mkdir(parents=True)
        (trial / path).write_bytes(b"{}")
        (trial / path).chmod(0o600)
    resolved = ResolvedTrialArtifacts(uuid4(), trial, tmp_path, "team-harness")
    resolver = AsyncMock(return_value=resolved)
    monkeypatch.setattr(trials, "_resolve_trial_artifacts", resolver)
    monkeypatch.setattr(trial_artifacts, "_ARTIFACT_PAGE_SIZE", 1)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_make_app()), base_url="http://test"
    ) as client:
        url = f"/trials/{resolved.trial_id}/artifacts"
        first = await client.get(url)
        second = await client.get(
            url, params={"cursor": first.headers["X-Next-Cursor"]}
        )
    assert "X-Next-Cursor" not in second.headers
    assert len(first.json()) == len(second.json()) == 1
    assert {row["name"] for row in first.json() + second.json()} == paths
    assert resolver.await_count == 2
