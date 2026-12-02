"""The leaderboard completion route: finish a round with its exact launch."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _children,
    _listed_codex,
    _oauth_credential,
    _RetryGatewayLifecycle,
    _versioned_codex_launch,
)

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    Job,
    JobCredential,
    JobProviderPhase,
    JobSubmission,
    Task,
    Trial,
    TrialReward,
    UserCredential,
)
from ge_api.db.tables.harness_releases import HarnessReleaseRow
from ge_api.services.bundles import ingest_bundle
from ge_api.services.run_groups import execution_snapshot
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_api.testing import as_user, write_bundle
from ge_core.harbor.pin import running_harbor_commit
from ge_core.harbor.provider_support import compaction_setting_for
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
    subscription_max_concurrency_default,
)
from ge_core.models.market import CredentialSource
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OTHER = "dev-reviewer"


@pytest.fixture
def visitors_app(api_app):
    """No default fixture user, so a request without a credential is a visitor."""
    from dataclasses import replace

    from ge_core.adapters.dev_identity import DevHeaderIdentity
    from ge_core.config import IdentitySettings

    api_app.state.services = replace(
        api_app.state.services,
        identity=DevHeaderIdentity(IdentitySettings(dev_default_user_id=None)),
    )


ROUND_DIGEST = "sha256:" + "5" * 64


async def _round_source(
    client,
    session,
    fake_catalogs,
    *,
    count: int = 2,
    credential_id: str | None = None,
    effort: str | None = "high",
) -> tuple[UUID, list, object]:
    """A two-task codex launch pinned to 0.155.0 whose first task scored, so the
    round misses one task while the newest cataloged release is 0.156.1."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=count
    )
    created = await client.post(
        "/run-groups",
        json=request(
            "round-source",
            run={
                "harness_versions": {"codex": "0.155.0"},
                "agent_options": {"reasoning_effort": effort} if effort else {},
                **({"credential_id": credential_id} if credential_id else {}),
            },
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    children = await _children(session, created)
    source = children[0]
    await _score(session, source, harness_version="0.155.0", effort=effort)
    return UUID(request("unused")["dataset_id"]), children, request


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
    from ge_api.db.tables import Task

    task = await session.get(Task, task_id)
    assert task is not None
    return task.digest


async def _own_api_key(client, session, user: str) -> str:
    """A second contributor's own OpenAI API key, the round's credential route,
    with the codex models the main VM listed for it at each cataloged release."""
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": f"{user.replace('-', '_')}_key",
            "secret": "sk-proj-" + "R0undC0mp" * 6,
        },
        headers=as_user(user),
    )
    assert created.status_code == 201, created.text
    for version in ("0.156.1", "0.155.0", "0.154.0"):
        await _listed_codex(
            session,
            created.json()["credential_id"],
            version=version,
            slugs=[
                ("gpt-5.4-mini", ["low", "medium", "high", "xhigh"]),
                ("gpt-5.5", ["low", "medium", "high", "xhigh"]),
            ],
        )
    return created.json()["credential_id"]


def _completion_url(dataset_id: UUID, digest: str = ROUND_DIGEST) -> str:
    """The completion route URL for a dataset and round digest."""
    return f"/datasets/{dataset_id}/leaderboard/completion?config_digest={digest}"










async def _default_round_source(client, session, fake_catalogs) -> tuple[UUID, list]:
    """A round recorded at the CLI's default, as launches made one before #1686: the
    source job's agent sent no level and its trial stored `provider_default`."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=2
    )
    created = await client.post(
        "/run-groups",
        json=request(
            "default-round-source",
            run={
                "harness_versions": {"codex": "0.155.0"},
                "agent_options": {"reasoning_effort": "high"},
            },
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    children = await _children(session, created)
    source = children[0]
    config = dict(source.harbor_job_config)
    config["agents"] = [
        {
            **entry,
            "kwargs": {
                name: value
                for name, value in (entry.get("kwargs") or {}).items()
                if name != "reasoning_effort"
            },
        }
        for entry in config["agents"]
    ]
    source.harbor_job_config = config
    await _score(session, source, harness_version="0.155.0", effort=None)
    return UUID(request("unused")["dataset_id"]), children






LONG_HORIZON = (
    "\n[agent]\ntimeout_sec = 72000.0\n"
    '\n[environment.env]\nTASK_BUDGET_SECS = "72000"\n'
    "\n[metadata.ge]\ncontinue_until_budget = true\n"
)


async def _long_horizon(session, bundle_storage, tmp_path, task_id: UUID) -> None:
    """Give the task a stored bundle whose task.toml allows its agent 20 hours, so
    codex continues on it by the task's own default."""
    await _declares(session, bundle_storage, tmp_path, task_id, LONG_HORIZON)


