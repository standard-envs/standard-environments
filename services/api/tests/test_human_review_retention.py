"""Retained decisions stay replayable and export with bounded owned encoding."""

import asyncio
import threading
from uuid import UUID

import pytest
import sqlalchemy as sa
from human_review_artifact_fixtures import use_review_request_sessions
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_human_review_credential_security import (
    _native_cohort,
)
from test_human_review_credential_security import (
    session as credential_session,
)
from test_human_reviews import OWNER, _open

from ge_api.db.tables.human_reviews import (
    HumanReviewDecision,
    HumanReviewPresentation,
)
from ge_api.human_review_schemas import HumanReviewSave
from ge_api.services import human_review_read_admission as admission
from ge_api.services import human_review_reads as reads
from ge_api.services.human_review_access import _digest
from ge_api.testing import as_user

session = credential_session
LIMIT_MESSAGE = (
    "This review has reached its revision limit. Your saved history remains available."
)


async def _history(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, count
):
    """Retain production-shaped legacy revisions through the existing row guards."""
    api_app.state.review_request_sessions = use_review_request_sessions(
        api_app, session
    )
    group_id, task_id, _ = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    path, opened = await _open(client, group_id, task_id)
    presentation_id = UUID(opened["presentation_id"])
    first = dict(
        presentation_id=opened["presentation_id"],
        expected_revision=0,
        idempotency_key="retained-1",
        outcome="skip",
        selected_candidate_ids=[],
        notes="revision1-😀",
    )
    saved = await client.put(path + "/decision", json=first, headers=as_user(OWNER))
    assert saved.status_code == 200, saved.text
    for revision in range(2, count + 1):
        body = HumanReviewSave(
            **{
                **first,
                "expected_revision": revision - 1,
                "idempotency_key": f"retained-{revision}",
                "notes": f"revision{revision}-😀",
            }
        )
        await session.execute(
            sa.update(HumanReviewPresentation)
            .where(HumanReviewPresentation.presentation_id == presentation_id)
            .values(revision=revision)
        )
        session.add(
            HumanReviewDecision(
                presentation_id=presentation_id,
                revision=revision,
                outcome=body.outcome,
                selected_candidate_ids=[],
                notes=body.notes,
                idempotency_key=body.idempotency_key,
                request_digest=_digest(body.model_dump(mode="json")),
            )
        )
        await session.flush()
    await session.commit()
    return path, presentation_id, first


@pytest.mark.parametrize("count", [128, 129])
async def test_revision_limit_preserves_replay_and_retained_history(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, count
):
    """Limits block new appends while old idempotency keys and every vote survive."""
    path, presentation, first = await _history(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, count
    )
    replay = await client.put(path + "/decision", json=first, headers=as_user(OWNER))
    assert replay.status_code == 200, replay.text
    assert replay.json()["revision"] == count
    rejected = await client.put(
        path + "/decision",
        headers=as_user(OWNER),
        json={**first, "expected_revision": count, "idempotency_key": "over-limit"},
    )
    assert rejected.status_code == 409, "new revision exceeded the retained limit"
    assert rejected.json()["detail"] == LIMIT_MESSAGE
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(HumanReviewDecision)
            .where(HumanReviewDecision.presentation_id == presentation)
        )
        == count
    )
    exported = await client.get(path + "/export", headers=as_user(OWNER))
    assert exported.status_code == 200, exported.text
    assert [row["revision"] for row in exported.json()["revisions"]] == list(
        range(1, count + 1)
    )
    history = await client.get(path + "/history", headers=as_user(OWNER))
    assert history.status_code == 200, history.text
    latest = history.json()["presentations"][0]
    assert latest["revision"] == count
    assert latest["decision"]["notes"] == f"revision{count}-😀"


@pytest.mark.parametrize("cancel", [False, True])
async def test_legacy_export_retains_admission_and_complete_wire_history(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, cancel
):
    """Legacy exports encode under owned admission without loading all revisions."""
    path, presentation, _ = await _history(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, 129
    )
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    loop, loop_thread = asyncio.get_running_loop(), threading.get_ident()
    entered, release, exited = asyncio.Event(), threading.Event(), asyncio.Event()
    original, calls, statements = reads.encode_json, [], []

    def encoding(*args, **kwargs):
        """Hold the first worker call through admission and cancellation checks."""
        assert threading.get_ident() != loop_thread
        calls.append(threading.get_ident())
        if len(calls) == 1:
            loop.call_soon_threadsafe(entered.set)
            try:
                assert release.wait(timeout=5)
            finally:
                loop.call_soon_threadsafe(exited.set)
        return original(*args, **kwargs)

    def record(_connection, _cursor, statement, *_args):
        """Observe native keyset page selection without replacing database behavior."""
        normalized = statement.lower()
        if "from human_review_decisions" in normalized and "order by" in normalized:
            statements.append(normalized)

    monkeypatch.setattr(reads, "encode_json", encoding)
    sa.event.listen(session.bind.sync_engine, "before_cursor_execute", record)
    pending = asyncio.create_task(client.get(path + "/export", headers=as_user(OWNER)))
    signal = asyncio.create_task(entered.wait())
    try:
        await asyncio.wait_for(
            asyncio.wait({pending, signal}, return_when=asyncio.FIRST_COMPLETED), 5
        )
        assert entered.is_set(), "export bypassed bounded owned worker encoding"
        assert not any(
            request.in_transaction()
            for request in api_app.state.review_request_sessions
        )
        async with (
            factory() as observer,
            admission.read_reservation(observer, OWNER) as admitted,
        ):
            assert not admitted
        if cancel:
            pending.cancel()
            await asyncio.sleep(0)
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done() and not exited.is_set()
    finally:
        release.set()
        signal.cancel()
        completed = await asyncio.gather(pending, signal, return_exceptions=True)
        sa.event.remove(session.bind.sync_engine, "before_cursor_execute", record)
    if cancel:
        assert isinstance(completed[0], asyncio.CancelledError)
    else:
        response = completed[0]
        assert not isinstance(response, BaseException), response
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["presentation"]["presentation_id"] == str(presentation)
        assert [row["revision"] for row in payload["revisions"]] == list(range(1, 130))
        assert payload["revisions"][-1]["notes"] == "revision129-😀"
        assert len(statements) >= 2 and all("limit" in query for query in statements)
    async with (
        factory() as observer,
        admission.read_reservation(observer, OWNER) as admitted,
    ):
        assert admitted
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(HumanReviewDecision)
            .where(HumanReviewDecision.presentation_id == presentation)
        )
        == 129
    )
    retained = await session.get(HumanReviewPresentation, presentation)
    assert retained.revision == 129
