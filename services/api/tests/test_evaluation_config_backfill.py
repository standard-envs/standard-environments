from __future__ import annotations

from uuid import UUID, uuid4

from ge_api.db.tables import Job, JobEnv, JobSubmission, Trial
from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus


def _trial(
    *,
    trial_id: UUID | None = None,
    job_id: UUID | None = None,
    version: str | None = "1.2.3",
) -> Trial:
    return Trial(
        trial_id=trial_id or uuid4(),
        job_id=job_id,
        trial_name="historical",
        task_name="org/task",
        agent_name="codex",
        model_name="gpt-5.5",
        model_provider="openai",
        submitted_by="dev-admin",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={
            "agent_info": {
                "name": "codex",
                "version": version,
                "model_info": {"provider": "openai", "name": "gpt-5.5"},
            },
            "config": {
                "agent": {
                    "kwargs": {
                        "reasoning_effort": "xhigh",
                        "web_search": "live",
                        "secret": "never-project-this",
                    }
                }
            },
        },
    )


async def test_backfill_projects_safe_config_and_judge_selectors(
    session, users
) -> None:
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="docker",
            harbor_job_config={},
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(job_id=job_id)
    session.add(trial)
    session.add_all(
        [
            JobEnv(job_id=job_id, name="REWARDKIT_JUDGE", value="codex"),
            JobEnv(job_id=job_id, name="REWARDKIT_MODEL", value="gpt-5.2"),
        ]
    )
    await session.flush()

    preview = await backfill_evaluation_configs(session, dry_run=True)
    assert preview.projected_trial_ids == [trial.trial_id]
    assert trial.evaluation_config is None

    report = await backfill_evaluation_configs(session)
    assert (report.considered, report.projected, report.unresolved) == (1, 1, 0)
    await session.refresh(trial)
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["reasoning_effort"] == "xhigh"
    assert trial.evaluation_config["agent_options"] == {
        "reasoning_effort": "xhigh",
        "web_search": "live",
    }
    assert trial.evaluation_config["judge"] == {
        "backend": "codex",
        "model": "gpt-5.2",
        "effort": "provider_default",
    }
    assert trial.evaluation_config_digest.startswith("sha256:")
    assert (await backfill_evaluation_configs(session)).considered == 0


async def test_backfill_pages_past_unresolved_historical_evidence(
    session, users
) -> None:
    unresolved = _trial(trial_id=UUID(int=1), version=None)
    resolved = _trial(trial_id=UUID(int=2))
    session.add_all([unresolved, resolved])
    await session.flush()

    first = await backfill_evaluation_configs(session, limit=1)
    assert first.unresolved_trial_ids == [unresolved.trial_id]
    assert first.page_exhausted is False

    second = await backfill_evaluation_configs(
        session, limit=1, after=first.last_trial_id
    )
    assert second.projected_trial_ids == [resolved.trial_id]
    assert second.page_exhausted is False