async def _declares(
    session, bundle_storage, tmp_path, task_id: UUID, declared: str
) -> None:
    """Give the task a stored bundle whose task.toml ends with `declared`."""
    bundle = write_bundle(tmp_path / "declared")
    toml = bundle / "task.toml"
    toml.write_text(toml.read_text() + declared)
    contributor = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    stored = (await ingest_bundle(session, bundle_storage, contributor, bundle)).task
    task = await session.get(Task, task_id)
    task.archive_digest = stored.archive_digest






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


























async def _newest_source_ran_on_ec2(session, children) -> None:
    """Score a second source for the round and make it the newest, on `ec2`."""
    await _score(session, children[1], harness_version="0.155.0")
    children[1].environment = "ec2"
    await session.execute(
        sa.update(Trial)
        .where(Trial.job_id == children[1].job_id)
        .values(finished_at=datetime(2026, 10, 3, tzinfo=UTC))
    )
    await session.commit()




async def _newest_source_on(
    session, job, route: CredentialSource, credential: UserCredential | None
) -> None:
    """Score `job` as the round's newest source on `route`, bound to `credential`, or
    platform-paid with no agent credential at all."""
    await _score(session, job, harness_version="0.155.0", credential_source=route)
    await session.execute(
        sa.update(Trial)
        .where(Trial.job_id == job.job_id)
        .values(finished_at=datetime(2026, 10, 3, tzinfo=UTC))
    )
    agent_row = (
        JobCredential.job_id == job.job_id,
        JobCredential.role == CredentialRole.AGENT,
    )
    changed = await session.execute(
        sa.delete(JobCredential).where(*agent_row)
        if credential is None
        else sa.update(JobCredential)
        .where(*agent_row)
        .values(credential_id=credential.credential_id)
    )
    assert changed.rowcount == 1
    await session.commit()




















def _other_credential(**overrides: object) -> UserCredential:
    """A credential row for OTHER; overrides make it revoked, expired or other-kind."""
    values: dict[str, object] = {
        "user_id": OTHER,
        "provider": CredentialProvider.OPENAI,
        "kind": CredentialKind.API_KEY,
        "label": f"other_{uuid4().hex[:6]}",
        "secret_ref": f"test:{uuid4().hex}",
        "fingerprint": uuid4().hex,
        "hint": "sk-",
    }
    return UserCredential(**{**values, **overrides})














def _gateway_proven_codex(api_app) -> None:
    """Give the app a platform gateway and a registry whose codex row is proven on
    it for `openai/gpt-5.4-mini`, as a deployment with the gateway configured has."""
    from dataclasses import replace

    from ge_api.deps import get_harness_registry
    from ge_core.harbor.harness_registry import HarnessRegistryRow, HarnessRegistryView
    from ge_core.harbor.provider_support import (
        PINNED_HARNESS_PROVIDER_SUPPORT,
        installed_source_sha256,
    )

    rows = tuple(
        HarnessRegistryRow(
            name=support.harness,
            classification=support.routing_class,
            routing_mechanism=support.routing_mechanism,
            accepted_providers=tuple(sorted(support.accepted_providers)),
            model_name_separator=support.model_name_separator,
            credential_channel=support.key_resolution,
            source_sha256=installed_source_sha256(support.harness),
            gateway_protocol=support.gateway_protocol,
            gateway_blocker=support.gateway_blocker,
            gateway_smoke_proven=support.harness == "codex",
            gateway_smoke_model=(
                "openrouter/openai/gpt-5.4-mini" if support.harness == "codex" else None
            ),
        )
        for support in PINNED_HARNESS_PROVIDER_SUPPORT.values()
    )
    view = HarnessRegistryView(
        rows=rows, freshness="fresh", generated_at=datetime.now(UTC)
    )

    async def registry() -> HarnessRegistryView:
        """The proven registry view this test pins."""
        return view

    api_app.dependency_overrides[get_harness_registry] = registry
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=_RetryGatewayLifecycle()
    )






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


_LARGER_JUDGE = [
    ("judge", "REWARDKIT_JUDGE=claude-code"),
    ("judge", "REWARDKIT_MODEL=claude-haiku-4-5-20251001"),
]












@pytest.fixture
async def stored_bundle(session, users, bundle_storage, tmp_path) -> str:
    """The archive digest of one really stored single-step task bundle."""
    contributor = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    result = await ingest_bundle(
        session, bundle_storage, contributor, write_bundle(tmp_path / "bundle")
    )
    assert result.task.archive_digest is not None
    return result.task.archive_digest


