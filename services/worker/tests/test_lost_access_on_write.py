"""A write that takes a run's access away marks the run in its own commit, and the
due-look pass delivers the wake even when the commit's own nudge is lost."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_look_at import _Client
from test_plugin_run_activities import ADMIN, LAUNCHER
from test_plugin_run_activities import sessions as sessions
from test_plugin_run_activities import store as store
from test_task_qa_activities import _running_pair

from ge_api.analysis_targets import AnalysisStatus, PluginLaunch
from ge_api.db import session as db_session
from ge_api.db.tables import Analysis, AnalysisRolePick, UserCredential
from ge_api.db.tables.identity import Identity, User
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.credentials import revoke_credential
from ge_api.services.identity_lifecycle import DeletionEvent, IdentityLifecycle
from ge_api.services.plugin_runs import PluginPick, save_settings
from ge_api.services.user_roles import set_role
from ge_core.ports.identity import Principal, Role
from ge_worker.activities import JobActivities

PROVIDER = "oidc:https://api.workos.com/:client_test"


@pytest.fixture
def wakes(monkeypatch) -> list[bool]:
    """Each dispatcher pass the session's commits ask for."""
    passes: list[bool] = []

    async def wake() -> None:
        """Record the dispatcher pass the commit asks for."""
        passes.append(True)

    monkeypatch.setattr(db_session, "_waker", wake)
    return passes


async def _pair(sessions, store, wakes: list[bool]) -> tuple[UUID, UUID]:
    """The launched run and live session, with the passes their seeding asked for
    forgotten, so a test counts only its own write's."""
    analysis_id, session_id, _ = await _running_pair(sessions, store)
    await asyncio.sleep(0)
    wakes.clear()
    return analysis_id, session_id


async def _looks(sessions, analysis_id: UUID, session_id: UUID) -> tuple[bool, bool]:
    """Whether the run and the session carry a look, as a write's commit leaves them."""
    await asyncio.sleep(0)
    async with sessions() as db:
        run = await db.get(Analysis, analysis_id)
        chat = await db.get(TaskQaSession, session_id)
        return run.look_at is not None, chat.look_at is not None


async def _delete_user(sessions, user_id: str) -> None:
    """Apply a WorkOS deletion event for the account's one identity, as the webhook and
    the identity sync do."""
    async with sessions() as db, db.begin():
        db.add(Identity(provider=PROVIDER, subject="user_gone", user_id=user_id))

    async def fetch(_after: str | None) -> list[DeletionEvent]:
        """One page holding the event."""
        return [
            DeletionEvent.model_validate(
                {
                    "id": "event_a",
                    "event": "user.deleted",
                    "created_at": "2026-11-17T00:00:00Z",
                    "data": {"id": "user_gone"},
                }
            )
        ]

    await IdentityLifecycle(sessions, PROVIDER).reconcile(fetch)


@pytest.mark.parametrize(
    ("deleted", "run_stops", "session_stops"),
    [(LAUNCHER, True, False), (ADMIN, True, True)],
)
async def test_a_deletion_event_marks_the_rows_it_stops_and_asks_for_a_pass(
    sessions, store, wakes, deleted, run_stops, session_stops
) -> None:
    """The account's tombstone commits with a look on its launched run and its live
    session, and no other, so the dispatcher wakes them with no sweep."""
    analysis_id, session_id = await _pair(sessions, store, wakes)

    await _delete_user(sessions, deleted)

    assert await _looks(sessions, analysis_id, session_id) == (run_stops, session_stops)
    assert wakes == [True]


async def test_revoking_the_credential_marks_the_run_it_cancels_and_the_session(
    sessions, store, wakes
) -> None:
    """A revoke cancels the queued run, which the row's trigger marks, so only the pass
    is missing there; the session on the credential has no mark and gets one."""
    analysis_id, session_id = await _pair(sessions, store, wakes)

    async with sessions() as db, db.begin():
        credential_id = await db.scalar(sa.select(UserCredential.credential_id))
        await revoke_credential(db, store, credential_id=credential_id, user_id=ADMIN)

    assert await _looks(sessions, analysis_id, session_id) == (True, True)
    async with sessions() as db:
        assert (await db.get(Analysis, analysis_id)).status == AnalysisStatus.CANCELLED
    assert wakes == [True]


