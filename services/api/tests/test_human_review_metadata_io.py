"""Metadata vault reads share review capacity without retaining request transactions."""

import asyncio

import pytest
import sqlalchemy as sa
from test_human_review_credential_renewal import (
    _current_cohort,
    _open,
    _request_sessions,  # noqa: F401
    _rotate,
    _saved,
)
from test_human_review_credential_renewal import (
    session as credential_session,
)
from test_human_reviews import EDITOR, OWNER

from ge_api.db.tables import RunGroup
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.human_reviews import HumanReviewSample
from ge_api.services import human_review_read_admission as admission
from ge_api.services.human_review_contract import ReviewArtifactError
from ge_api.services.human_review_credentials import load_review_scrub_context
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role

session = credential_session


@pytest.fixture
async def metadata_cohort(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Keep real credentials, retained sources, request sessions and a saved display."""
    state = await _current_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    opened = await _open(client, state)
    await _saved(client, state, opened)
    return state


@pytest.mark.parametrize("suffix", ["", "/export"])
async def test_metadata_vault_reads_release_request_transactions(
    client, session, metadata_cohort, api_app, monkeypatch, suffix
):
    """Metadata and export resolve real vault material under idle shared admission."""
    state = metadata_cohort
    original = state["vault"].get
    transactions, backends = [], []

    async def observed(reference):
        """Observe actual sessions and backend ownership at the vault boundary."""
        transactions.extend(
            request.in_transaction()
            for request in api_app.state.review_request_sessions
        )
        async with session.bind.connect() as observer:
            backends.append(
                list(
                    await observer.execute(
                        sa.text(
                            "SELECT a.state, a.xact_start, EXISTS ("
                            "SELECT 1 FROM pg_locks l WHERE l.pid=a.pid AND l.granted"
                            ") AS locked FROM pg_stat_activity a "
                            "JOIN human_review_read_reservations "
                            "r ON r.backend_pid=a.pid "
                            "AND r.backend_started_at=a.backend_start"
                        )
                    )
                )
            )
        return await original(reference)

    monkeypatch.setattr(state["vault"], "get", observed)
    response = await client.get(state["path"] + suffix, headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    assert transactions and not any(transactions)
    assert backends and all(len(rows) == 1 for rows in backends)
    assert all(
        row.state == "idle" and row.xact_start is None and not row.locked
        for rows in backends
        for row in rows
    )


@pytest.mark.parametrize("bound", ["principal", "global"])
async def test_metadata_admission_refuses_before_vault(
    client, session, metadata_cohort, monkeypatch, bound
):
    """A held logical read prevents another metadata read from reaching the vault."""
    state = metadata_cohort
    if bound == "global":
        monkeypatch.setattr(admission.admission, "MAX_ACTIVE_PREPARATIONS", 1)
    holder = OWNER if bound == "principal" else EDITOR
    before = len(state["vault"].reads)
    async with admission.read_reservation(session, holder) as admitted:
        assert admitted
        response = await client.get(state["path"], headers=as_user(OWNER))
        assert response.status_code == 409, response.text
        assert len(state["vault"].reads) == before


async def test_metadata_cancellation_drains_vault_before_releasing_admission(
    client, session, metadata_cohort, monkeypatch
):
    """Repeated cancellation cannot release capacity while owned vault work runs."""
    state = metadata_cohort
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = state["vault"].get

    async def blocked(reference):
        """Retain one actual vault lookup until the test releases its owner."""
        entered.set()
        try:
            await release.wait()
            return await original(reference)
        finally:
            finished.set()

    monkeypatch.setattr(state["vault"], "get", blocked)
    pending = asyncio.create_task(client.get(state["path"], headers=as_user(OWNER)))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        pending.cancel()
        await asyncio.sleep(0)
        async with admission.read_reservation(session, OWNER) as admitted:
            assert not admitted
        assert not pending.done() and not finished.is_set()
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert finished.is_set()
    async with admission.read_reservation(session, OWNER) as admitted:
        assert admitted


@pytest.mark.parametrize("change", ["credential", "grant"])
async def test_metadata_rechecks_changes_during_vault(
    client, session, metadata_cohort, monkeypatch, change
):
    """Material rotation or lost evidence access withholds a read begun earlier."""
    state = metadata_cohort
    entered, release = asyncio.Event(), asyncio.Event()
    original = state["vault"].get
    actor = OWNER if change == "credential" else EDITOR
    group = await session.get(RunGroup, state["group_id"])
    benchmark_id = group.custom_benchmark_id
    await session.close()

    async def blocked(reference):
        """Hold the canonical material fetch across a committed source change."""
        entered.set()
        await release.wait()
        return await original(reference)

    monkeypatch.setattr(state["vault"], "get", blocked)
    pending = asyncio.create_task(client.get(state["path"], headers=as_user(actor)))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if change == "credential":
            await _rotate(session, state, "B")
        else:
            await session.execute(
                sa.delete(CustomBenchmarkShare).where(
                    CustomBenchmarkShare.benchmark_id == benchmark_id,
                    CustomBenchmarkShare.user_id == EDITOR,
                )
            )
            await session.commit()
    finally:
        release.set()
    response = await asyncio.wait_for(pending, 5)
    assert response.status_code == 409, response.text


async def test_context_subwork_cannot_reuse_another_tasks_lease(
    session, metadata_cohort
):
    """A child task must obtain its own principal capacity, even on the same session."""
    state = metadata_cohort
    sample = await session.scalar(sa.select(HumanReviewSample))
    trial_id, job_id = sample.trial_id, sample.job_id
    await session.close()
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    async with admission.read_reservation(session, OWNER) as admitted:
        assert admitted
        context = await load_review_scrub_context(
            session, state["vault"], job_id, trial_id=trial_id, principal=principal
        )
        assert context.matches_trial(trial_id, job_id)
        await session.close()
        pending = asyncio.create_task(
            load_review_scrub_context(
                session, state["vault"], job_id, trial_id=trial_id, principal=principal
            )
        )
        with pytest.raises(ReviewArtifactError) as refused:
            await pending
        assert refused.value.code == "resource_limit"