async def _ungraded_trial(
    session,
    ungraded: JobSubmission,
    *,
    task_digest: str,
    archive: str,
    agent_payload: dict[str, object] | None = None,
) -> Trial:
    """The caller's trial whose agent finished but whose grading failed; its task
    keeps the stored bundle *archive*, whose task.toml decides regrade eligibility."""
    ungraded.status = RunStatus.FAILED
    task = await session.get(Task, ungraded.task_id)
    task.archive_digest = archive
    ungraded.output_dir = f"/data/runs/docker/{ungraded.job_id}/jobs/{ungraded.job_id}"
    # The worker shipped the run folder and recorded its tree (457); planning reads
    # only that row, so a stand-in manifest digest is the production shape.
    session.add(
        JobProviderPhase(
            job_id=ungraded.job_id,
            phase=LOCAL_SHIP_PHASE,
            provider="docker",
            external_job_name=str(ungraded.job_id),
            output_digest="sha256:" + "c" * 64,
        )
    )
    session.add(
        Job(
            job_id=ungraded.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    await session.flush()
    finished = datetime(2026, 10, 8, tzinfo=UTC)
    trial = Trial(
        trial_id=uuid4(),
        job_id=ungraded.job_id,
        trial_name=f"trial-{ungraded.job_id}",
        finished_at=finished,
        started_at=finished - timedelta(minutes=4),
        task_id=ungraded.task_id,
        task_name="task-1",
        task_digest=task_digest,
        agent_name="codex",
        model_name="gpt-5.4-mini",
        model_provider="openai",
        exception_type="RewardFileNotFoundError",
        artifacts_digest="sha256:" + "b" * 64,
        evaluation_config={"judge": {"backend": "claude-code"}},
        evaluation_config_digest=ROUND_DIGEST,
        submitted_by=ungraded.submitted_by,
        credential_source=CredentialSource.BYO_API_KEY,
        harbor_payload={
            "_ge_evidence_authority": "batch_attested",
            **(agent_payload or {"agent_result": {"n_input_tokens": 1200}}),
        },
    )
    session.add(trial)
    await session.commit()
    return trial










async def _two_step_archive(session, bundle_storage, tmp_path, mode: str) -> str:
    """A stored task with `security` and `validator` steps whose verifiers run in
    *mode*, the shape of the code-review team tasks."""
    root = write_bundle(tmp_path / f"{mode}-bundle")
    steps = "".join(
        f'\n[[steps]]\nname = "{name}"\n[steps.verifier]\nenvironment_mode = "{mode}"\n'
        for name in ("security", "validator")
    )
    (root / "task.toml").write_text((root / "task.toml").read_text() + steps)
    contributor = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    task = (await ingest_bundle(session, bundle_storage, contributor, root)).task
    assert task.archive_digest is not None
    return task.archive_digest


_STEPS_RECORDED = {
    "agent_result": None,
    "step_results": [
        {"step_name": "security", "agent_result": {"n_input_tokens": 600}},
        {"step_name": "validator", "agent_result": {"n_input_tokens": 600}},
    ],
}
















async def _store_captured_version(session, source: JobSubmission) -> None:
    """Rewrite the scored trial's stored harness version as Harbor once captured it."""
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == source.job_id))
    assert trial is not None
    trial.evaluation_config = {
        **trial.evaluation_config,
        "harness_version": "WARNING: update\ncodex-cli 0.155.0",
    }
    await session.commit()










async def _held_by_campaign(
    session,
    dataset_id: UUID,
    task_id: UUID,
    *,
    digest: str | None = ROUND_DIGEST,
    status: str = "open",
    state: str = "claimed",
    model: str = "gpt-5.4-mini",
    effort: str | None = "high",
    provider: str = "openai",
    custom_benchmark_id: UUID | None = None,
) -> UUID:
    """A campaign on this benchmark, or on *custom_benchmark_id*, holding `task_id`."""
    campaign = Campaign(
        dataset_id=None if custom_benchmark_id else dataset_id,
        custom_benchmark_id=custom_benchmark_id,
        started_by=USER,
        status=status,
        setup={},
        harness="codex",
        harness_version="0.155.0",
        provider=provider,
        model=model,
        reasoning_effort=effort,
        task_total=2,
        config_digest=digest,
    )
    session.add(campaign)
    await session.flush()
    session.add(
        CampaignTask(
            campaign_id=campaign.campaign_id,
            task_id=task_id,
            ordinal=1,
            task_name="task-1",
            state=state,
            **(
                {}
                if state == "open"
                else {
                    "contributor_user_id": USER,
                    "contributor_ref": "ref",
                    "contributor_label": "Contributor",
                }
            ),
        )
    )
    await session.commit()
    return campaign.campaign_id
