async def test_demoting_the_owner_marks_the_session_the_switch_now_refuses(
    sessions, store, wakes
) -> None:
    """Task QA's switch reads the caller's role; the run reads only that the account is
    active, so only the session is marked."""
    analysis_id, session_id = await _pair(sessions, store, wakes)

    async with sessions() as db, db.begin():
        await set_role(db, ADMIN, Role.CONTRIBUTOR)

    assert await _looks(sessions, analysis_id, session_id) == (False, True)
    assert wakes == [True]


async def test_switching_the_plugin_off_marks_its_live_sessions(
    sessions, store, wakes
) -> None:
    """Saving the switch commits with a look on each live session of the plugin."""
    analysis_id, session_id = await _pair(sessions, store, wakes)

    async with sessions() as db, db.begin():
        await save_settings(
            db,
            Principal(user_id=ADMIN, role=Role.ADMIN),
            "task-qa",
            launch=PluginLaunch.OFF,
            pick=PluginPick(None, None, None),
        )

    assert await _looks(sessions, analysis_id, session_id) == (False, True)
    assert wakes == [True]


async def test_a_write_that_stops_nothing_marks_nothing_and_asks_for_no_pass(
    sessions, store, wakes
) -> None:
    """A role change for an account that owns no session and pays for no run."""
    analysis_id, session_id = await _pair(sessions, store, wakes)

    async with sessions() as db, db.begin():
        await set_role(db, LAUNCHER, Role.CONTRIBUTOR)

    assert await _looks(sessions, analysis_id, session_id) == (False, False)
    assert wakes == []


@pytest.mark.parametrize("nudge", ["never sent", "refused"])
async def test_a_lost_nudge_leaves_the_look_the_due_pass_delivers(
    sessions, store, monkeypatch, nudge
) -> None:
    """The API dying between the commit and the nudge, or Temporal refusing it, loses
    only the nudge: the row is the outbox, and the next due-look pass signals it."""
    analysis_id, session_id, _ = await _running_pair(sessions, store)

    async def refused() -> None:
        """Temporal turning the nudge away."""
        raise ConnectionError("temporal down")

    monkeypatch.setattr(
        db_session, "_waker", None if nudge == "never sent" else refused
    )
    await _delete_user(sessions, ADMIN)
    await asyncio.sleep(0)

    client = _Client()
    service = SimpleNamespace(sessionmaker=sessions, deployment="qa-test")
    activities = _job_activities(service, client)
    await activities.wake_due()

    assert sorted(client.signals) == sorted(
        [f"plugin-run/{analysis_id}", f"task-qa/{session_id}/1"]
    )
    assert await _looks(sessions, analysis_id, session_id) == (False, False)


async def test_a_starting_worker_stops_a_run_no_write_marked(sessions, store) -> None:
    """An account turned off by hand, or a commit whose process died, sets no look: the
    one pass a worker makes at its start finds the run and signals its workflow."""
    analysis_id, session_id, service = await _running_pair(sessions, store)
    async with sessions() as db, db.begin():
        await db.execute(
            sa.update(User).where(User.user_id == LAUNCHER).values(is_active=False)
        )
    client = _Client()
    activities = _job_activities(service, client)

    assert await activities.stop_lost_access() == 1

    assert client.signals == [f"plugin-run/{analysis_id}"]
    assert await _looks(sessions, analysis_id, session_id) == (False, False)


async def test_a_start_pass_that_fails_is_run_again(monkeypatch) -> None:
    """A refused pass is not lost: it runs again on a doubling wait until it holds."""
    from ge_api.db import background

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    attempts: list[int] = []

    async def attempt() -> None:
        """Fail the first time, as a refused Temporal does."""
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("temporal down")

    background.run_beside_retrying(attempt, "lost access test pass")
    # The first drain ends the failed pass, which starts the retry the second ends.
    await background.drain_beside()
    await background.drain_beside()

    assert len(attempts) == 2


