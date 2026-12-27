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
    get_object_storage,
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


def _make_app(*, session: Any = None) -> FastAPI:
    """Mount the trials router with every dependency the preview route takes mocked."""
    app = FastAPI()
    app.include_router(trials.router)

    async def _user() -> Principal:
        """Return the test principal."""
        return USER

    async def _db():
        """Yield a session stand-in; the resolver is patched out."""
        yield session if session is not None else SimpleNamespace(close=AsyncMock())

    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_session] = _db
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(secrets=None)
    app.dependency_overrides[get_object_storage] = lambda: None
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


@pytest.mark.asyncio
async def test_trajectory_preview_and_download_queue_on_projection_slots(
    monkeypatch,
) -> None:
    """STA-1583: trajectory preview/download wait on PROJECTION_SLOTS; others do not."""
    import asyncio

    from ge_api.services import transcript_projection, transfer_metering
    from ge_api.services.trial_artifacts import ArtifactDownload

    slots = asyncio.Semaphore(0)
    monkeypatch.setattr(transcript_projection, "PROJECTION_SLOTS", slots)
    monkeypatch.setattr(transfer_metering, "_record_best_effort", AsyncMock())
    meta = transfer_metering.TransferMeta(
        user_id="owner",
        organization_id="f834127f-bfff-4def-a8ca-6da66931c3b9",
        feature="artifact_download",
        subject_kind="trial",
        subject_id="f6160d41-ea41-43b5-bc3b-76075c83057b",
    )
    preview_called = False
    download_called = False
    other_called = False
    preview_resolved_evt = asyncio.Event()
    download_resolved_evt = asyncio.Event()

    def read_art(_resolved, name: str) -> TrialArtifactContent:
        """Record which artifact name ran and return scrubbed content."""
        nonlocal preview_called, other_called
        if name == COMBINED:
            preview_called = True
        else:
            other_called = True
        return _content(name=name)

    def open_dl(_resolved, name: str) -> ArtifactDownload:
        """Record download open and return a one-chunk stream."""
        nonlocal download_called
        download_called = True
        return ArtifactDownload(
            name=name,
            kind="agent-trajectory",
            media_type="application/json",
            filename="trace.json",
            chunks=iter(("{ }",)),
        )

    preview_resolved, preview_close = _resolved()
    download_resolved, download_close = _resolved()
    other_resolved, other_close = _resolved()
    resolved_queue = [
        (preview_resolved, preview_resolved_evt),
        (other_resolved, None),
        (download_resolved, download_resolved_evt),
    ]

    async def resolve_next(*_a, **_kw):
        """Return the next stub tree and signal that resolution completed."""
        tree, evt = resolved_queue.pop(0)
        if evt is not None:
            evt.set()
        return tree

    monkeypatch.setattr(trials, "_resolve_trial_artifacts", resolve_next)
    monkeypatch.setattr(trials, "read_artifact", read_art)
    monkeypatch.setattr(trials, "open_artifact_download", open_dl)
    monkeypatch.setattr(
        trials, "_trial_download_transfer", AsyncMock(return_value=meta)
    )

    session_close = AsyncMock()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_make_app(session=SimpleNamespace(close=session_close))
        ),
        base_url="http://test",
    ) as client:
        preview_task = asyncio.create_task(
            client.get(
                f"/trials/{uuid4()}/artifacts/{COMBINED}?empty_if_unavailable=true"
            )
        )
        await asyncio.wait_for(preview_resolved_evt.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert not preview_task.done()
        assert not preview_called
        session_close.assert_awaited_once()

        # Non-trajectory artifact must not wait on PROJECTION_SLOTS.
        other_resp = await client.get(
            f"/trials/{uuid4()}/artifacts/verifier/reward-details.json"
        )
        assert other_resp.status_code == 200
        assert other_called

        download_task = asyncio.create_task(
            client.get(f"/trials/{uuid4()}/artifacts/{COMBINED}/download")
        )
        await asyncio.wait_for(download_resolved_evt.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert not download_task.done()
        assert not download_called

        slots.release()
        preview_resp, download_resp = await asyncio.gather(preview_task, download_task)
    assert preview_resp.status_code == 200
    assert download_resp.status_code == 200
    assert preview_called and download_called
    preview_close.assert_awaited_once()
    other_close.assert_awaited_once()
    download_close.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_queued_trajectory_preview_closes_tree(monkeypatch) -> None:
    """Cancelling a queued trajectory preview still closes its resolved tree."""
    import asyncio

    from ge_api.services import transcript_projection

    monkeypatch.setattr(transcript_projection, "PROJECTION_SLOTS", asyncio.Semaphore(0))
    resolved, close = _resolved()
    resolved_evt = asyncio.Event()
    reader = MagicMock(return_value=_content())

    async def resolve_once(*_a, **_kw):
        """Return *resolved* and signal that the route reached the read step."""
        resolved_evt.set()
        return resolved

    monkeypatch.setattr(trials, "_resolve_trial_artifacts", resolve_once)
    monkeypatch.setattr(trials, "read_artifact", reader)
    session_close = AsyncMock()
    task = asyncio.create_task(
        trials.get_trial_artifact(
            principal=USER,
            session=SimpleNamespace(close=session_close),  # type: ignore[arg-type]
            services=SimpleNamespace(secrets=None),  # type: ignore[arg-type]
            storage=None,  # type: ignore[arg-type]
            artifact_storage=None,  # type: ignore[arg-type]
            original_artifact_storage=None,  # type: ignore[arg-type]
            lane_outputs=None,  # type: ignore[arg-type]
            trial_id=uuid4(),
            name=COMBINED,
            empty_if_unavailable=True,
        )
    )
    await asyncio.wait_for(resolved_evt.wait(), timeout=2)
    await asyncio.sleep(0.05)
    assert not task.done()
    session_close.assert_awaited_once()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    reader.assert_not_called()
    close.assert_awaited_once()
