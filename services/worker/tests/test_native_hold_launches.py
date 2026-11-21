"""A worker launch leaves a sign-in a running native-auth job holds to that job."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

import pytest
from test_cli_model_listing import _codex_auth, _jwt
from test_plugin_run_activities import FakeJobs, FakeSecrets, _deps, _seed
from test_plugin_run_activities import sessions as sessions
from test_plugin_run_activities import store as store
from test_task_qa_activities import seed_conversation

from ge_api.db.tables import Analysis, JobCredential, JobSubmission, UserCredential
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.credentials import CredentialUnusable
from ge_core.models.credential import CredentialKind, CredentialRole
from ge_core.plugins.skill2env.contracts import GENERATION_KIND
from ge_core.ports.runner import RunStatus
from ge_worker.plugin_runs import PluginRunActivities, PluginRunUnavailable
from ge_worker.task_qa import TaskQaActivities


def _signed_in(seconds_left: int) -> str:
    """A Codex sign-in whose access token ends *seconds_left* from now."""
    auth = json.loads(_codex_auth("rt-held"))
    auth["tokens"]["access_token"] = _jwt(
        int(datetime.now(UTC).timestamp()) + seconds_left
    )
    return json.dumps(auth)


async def _hold(sessions, credential_id: UUID) -> UUID:  # noqa: ANN001
    """Bind the sign-in to a running Skill2Env conversion, as admission writes it."""
    async with sessions() as db, db.begin():
        credential = await db.get_one(UserCredential, credential_id)
        job = JobSubmission(
            submitted_by=credential.user_id,
            kind=GENERATION_KIND,
            environment="gcpbatch",
            status=RunStatus.RUNNING,
            harbor_job_config={},
            credentials=[
                JobCredential(role=CredentialRole.AGENT, credential_id=credential_id)
            ],
            max_attempts=1,
            attempts=1,
        )
        db.add(job)
        await db.flush()
        return job.job_id


@pytest.fixture
def exchanges(monkeypatch) -> list[str]:  # noqa: ANN001
    """Each refresh-token exchange the provider is asked for."""
    from ge_core.credentials import oauth_refresh

    calls: list[str] = []

    async def exchange(url, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Record the exchange and return a token that lasts ten days."""
        calls.append(url)
        return {
            "access_token": _jwt(int(datetime.now(UTC).timestamp()) + 864_000),
            "refresh_token": "rt-new",
            "id_token": "id-new",
        }

    monkeypatch.setattr(oauth_refresh, "_exchange", exchange)
    return calls


async def test_a_plugin_launch_names_the_conversion_holding_its_due_sign_in(
    sessions, store, tmp_path, exchanges
) -> None:
    """A plugin run refuses a sign-in still due after refresh; when a running conversion
    holds it, the refusal names that job and the provider is asked nothing."""
    analysis_id = await _seed(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_signed_in(900),
    )
    async with sessions() as db:
        credential_id = (await db.get_one(Analysis, analysis_id)).credential_id
    holder = await _hold(sessions, credential_id)
    jobs = FakeJobs()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    )

    with pytest.raises(PluginRunUnavailable, match=f"Skill2Env job {holder}"):
        await activities.launch(str(analysis_id), "cas:x/y")
    assert exchanges == []
    assert jobs.runs == []


def _task_qa(sessions, store, tmp_path, jobs, secrets) -> TaskQaActivities:  # noqa: ANN001
    """Task QA's activities over the test database, with the fakes for Google."""
    return TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )


async def test_a_conversation_launch_runs_a_held_sign_in_unrotated(
    sessions, store, tmp_path, exchanges
) -> None:
    """Task QA hands the CLI the stored token of a due sign-in a running conversion
    holds, as a job launch does, and spends none of its refresh token."""
    signed_in = _signed_in(900)
    session_id = await seed_conversation(
        sessions, store, kind=CredentialKind.OAUTH_SUBSCRIPTION, secret=signed_in
    )
    async with sessions() as db:
        credential_id = (await db.get_one(TaskQaSession, session_id)).credential_id
    await _hold(sessions, credential_id)
    jobs, secrets = FakeJobs(), FakeSecrets()

    await _task_qa(sessions, store, tmp_path, jobs, secrets).launch(str(session_id), 1)

    assert exchanges == []
    private = json.loads(secrets.versions[f"ge-task-qa-{session_id}-1"][0])
    assert json.loads(private["credential"])["tokens"]["refresh_token"] == "rt-held"
    assert len(jobs.runs) == 1


async def test_a_conversation_launch_refuses_an_expired_held_sign_in(
    sessions, store, tmp_path, exchanges
) -> None:
    """An expired sign-in a running conversion holds is refused at a Task QA launch,
    naming that job, as a job launch refuses it; no CLI starts."""
    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_signed_in(-3600),
    )
    async with sessions() as db:
        credential_id = (await db.get_one(TaskQaSession, session_id)).credential_id
    holder = await _hold(sessions, credential_id)
    jobs, secrets = FakeJobs(), FakeSecrets()

    with pytest.raises(CredentialUnusable, match=f"Skill2Env job {holder}"):
        await _task_qa(sessions, store, tmp_path, jobs, secrets).launch(
            str(session_id), 1
        )
    assert exchanges == []
    assert (jobs.runs, secrets.versions) == ([], {})