async def test_a_refused_wake_for_a_deleted_row_raises_for_the_start_pass(
    sessions,
) -> None:
    """No row holds a deleted run's wake, so the start pass that sends it must raise on
    a refusal, which `run_beside_retrying` retries; a second try that holds returns."""
    from uuid import uuid4

    from test_look_at import _activities

    workflow_id = f"plugin-run/{uuid4()}"
    client = _Client()
    client.listed = [workflow_id]
    client.failures[workflow_id] = 1
    activities = _activities(sessions, client)

    with pytest.raises(RuntimeError, match="1 of 1 wakes failed"):
        await activities.wake_deleted_rows()

    assert await activities.wake_deleted_rows() == 1
    assert client.signals == [workflow_id]


async def test_the_pass_looks_only_for_a_credential_that_expired(
    sessions, store
) -> None:
    """Expiry is no write, so the pass keeps that one read: a session on an expired
    credential is marked, and a run whose account was deactivated is not."""
    from ge_api.services.run_access import Scope

    analysis_id, session_id, service = await _running_pair(sessions, store)
    async with sessions() as db, db.begin():
        await db.execute(sa.update(UserCredential).values(expires_at=_hours_ago(1)))
        await db.execute(
            sa.update(User).where(User.user_id == LAUNCHER).values(is_active=False)
        )
        await db.execute(sa.update(TaskQaSession).values(look_at=None))

    assert await service.mark_revoked_runs(Scope(expired=True)) == ([], [session_id])
    assert await _looks(sessions, analysis_id, session_id) == (False, True)


async def test_the_pass_asks_only_for_expired_credentials_before_it_calls_batch() -> (
    None
):
    """A Batch outage cannot hold back an expired session or a local exit."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services.run_access import Scope
    from ge_worker.activities import JOBS, TASK_QA

    conversation, local = uuid4(), uuid4()
    calls: list[Any] = []
    activities: Any = JobActivities.__new__(JobActivities)
    activities._service = SimpleNamespace(
        mark_revoked_runs=AsyncMock(return_value=([], [conversation])),
        mark_exited_supervisors=AsyncMock(return_value=[local]),
        mark_batch_looks=AsyncMock(side_effect=ConnectionError("batch down")),
    )

    async def wake(ids: list[Any], table: Any = JOBS) -> int:
        """Record each table's wake."""
        calls.append((ids, table))
        return len(ids)

    activities.wake = wake
    with pytest.raises(ConnectionError):
        await activities.sweep_batch_status()

    activities._service.mark_revoked_runs.assert_awaited_once_with(Scope(expired=True))
    assert calls == [([conversation], TASK_QA), ([local], JOBS)]


def _job_activities(service: Any, client: Any) -> JobActivities:
    """`JobActivities` over *service* and the fake Temporal *client*."""
    temporal: Any = SimpleNamespace(control_task_queue="q")
    return JobActivities(service, client, temporal, host_queue=None)


def _hours_ago(hours: int) -> datetime:
    """A moment *hours* before now."""
    return datetime.now(UTC) - timedelta(hours=hours)


async def test_a_mark_that_fails_leaves_the_probe_revocation_and_is_tried_again(
    sessions, store, wakes, monkeypatch
) -> None:
    """A lock timeout on the sessions' look must not undo the revocation the live probe
    committed; the look is retried on a doubling wait."""
    from ge_api.db import background
    from ge_api.services import credentials, run_access

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    analysis_id, session_id = await _pair(sessions, store, wakes)
    real = run_access.mark_lost_access
    tries: list[int] = []

    async def flaky(db: Any, **kwargs: Any) -> Any:
        """Time out the first mark, as a lock held by a worker does."""
        tries.append(1)
        if len(tries) == 1:
            raise sa.exc.OperationalError("UPDATE", {}, Exception("lock timeout"))
        return await real(db, **kwargs)

    monkeypatch.setattr(run_access, "mark_lost_access", flaky)
    async with sessions() as db:
        credential_id = await db.scalar(sa.select(UserCredential.credential_id))
        await credentials._persist_revocation(db, credential_id, datetime.now(UTC))

    async with sessions() as db:
        assert (await db.get(UserCredential, credential_id)).revoked_at is not None
    # The first drain ends the failed mark, which starts the retry the second ends.
    await background.drain_beside()
    await background.drain_beside()

    assert len(tries) == 2
    assert await _looks(sessions, analysis_id, session_id) == (False, True)


