"""The leaderboard completion route: finish a round with its exact launch."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from run_groups_api_support import (
    _listed_codex,
)

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Task,
    Trial,
    TrialReward,
    UserCredential,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import write_bundle
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OTHER = "dev-reviewer"


ROUND_DIGEST = "sha256:" + "5" * 64


async def _score(
    session,
    job: JobSubmission,
    *,
    harness_version: str,
    credential_source: CredentialSource = CredentialSource.BYO_API_KEY,
    digest: str = ROUND_DIGEST,
    effort: str | None = "high",
    finished: datetime = datetime(2026, 9, 30, tzinfo=UTC),
) -> None:
    """Score `job` as the production ingest does, under `digest`."""
    job.status = RunStatus.SUCCEEDED
    session.add(
        Job(
            job_id=job.job_id, n_total_trials=1, n_completed_trials=1, harbor_payload={}
        )
    )
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=f"trial-{job.job_id}",
        finished_at=finished,
        started_at=finished - timedelta(minutes=5),
        task_id=job.task_id,
        task_name="task-0",
        task_digest=await _task_digest(session, job.task_id),
        agent_name="codex",
        model_name="gpt-5.4-mini",
        model_provider="openai",
        evaluation_config={
            "model_provider": "openai",
            "model_name": "gpt-5.4-mini",
            "harness": "codex",
            "harness_version": harness_version,
            "reasoning_effort": effort or "provider_default",
            "agent_options": {"reasoning_effort": effort} if effort else {},
            "credential_source": credential_source.value,
            "environment": {"type": "docker", "source_build": False},
            "judge": {
                "backend": "task_default",
                "model": "task_default",
                "effort": "provider_default",
            },
        },
        evaluation_config_digest=digest,
        submitted_by=job.submitted_by,
        credential_source=credential_source,
        harbor_payload={"_ge_evidence_authority": "batch_attested"},
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=1.0,
            status=RewardStatus.SCORED,
        )
    )
    await session.commit()


async def _task_digest(session, task_id: UUID) -> str:
    """The task version's digest, which a scored trial must carry."""

    task = await session.get(Task, task_id)
    assert task is not None
    return task.digest


LONG_HORIZON = (
    "\n[agent]\ntimeout_sec = 72000.0\n"
    '\n[environment.env]\nTASK_BUDGET_SECS = "72000"\n'
    "\n[metadata.ge]\ncontinue_until_budget = true\n"
)


async def _own_sign_in(session, user: str, *, label: str) -> str:
    """A codex sign-in of `user`'s, listed at the round's release."""
    credential = UserCredential(
        user_id=user,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=label,
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="codex",
    )
    session.add(credential)
    await session.commit()
    await _listed_codex(
        session,
        str(credential.credential_id),
        version="0.155.0",
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )
    return str(credential.credential_id)


@pytest.mark.parametrize(
    ("route_model", "upstream_model", "round_model", "expected"),
    [
        # A platform OpenRouter run, as `job_gateway_routes` stores it.
        (
            "openrouter/openai/gpt-5.4-mini",
            None,
            "gpt-5.4-mini",
            ["openai/gpt-5.4-mini"],
        ),
        # An own-key run keeps its provider-qualified id.
        (
            "deepseek/deepseek-flash",
            "deepseek-flash",
            "deepseek-flash",
            ["deepseek/deepseek-flash"],
        ),
        # A route that served another model names no target, so the round is refused.
        ("openrouter/openai/gpt-5.4-mini", None, "gpt-4.1", []),
    ],
)
def test_a_gateway_runs_target_is_its_routes_model_as_the_launcher_states_it(
    route_model, upstream_model, round_model, expected
) -> None:
    """The replayed target comes from the gateway route, not the wrapped Harbor name."""
    from ge_api.db.tables import JobGatewayRoute
    from ge_api.services.round_completion import _gateway_targets

    job = JobSubmission(
        harbor_job_config={
            "agents": [{"name": "codex", "model_name": f"openai/{route_model}"}]
        },
        gateway_route=JobGatewayRoute(model=route_model, upstream_model=upstream_model),
    )

    targets = _gateway_targets(job, "codex", round_model)

    assert targets is not None
    assert [target.provider_model_id for target in targets] == expected
    assert {target.harness for target in targets} <= {"codex"}


@pytest.mark.parametrize(
    ("route_model", "entry"),
    [
        # Since 2026-10-06 the route names the model and the alias is its entry.
        ("self-hosted/unsloth/Qwen3.8-Flash-Next-GGUF", "sh-a08ef901-unsloth-qwen3.8"),
        # A route admitted earlier names the alias as its model and no entry.
        ("sh-a08ef901-unsloth-qwen3.8", None),
    ],
    ids=("named", "alias-model"),
)
def test_a_self_hosted_runs_target_is_the_alias_the_launcher_picks_it_by(
    route_model: str, entry: str | None
) -> None:
    from ge_api.db.tables import JobGatewayRoute
    from ge_api.services.round_completion import _gateway_targets

    job = JobSubmission(
        harbor_job_config={
            "agents": [{"name": "opencode", "model_name": f"openai/{route_model}"}]
        },
        gateway_route=JobGatewayRoute(model=route_model, deployment_alias=entry),
    )
    # The round's model is the name the configuration records, or the alias itself.
    round_model = route_model.removeprefix("self-hosted/")

    targets = _gateway_targets(job, "opencode", round_model)

    assert targets is not None
    assert [target.provider_model_id for target in targets] == [
        "sh-a08ef901-unsloth-qwen3.8"
    ]


def test_a_run_off_the_gateway_names_no_gateway_target() -> None:
    """A run without a gateway route keeps the existing replay of its own entries."""
    from ge_api.services.round_completion import _gateway_targets

    job = JobSubmission(harbor_job_config={"agents": [{"name": "codex"}]})

    assert _gateway_targets(job, "codex", "gpt-5.4-mini") is None


@pytest.fixture
async def stored_bundle(session, users, bundle_storage, tmp_path) -> str:
    """The archive digest of one really stored single-step task bundle."""
    contributor = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    result = await ingest_bundle(
        session, bundle_storage, contributor, write_bundle(tmp_path / "bundle")
    )
    assert result.task.archive_digest is not None
    return result.task.archive_digest