async def test_a_write_sets_a_newer_look_on_a_row_that_already_carries_one(
    sessions, store, wakes
) -> None:
    """The dispatcher may have read and signalled a row's look before the write commits,
    and it clears only a look still unchanged, so the write sets a newer one."""
    analysis_id, session_id = await _pair(sessions, store, wakes)
    old = datetime.now(UTC) - timedelta(minutes=1)
    async with sessions() as db, db.begin():
        await db.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == analysis_id)
            .values(look_at=old)
        )
        await db.execute(
            sa.update(TaskQaSession)
            .where(TaskQaSession.session_id == session_id)
            .values(look_at=old)
        )

    await _delete_user(sessions, ADMIN)

    async with sessions() as db:
        run = await db.get(Analysis, analysis_id)
        chat = await db.get(TaskQaSession, session_id)
        assert (run.look_at > old, chat.look_at > old) == (True, True)


async def test_the_start_pass_of_the_api_marks_a_revocation_whose_mark_was_lost(
    sessions, store, wakes
) -> None:
    """A probe revocation commits before its mark, so a process that dies between them
    leaves a live session with no look; the pass a starting API makes sets it."""
    from ge_api.services.run_access import mark_lost_access_at_start

    analysis_id, session_id = await _pair(sessions, store, wakes)
    async with sessions() as db, db.begin():
        await db.execute(sa.update(UserCredential).values(revoked_at=datetime.now(UTC)))

    await mark_lost_access_at_start(sessions)

    assert await _looks(sessions, analysis_id, session_id) == (False, True)
    assert wakes == [True]


async def test_a_retry_that_succeeds_leaves_no_entry_behind(monkeypatch) -> None:
    """Each deleted workflow retries under its own key, so a finished retry drops its
    entry, or the registry grows by one per failed signal."""
    from ge_api.db import background

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    tries: list[int] = []

    async def attempt() -> None:
        """Fail the first time, as a refused Temporal does."""
        tries.append(1)
        if len(tries) == 1:
            raise ConnectionError("temporal down")

    background.run_beside_retrying(attempt, "entry test pass", "entry-test-key")
    await background.drain_beside()
    await background.drain_beside()
    await asyncio.sleep(0)

    assert (len(tries), "entry-test-key" in background._retries) == (2, False)


async def test_deleting_the_payer_of_a_later_role_marks_the_run(
    sessions, store, wakes
) -> None:
    """A later role can be paid with another account's credential, so deleting that
    account stops the run though its submitter and first credential are still good."""
    analysis_id, session_id = await _pair(sessions, store, wakes)
    async with sessions() as db, db.begin():
        source = await db.scalar(sa.select(UserCredential))
        db.add(User(user_id="role-payer", role=Role.CONTRIBUTOR))
        await db.flush()
        paid = UserCredential(
            user_id="role-payer",
            provider=source.provider,
            kind=source.kind,
            label="role payer",
            secret_ref="role-payer-ref",
            fingerprint="role-payer-fingerprint",
            hint="payer",
        )
        db.add(paid)
        await db.flush()
        db.add(
            AnalysisRolePick(
                analysis_id=analysis_id,
                role="reviewer",
                agent="codex",
                model="gpt-6-luna",
                credential_id=paid.credential_id,
            )
        )

    await _delete_user(sessions, "role-payer")

    assert await _looks(sessions, analysis_id, session_id) == (True, False)
    assert wakes == [True]
