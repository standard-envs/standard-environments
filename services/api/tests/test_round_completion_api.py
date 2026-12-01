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


async def test_completion_replays_the_round_launch_on_the_callers_own_credential(
    client, session, users, fake_catalogs
) -> None:
    """Another contributor's completion runs the missing task with the source
    launch's exact snapshot, the round's version pinned, on their own key."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    own_key = await _own_api_key(client, session, OTHER)

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["progress"]["configuration"]["digest"] == ROUND_DIGEST
    [request] = body["requests"]
    assert request["selection"]["task_ids"] == [str(children[1].task_id)]
    assert request["run"]["harness_versions"] == {"codex": "0.155.0"}
    assert request["run"]["credential_id"] == own_key

    launched = await client.post("/run-groups", json=request, headers=as_user(OTHER))

    assert launched.status_code == 202, launched.text
    [child] = await _children(session, launched)
    source_snapshot = execution_snapshot(children[0])
    child_snapshot = execution_snapshot(child)
    assert child_snapshot.targets == source_snapshot.targets
    assert child_snapshot.agent_kwargs == source_snapshot.agent_kwargs
    assert child_snapshot.env == source_snapshot.env
    assert child_snapshot.gateway == source_snapshot.gateway
    assert child_snapshot.environment == source_snapshot.environment
    assert child_snapshot.harness_versions == (("codex", "0.155.0"),)
    assert {str(cred) for _, cred in child_snapshot.credentials} == {own_key}


async def test_completion_launches_only_the_rounds_own_model_from_a_matrix_job(
    client, session, users, fake_catalogs
) -> None:
    """A source job that fanned out two models replays only the round's model."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    launcher = await session.scalar(
        sa.select(UserCredential.credential_id).where(UserCredential.user_id == USER)
    )
    await _listed_codex(
        session,
        str(launcher),
        version="0.155.0",
        slugs=["gpt-5.4-mini", "gpt-5.5"],
    )
    created = await client.post(
        "/run-groups",
        json=request(
            "matrix-source",
            run={
                "models": ["openai/gpt-5.4-mini", "openai/gpt-5.5"],
                "agent_options": {},
                "harness_versions": {"codex": "0.155.0"},
            },
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    children = await _children(session, created)
    assert len(children[0].harbor_job_config["agents"]) == 2
    await _score(session, children[0], harness_version="0.155.0")
    await _own_api_key(client, session, OTHER)

    preview = await client.get(
        _completion_url(UUID(request("unused")["dataset_id"])), headers=as_user(OTHER)
    )

    assert preview.status_code == 200, preview.text
    run = preview.json()["requests"][0]["run"]
    assert run["agents"] == ["codex"]
    assert run["models"] == ["openai/gpt-5.4-mini"]


async def test_completion_is_idempotent_for_one_round_and_task_set(
    client, session, users, fake_catalogs
) -> None:
    """Two clicks on one round post the same request, which replays one group."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    first = (
        await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    ).json()
    second = (
        await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    ).json()
    assert first["requests"] == second["requests"]

    one = await client.post(
        "/run-groups", json=first["requests"][0], headers=as_user(OTHER)
    )
    two = await client.post(
        "/run-groups", json=second["requests"][0], headers=as_user(OTHER)
    )

    assert one.status_code == 202, one.text
    assert two.json()["group_id"] == one.json()["group_id"]


async def test_completion_refuses_a_caller_without_the_rounds_credential_route(
    client, session, users, fake_catalogs
) -> None:
    """No guessing at a credential: the refusal names the route to add."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)

    refused = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert refused.status_code == 409
    assert (
        "your own openai API key or subscription credential"
        in (refused.json()["detail"])
    )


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


async def test_a_default_effort_round_completes_with_no_level(
    client, session, users, fake_catalogs
) -> None:
    """A round recorded at the CLI's default is filled the way it ran: the plan sends no
    level and says so, and the launch admits it, so its trials land in that round."""
    dataset_id, _ = await _default_round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["run"]["keeps_default_effort"] is True
    assert "reasoning_effort" not in request["run"]["agent_options"]
    launched = await client.post("/run-groups", json=request, headers=as_user(OTHER))
    assert launched.status_code == 202, launched.text
    [child] = await _children(session, launched)
    assert "reasoning_effort" not in dict(execution_snapshot(child).agent_kwargs)


async def test_a_round_with_a_level_is_not_planned_as_a_default(
    client, session, users, fake_catalogs
) -> None:
    """Only a default round keeps the default; a round run at a level replays it."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    run = preview.json()["requests"][0]["run"]
    assert run["keeps_default_effort"] is False
    assert run["agent_options"]["reasoning_effort"] == "high"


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


@pytest.mark.parametrize(
    ("row_continued", "task_continues"),
    [(False, False), (False, True), (True, True), (True, False)],
    ids=(
        "plain-trial-short-task",
        "plain-trial-long-task",
        "continued-trial-long-task",
        "continued-trial-short-task",
    ),
)
async def test_an_exact_rounds_plan_offers_every_missing_task_of_the_setup(
    client,
    session,
    users,
    fake_catalogs,
    bundle_storage,
    tmp_path,
    row_continued: bool,
    task_continues: bool,
) -> None:
    """One setup is one row whether its tasks continue (2026-11-12), so the plan names
    no continuation and offers the missing task whatever its own task.toml says."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    if row_continued:
        scored_job = children[0].job_id
        trial = await session.scalar(sa.select(Trial).where(Trial.job_id == scored_job))
        trial.evaluation_config = {
            **trial.evaluation_config,
            "agent_options": {
                **trial.evaluation_config["agent_options"],
                "continue_until_budget": True,
            },
        }
    if task_continues:
        await _long_horizon(session, bundle_storage, tmp_path, children[1].task_id)
    await session.commit()

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [str(children[1].task_id)]
    assert "continue_until_budget" not in request["run"]
    assert "continue_until_budget" not in request["run"]["agent_options"]


async def test_an_exact_rounds_plan_reads_no_task_bundle(
    client, session, users, fake_catalogs, bundle_storage, tmp_path
) -> None:
    """The plan costs what it returns: it opens no task.toml, so a missing task whose
    setting is no boolean still plans, and its launch is what refuses it."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    declared = '\n[metadata.ge]\ncontinue_until_budget = "yes"\n'
    missing = children[1].task_id
    await _declares(session, bundle_storage, tmp_path, missing, declared)
    await session.commit()

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [str(missing)]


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


async def test_completion_runs_on_a_sign_in_when_the_round_ran_on_an_api_key(
    client, session, users, fake_catalogs
) -> None:
    """The credential route is not the round's identity, so a caller holding only a
    sign-in of the round's provider completes an API-key round on it."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    sign_in = await _own_sign_in(session, OTHER, label="other_sign_in")

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    assert preview.json()["requests"][0]["run"]["credential_id"] == sign_in


async def test_completion_plans_with_an_idle_expired_codex_sign_in(
    client, session, users, fake_catalogs
) -> None:
    """An expired refreshable access token does not hide the caller's sign-in."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    sign_in = await _own_sign_in(session, OTHER, label="idle_sign_in")
    credential = await session.get(UserCredential, UUID(sign_in))
    credential.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    assert preview.json()["requests"][0]["run"]["credential_id"] == sign_in


async def test_a_picked_agent_credential_is_planned_among_the_offered_ones(
    client, session, users, fake_catalogs
) -> None:
    """The plan offers every live key and sign-in of the round's provider, runs on the
    picked one with its cap; with no pick it keeps the source's kind."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    own_key = await _own_api_key(client, session, OTHER)
    sign_in = await _own_sign_in(session, OTHER, label="other_sign_in")

    unpicked = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    picked = await client.get(
        f"{_completion_url(dataset_id)}&agent_credential_id={sign_in}",
        headers=as_user(OTHER),
    )

    assert unpicked.status_code == 200, unpicked.text
    assert unpicked.json()["requests"][0]["run"]["credential_id"] == own_key
    assert picked.status_code == 200, picked.text
    body = picked.json()
    assert body["requests"][0]["run"]["credential_id"] == sign_in
    assert body["requests"][0]["run"]["max_concurrency"] == (
        subscription_max_concurrency_default(
            CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION
        )
    )
    assert [
        (choice["credential_id"], choice["kind"])
        for choice in body["agent_credentials"]
    ] == [(own_key, "api_key"), (sign_in, "oauth_subscription")]


async def test_a_picked_agent_credential_must_be_the_callers_and_the_rounds_provider(
    client, session, users, fake_catalogs
) -> None:
    """Another user's credential, or one of another provider, is refused with why."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    someone_elses = await _own_sign_in(session, USER, label="user_sign_in")
    anthropic = UserCredential(
        user_id=OTHER,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="other_anthropic",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="sk-ant",
    )
    session.add(anthropic)
    await session.commit()

    for chosen in (someone_elses, str(anthropic.credential_id)):
        refused = await client.get(
            f"{_completion_url(dataset_id)}&agent_credential_id={chosen}",
            headers=as_user(OTHER),
        )
        assert refused.status_code == 409, refused.text
        assert "not one of your live openai" in refused.json()["detail"]


async def test_completion_refuses_a_version_that_can_no_longer_launch(
    client, session, users, fake_catalogs
) -> None:
    """A round on a release the catalog no longer offers is refused with why."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    await session.execute(
        sa.delete(HarnessReleaseRow).where(
            HarnessReleaseRow.harness == "codex", HarnessReleaseRow.version == "0.155.0"
        )
    )
    await session.commit()

    refused = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert refused.status_code == 409
    assert "codex 0.155.0 can no longer be launched" in refused.json()["detail"]


async def test_completion_finds_a_round_with_arguments_by_its_published_digest(
    client, session, users, fake_catalogs
) -> None:
    """A round whose arguments are published as a fingerprint is offered under a
    digest over that, and completion still replays the job that produced it."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == children[0].job_id)
    )
    trial.evaluation_config = {
        **trial.evaluation_config,
        "model_load_settings": {"llama_extra_args": ["--api-key", "sk-SECRET-1"]},
    }
    await session.commit()
    board = await client.get(
        f"/datasets/{dataset_id}/leaderboard", headers=as_user(OTHER)
    )
    published = board.json()["nearest_incomplete_round"]["configuration"]["digest"]
    assert published != ROUND_DIGEST

    preview = await client.get(
        _completion_url(dataset_id, published), headers=as_user(OTHER)
    )

    assert preview.status_code == 200, preview.text
    assert "sk-SECRET-1" not in preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [str(children[1].task_id)]
    # The stored digest names no round any more.
    refused = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    assert refused.status_code == 409


@pytest.mark.parametrize("field", [{"round_pool": "community"}, {"round_number": 1}])
async def test_completion_refuses_a_partial_round_key(
    client, session, users, fake_catalogs, field: dict
) -> None:
    """Either key field by itself must not fall back to selecting by digest."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)

    refused = await client.get(
        f"/datasets/{dataset_id}/leaderboard/completion",
        params={"config_digest": ROUND_DIGEST, **field},
        headers=as_user(OTHER),
    )

    assert refused.status_code == 422, refused.text
    assert (
        refused.json()["detail"]
        == "round_pool and round_number must be supplied together"
    )


async def test_completion_refuses_when_the_round_moved(
    client, session, users, fake_catalogs
) -> None:
    """A stale digest from an old page is refused instead of launching a neighbour."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)

    refused = await client.get(
        _completion_url(dataset_id, "sha256:" + "6" * 64), headers=as_user(OTHER)
    )

    assert refused.status_code == 409
    assert "changed since this page loaded" in refused.json()["detail"]


async def test_completion_reads_a_long_digest_as_naming_no_round(
    client, session, users, fake_catalogs
) -> None:
    """A digest past 128 characters names no round and is refused as a moved one,
    not by a length limit with no incident behind it (Code rule 12)."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)

    refused = await client.get(
        _completion_url(dataset_id, "d" * 129), headers=as_user(OTHER)
    )

    assert refused.status_code == 409, refused.text
    assert "changed since this page loaded" in refused.json()["detail"]


async def test_completion_refuses_when_versions_cannot_be_pinned(
    client, session, users, fake_catalogs
) -> None:
    """Without the version picker a launch cannot match the round's CLI version."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    app = client._transport.app  # type: ignore[attr-defined]
    from dataclasses import replace

    app.state.services = replace(
        app.state.services,
        settings=app.state.services.settings.model_copy(
            update={"harness_versions_enabled": False}
        ),
    )

    refused = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert refused.status_code == 409
    assert "cannot pin a CLI version" in refused.json()["detail"]


async def test_completion_refuses_a_round_whose_source_cannot_be_replayed(
    client, session, users, fake_catalogs
) -> None:
    """A round whose source job cannot be replayed has no launch to copy."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    children[0].harbor_job_config = {**children[0].harbor_job_config, "agents": []}
    await session.commit()

    refused = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert refused.status_code == 409
    assert "no run of this round is one you may replay" in refused.json()["detail"]


async def test_completion_refuses_a_round_only_a_retired_lane_produced(
    client, session, users, fake_catalogs
) -> None:
    """A round whose only source ran on the retired `ec2` lane is refused naming the
    lane; replaying it used to fail as an unknown execution lane."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    children[0].environment = "ec2"
    await session.commit()

    refused = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "a run you can see is on a retired lane (ec2), and no run of this round"
        " is one you may replay, so there is no launch to replay"
    )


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


async def test_completion_replays_an_older_source_when_the_newest_ran_on_a_retired_lane(
    client, session, users, fake_catalogs
) -> None:
    """Review finding: the newest source ran on `ec2`, so the round completes from
    the older source on a live lane instead of refusing or replaying `ec2`."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    await _own_api_key(client, session, OTHER)
    await _newest_source_ran_on_ec2(session, children)

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [str(children[2].task_id)]
    assert request["run"]["sandbox"]["provider"] == children[0].environment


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


@pytest.mark.parametrize(
    "newest_route",
    [CredentialSource.BYO_OAUTH, CredentialSource.OWNER_KEYS],
    ids=["sign-in", "platform"],
)
async def test_completion_replays_the_source_on_a_route_the_caller_holds(
    client, session, users, fake_catalogs, newest_route
) -> None:
    """A round can hold several routes: a caller with only a key completes it on that
    key from the key's source, though a sign-in's or a platform-paid source is newer."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    own_key = await _own_api_key(client, session, OTHER)
    sign_in = _oauth_credential(label="the_contributor_s_sign_in")
    session.add(sign_in)
    await session.flush()
    await _newest_source_on(
        session,
        children[1],
        newest_route,
        sign_in if newest_route is CredentialSource.BYO_OAUTH else None,
    )
    missing = str(children[2].task_id)
    session.expire_all()  # the children's loaded `credentials` predate the binding

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [missing]
    assert request["run"]["credential_id"] == own_key


async def test_a_sign_in_completes_from_the_key_source_ahead_of_a_platform_one(
    client, session, users, fake_catalogs
) -> None:
    """A caller with only a sign-in funds the round's API-key source, which its CLI
    takes either kind for, ahead of a newer platform-paid source."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    sign_in = await _own_sign_in(session, OTHER, label="other_sign_in")
    await _newest_source_on(session, children[1], CredentialSource.OWNER_KEYS, None)
    missing = str(children[2].task_id)
    session.expire_all()  # the children's loaded `credentials` predate the binding

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [missing]
    assert request["run"]["credential_id"] == sign_in


async def test_completion_funds_an_own_key_gateway_round_with_the_callers_key(
    client, session, users, fake_catalogs
) -> None:
    """An own-key gateway run names its key on the route, not as a job credential, so
    the caller's matching key funds the replay, ahead of a newer platform source."""
    from ge_api.db.tables import JobGatewayRoute

    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    source, newer, missing = children
    await _newest_source_on(session, newer, CredentialSource.OWNER_KEYS, None)
    keys = [
        UserCredential(
            user_id=owner,
            provider=CredentialProvider.CHEAPERINFERENCE,
            kind=CredentialKind.API_KEY,
            label=f"{owner} key",
            secret_ref=f"test:{uuid4().hex}",
            fingerprint=uuid4().hex,
            hint="sk-c",
        )
        for owner in (USER, OTHER)
    ]
    session.add_all(keys)
    await session.flush()
    await session.execute(
        sa.delete(JobCredential).where(
            JobCredential.job_id == source.job_id,
            JobCredential.role == CredentialRole.AGENT,
        )
    )
    session.add(
        JobGatewayRoute(
            job_id=source.job_id,
            gateway_id="https://gateway.test",
            key_alias=f"ge-job-{source.job_id}",
            model="openai/gpt-5.4-mini",
            token_id=f"gateway-token-{source.job_id}",
            secret_ref=f"secret://gateway/{source.job_id}",
            funding_route="byo_api_key",
            credential_id=keys[0].credential_id,
            provider=CredentialProvider.CHEAPERINFERENCE,
            upstream_model="openai/gpt-5.4-mini",
            deployment_alias=f"ge-byok-{source.job_id}",
            input_cost_per_token=0.000000085,
            output_cost_per_token=0.00000034,
            catalog_endpoint="https://api.cheaperinference.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
        )
    )
    missing_task = str(missing.task_id)
    own_key = str(keys[1].credential_id)
    await session.commit()
    session.expire_all()

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [missing_task]
    assert request["run"]["credential_id"] == own_key
    assert request["run"]["gateway"] == "litellm"


async def test_a_native_key_gateway_round_takes_only_an_api_key(
    client, session, users, fake_catalogs
) -> None:
    """A run on an own-key gateway route replays on the gateway, which takes an API key,
    so a caller's sign-in of the same provider neither funds it nor is offered."""
    from ge_api.db.tables import JobGatewayRoute

    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    source = children[0]
    key = UserCredential(
        user_id=USER,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="user gateway key",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="sk-",
    )
    session.add(key)
    await session.flush()
    await session.execute(
        sa.delete(JobCredential).where(
            JobCredential.job_id == source.job_id,
            JobCredential.role == CredentialRole.AGENT,
        )
    )
    session.add(
        JobGatewayRoute(
            job_id=source.job_id,
            gateway_id="https://gateway.test",
            key_alias=f"ge-job-{source.job_id}",
            model="openai/gpt-5.4-mini",
            token_id=f"gateway-token-{source.job_id}",
            secret_ref=f"secret://gateway/{source.job_id}",
            funding_route="byo_api_key",
            credential_id=key.credential_id,
            provider=CredentialProvider.OPENAI,
            upstream_model="gpt-5.4-mini",
            deployment_alias=f"ge-byok-{source.job_id}",
            input_cost_per_token=0.00000075,
            output_cost_per_token=0.0000045,
            catalog_endpoint="https://api.openai.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
        )
    )
    await session.commit()
    session.expire_all()
    await _own_sign_in(session, OTHER, label="other_sign_in")

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 409, preview.text
    assert "needs your own openai API key credential" in preview.json()["detail"]


async def test_sources_that_cannot_replay_never_hide_one_that_can(
    client, session, users, fake_catalogs
) -> None:
    """Review finding: however many newer sources on the caller's route cannot be
    replayed, an older source that can still completes the round."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=23
    )
    await _own_api_key(client, session, OTHER)
    source, *broken, missing = children
    missing_task = str(missing.task_id)
    source_job = source.job_id
    for job in broken:
        await _score(session, job, harness_version="0.155.0")
        job.harbor_job_config = {**job.harbor_job_config, "agents": []}
    broken_jobs = [job.job_id for job in broken]
    await session.execute(
        sa.update(Trial)
        .where(Trial.job_id.in_(broken_jobs))
        .values(finished_at=datetime(2026, 10, 3, tzinfo=UTC))
    )
    removed = await session.execute(
        sa.delete(JobCredential).where(
            JobCredential.job_id == source_job,
            JobCredential.role == CredentialRole.AGENT,
        )
    )
    assert removed.rowcount == 1
    await session.commit()

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [missing_task]


async def test_completion_names_no_retired_lane_when_another_source_cannot_replay(
    client, session, users, fake_catalogs
) -> None:
    """Review finding: one source on `ec2` and one that cannot be replayed is not
    "ran only on a retired lane"; the refusal stays the general one."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    await _own_api_key(client, session, OTHER)
    children[0].harbor_job_config = {**children[0].harbor_job_config, "agents": []}
    await _newest_source_ran_on_ec2(session, children)

    refused = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert refused.status_code == 409, refused.text
    assert "no run of this round is one you may replay" in refused.json()["detail"]


async def test_completion_requires_a_signed_in_caller(
    client, session, users, fake_catalogs, visitors_app
) -> None:
    """A visitor can read the leaderboard but cannot be handed a launch."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)

    refused = await client.get(_completion_url(dataset_id))

    assert refused.status_code == 401


async def test_completion_refuses_while_a_previous_completion_still_runs(
    client, session, users, fake_catalogs
) -> None:
    """A second completion while the first is in flight names it, launching nothing."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    first = (
        await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    ).json()
    launched = await client.post(
        "/run-groups", json=first["requests"][0], headers=as_user(OTHER)
    )
    assert launched.status_code == 202, launched.text

    again = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert again.status_code == 409
    assert launched.json()["group_id"] in again.json()["detail"]


async def test_completion_after_a_failed_completion_launches_a_fresh_group(
    client, session, users, fake_catalogs
) -> None:
    """A finished completion that left the task missing never replays as a launch."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    first = (
        await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    ).json()
    launched = await client.post(
        "/run-groups", json=first["requests"][0], headers=as_user(OTHER)
    )
    for child in await _children(session, launched):
        child.status = RunStatus.FAILED
    await session.commit()

    second = (
        await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    ).json()
    relaunched = await client.post(
        "/run-groups", json=second["requests"][0], headers=as_user(OTHER)
    )

    key = second["requests"][0]["idempotency_key"]
    assert key != first["requests"][0]["idempotency_key"]
    assert relaunched.status_code == 202, relaunched.text
    assert relaunched.json()["group_id"] != launched.json()["group_id"]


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


@pytest.mark.parametrize(
    "unusable",
    [
        {"revoked_at": datetime.now(UTC)},
        {"expires_at": datetime.now(UTC) - timedelta(days=1)},
        {"provider": CredentialProvider.ANTHROPIC},
    ],
    ids=["revoked", "expired", "other-provider"],
)
async def test_completion_refuses_a_credential_that_does_not_match_the_route(
    client, session, users, fake_catalogs, unusable
) -> None:
    """Only a live credential of the source's provider, in a kind its CLI takes, is
    ever bound; a sign-in for an API-key round is one (see the sign-in test)."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    session.add(_other_credential(**unusable))
    await session.commit()

    refused = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert refused.status_code == 409
    assert (
        "your own openai API key or subscription credential"
        in (refused.json()["detail"])
    )


async def test_completion_prefers_the_callers_default_matching_credential(
    client, session, users, fake_catalogs
) -> None:
    """Of two live matching keys, the caller's default is the one bound."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    plain, default = _other_credential(), _other_credential(is_default=True)
    session.add_all([plain, default])
    await session.commit()

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    run = preview.json()["requests"][0]["run"]
    assert run["credential_id"] == str(default.credential_id)


async def test_completion_never_replans_a_task_an_earlier_completion_still_runs(
    client, session, users, fake_catalogs
) -> None:
    """Once one task fills, the remaining set differs, yet a task still running in
    the first completion is not launched again: the second click is refused."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    await _own_api_key(client, session, OTHER)
    plan = (
        await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    ).json()
    assert len(plan["requests"][0]["selection"]["task_ids"]) == 2
    launched = await client.post(
        "/run-groups", json=plan["requests"][0], headers=as_user(OTHER)
    )
    first, _still_running = await _children(session, launched)
    await _score(session, first, harness_version="0.155.0")

    again = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert again.status_code == 409, again.text
    assert launched.json()["group_id"] in again.json()["detail"]


async def test_completion_counts_a_running_retry_as_in_flight(
    client, session, users, fake_catalogs
) -> None:
    """A failed first attempt whose retry still runs is in flight, not finished."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    plan = (
        await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    ).json()
    launched = await client.post(
        "/run-groups", json=plan["requests"][0], headers=as_user(OTHER)
    )
    [initial] = await _children(session, launched)
    initial.status = RunStatus.FAILED
    initial.terminal_status = RunStatus.FAILED
    initial.failure_stage = "agent"
    initial.failure_reason = "model_execution"
    initial.failure_retryable = False
    await session.commit()
    retried = await client.post(
        f"/run-groups/{launched.json()['group_id']}/retry",
        json={
            "idempotency_key": "complete-round-retry",
            "reason_codes": ["platform_failure"],
            "max_replacements": 1,
        },
        headers=as_user(OTHER),
    )
    assert retried.status_code == 202, retried.text
    assert retried.json()["created_count"] == 1, retried.text

    again = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert again.status_code == 409, again.text
    assert launched.json()["group_id"] in again.json()["detail"]


async def test_completion_caps_a_subscription_round_at_the_launcher_default(
    client, session, users, fake_catalogs
) -> None:
    """A subscription round's plan carries the launcher's pre-filled cap, so one
    click does not fire every missing task at a shared account's rate limit."""
    subscription = _oauth_credential(label="codex_subscription", default=True)
    session.add(subscription)
    await session.commit()
    await _listed_codex(
        session,
        str(subscription.credential_id),
        # As the main VM lists: its baked CLI's version, read for the 0.155.0 pick.
        version="0.159.3",
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )
    dataset_id, _, _ = await _round_source(
        client, session, fake_catalogs, credential_id=str(subscription.credential_id)
    )
    session.add(_other_credential(kind=CredentialKind.OAUTH_SUBSCRIPTION))
    await session.commit()

    plan = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert plan.status_code == 200, plan.text
    [request] = plan.json()["requests"]
    assert request["run"]["max_concurrency"] == subscription_max_concurrency_default(
        CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION
    )


async def test_completion_leaves_an_api_key_round_uncapped(
    client, session, users, fake_catalogs
) -> None:
    """An API-key round keeps no default cap; the caller may still set one."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)

    plan = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert plan.status_code == 200, plan.text
    assert plan.json()["requests"][0]["run"]["max_concurrency"] is None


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


async def test_completion_replays_a_gateway_round_as_the_launcher_states_it(
    client, api_app, session, users, fake_catalogs
) -> None:
    """A platform-gateway round's plan names the model as the launch form does, so
    the server accepts its own plan."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    _gateway_proven_codex(api_app)
    created = await client.post(
        "/run-groups",
        json=request(
            "gateway-round-source",
            run={
                "agents": [],
                "models": None,
                "targets": [
                    {"harness": "codex", "provider_model_id": "openai/gpt-5.4-mini"}
                ],
                "gateway": "litellm",
                "agent_options": {},
                "harness_versions": {"codex": "0.155.0"},
            },
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    children = await _children(session, created)
    assert children[0].gateway_route.model == "openrouter/openai/gpt-5.4-mini"
    await _score(
        session,
        children[0],
        harness_version="0.155.0",
        credential_source=CredentialSource.OWNER_KEYS,
    )
    dataset_id = UUID(request("unused")["dataset_id"])

    plan = await client.get(_completion_url(dataset_id), headers=as_user(USER))

    assert plan.status_code == 200, plan.text
    [replay] = plan.json()["requests"]
    assert replay["run"]["targets"] == [
        {"harness": "codex", "provider_model_id": "openai/gpt-5.4-mini"}
    ]
    assert replay["run"]["agents"] == []
    assert replay["run"]["models"] is None
    assert replay["run"]["gateway"] == "litellm"
    launched = await client.post("/run-groups", json=replay, headers=as_user(USER))
    assert launched.status_code == 202, launched.text
    [child] = await _children(session, launched)
    assert child.gateway_route.model == children[0].gateway_route.model
    assert execution_snapshot(child).targets == execution_snapshot(children[0]).targets


@pytest.mark.parametrize(
    ("context_length", "applied", "expected"),
    [
        # A hosted round froze no window: nothing to say, and its digest stays.
        (None, False, {}),
        # A self-hosted round is replayed as its agent ran: off, or on (the default).
        (32768, False, {"codex": False}),
        (32768, True, {}),
    ],
)
async def test_completion_replays_compaction_as_the_rounds_run_applied_it(
    client, api_app, session, users, fake_catalogs, context_length, applied, expected
) -> None:
    """The route columns and the frozen setting are set as submit writes them for
    a self-hosted model; the rest of the route is the launch's own."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    _gateway_proven_codex(api_app)
    created = await client.post(
        "/run-groups",
        json=request(
            "compaction-round-source",
            run={
                "agents": [],
                "models": None,
                "targets": [
                    {"harness": "codex", "provider_model_id": "openai/gpt-5.4-mini"}
                ],
                "gateway": "litellm",
                "agent_options": {},
                "harness_versions": {"codex": "0.155.0"},
            },
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    children = await _children(session, created)
    children[0].gateway_route.model_context_length = context_length
    children[0].gateway_route.compaction = applied
    if applied:
        setting = compaction_setting_for("codex")
        assert setting is not None
        children[0].harbor_job_config = {
            **children[0].harbor_job_config,
            "gateway_compaction": {"codex": setting.as_mapping()},
        }
    await _score(
        session,
        children[0],
        harness_version="0.155.0",
        credential_source=CredentialSource.OWNER_KEYS,
    )
    dataset_id = UUID(request("unused")["dataset_id"])

    plan = await client.get(_completion_url(dataset_id), headers=as_user(USER))

    assert plan.status_code == 200, plan.text
    [replay] = plan.json()["requests"]
    assert replay["run"]["compaction"] == expected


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


async def test_a_chosen_judge_replaces_the_rounds_judge_and_keys_a_new_plan(
    client, session, users, fake_catalogs
) -> None:
    """2026-10-08: the judge is not the round's identity, so completion takes the
    judge the caller chose; the model stays the round's and the key is new."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    url = _completion_url(dataset_id)

    own = (await client.get(url, headers=as_user(OTHER))).json()
    chosen = await client.get(
        f"{url}&{urlencode(_LARGER_JUDGE)}", headers=as_user(OTHER)
    )

    assert chosen.status_code == 200, chosen.text
    [request] = chosen.json()["requests"]
    [plain] = own["requests"]
    assert request["run"]["env"] == {
        "REWARDKIT_JUDGE": "claude-code",
        "REWARDKIT_MODEL": "claude-haiku-4-5-20251001",
    }
    assert request["run"]["harness_versions"] == plain["run"]["harness_versions"]
    assert request["run"]["models"] == plain["run"]["models"]
    assert request["selection"] == plain["selection"]
    assert request["idempotency_key"] != plain["idempotency_key"]


async def test_a_chosen_subscription_judge_sets_the_subscription_cap(
    client, session, users, fake_catalogs
) -> None:
    """Codex on #784: the cap came from the source's judge credential, so swapping in
    a subscription judge planned every task at once against one account's limit."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    subscription = _other_credential(kind=CredentialKind.OAUTH_SUBSCRIPTION)
    session.add(subscription)
    await session.commit()
    url = _completion_url(dataset_id)

    kept = (await client.get(url, headers=as_user(OTHER))).json()
    query = urlencode(
        [*_LARGER_JUDGE, ("judge_credential_id", str(subscription.credential_id))]
    )
    chosen = await client.get(f"{url}&{query}", headers=as_user(OTHER))

    assert kept["requests"][0]["run"]["max_concurrency"] is None
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["requests"][0]["run"][
        "max_concurrency"
    ] == subscription_max_concurrency_default(
        CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION
    )


async def test_completion_refuses_a_judge_that_is_not_reviewed(
    client, session, users, fake_catalogs
) -> None:
    """A judge selector outside the reviewed registry is refused, never launched."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)

    response = await client.get(
        f"{_completion_url(dataset_id)}&{urlencode([('judge', 'REWARDKIT_JUDGE=x')])}",
        headers=as_user(OTHER),
    )

    assert response.status_code == 422, response.text
    assert "not a reviewed judge" in response.json()["detail"]


async def test_a_judge_route_the_caller_lacks_leaves_the_judge_open_to_change(
    client, session, users, fake_catalogs
) -> None:
    """Browser check 2026-10-08: the round's judge rode its contributor's own
    subscription, so the plan was refused before the caller could pick another."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    source_judge = _oauth_credential(label="the_contributor_s_judge")
    session.add(source_judge)
    await session.flush()
    session.add_all(
        JobCredential(
            job_id=child.job_id,
            role=CredentialRole.JUDGE,
            credential_id=source_judge.credential_id,
        )
        for child in children
    )
    await session.commit()
    session.expire_all()  # the children's loaded `credentials` predate the bindings
    url = _completion_url(dataset_id)

    kept = await client.get(url, headers=as_user(OTHER))
    chosen = await client.get(
        f"{url}&{urlencode(_LARGER_JUDGE)}", headers=as_user(OTHER)
    )

    assert kept.status_code == 409, kept.text
    detail = kept.json()["detail"]
    assert detail["judge_replaceable"] is True
    assert "credential for the judge" in detail["reason"]
    assert chosen.status_code == 200, chosen.text


async def test_completion_refuses_a_judge_credential_the_caller_does_not_own(
    client, session, users, fake_catalogs
) -> None:
    """A chosen judge credential must be the caller's own live one."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    foreign = _oauth_credential(label="someone_else_s")
    session.add(foreign)
    await session.flush()

    query = urlencode(
        [*_LARGER_JUDGE, ("judge_credential_id", str(foreign.credential_id))]
    )
    response = await client.get(
        f"{_completion_url(dataset_id)}&{query}", headers=as_user(OTHER)
    )

    assert response.status_code == 409, response.text
    assert "your live credentials" in response.json()["detail"]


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


async def test_a_task_whose_agent_finished_is_planned_as_a_regrade(
    client, session, users, fake_catalogs, stored_bundle
) -> None:
    """2026-10-08 (codebase-navigation): the agent finished and only grading
    failed, so the caller's own trial is regraded rather than run again."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    trial = await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=stored_bundle,
    )

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["requests"] == []
    assert body["regrades"] == [
        {"task_id": str(ungraded.task_id), "trial_id": str(trial.trial_id)}
    ]


async def test_a_failed_agent_is_rerun_not_regraded_for_a_round(
    client, session, users, fake_catalogs, stored_bundle
) -> None:
    """A recorded output cannot make a failed source agent regradable."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=stored_bundle,
        agent_payload={
            "agent_result": {"n_input_tokens": 0},
            "_ge_attempt_outcome": "failed",
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_no_model_calls",
                "message": None,
                "retryable": True,
            },
        },
    )
    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )
    assert response.status_code == 200, response.text
    assert response.json()["regrades"] == []
    assert response.json()["requests"]


async def test_a_retained_cas_trial_with_unknown_source_is_rerun_for_a_round(
    client, session, users, fake_catalogs, stored_bundle
) -> None:
    """A retained replacement cannot stand in for its missing source outcome."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    replacement = children[1]
    source = JobSubmission(
        job_id=uuid4(),
        kind=replacement.kind,
        submitted_by=replacement.submitted_by,
        task_id=replacement.task_id,
        deployment=replacement.deployment,
        environment=replacement.environment,
        credential_source=replacement.credential_source,
        harbor_job_config={},
        status=RunStatus.FAILED,
    )
    source.retained_output_ref = "cas:sha256:" + "a" * 64 + f":{source.job_id}"
    session.add(source)
    await session.flush()
    replacement.source_agent_job_id = source.job_id
    replacement.retained_output_ref = source.retained_output_ref
    trial = await _ungraded_trial(
        session,
        replacement,
        task_digest=await _task_digest(session, replacement.task_id),
        archive=stored_bundle,
    )

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(replacement.submitted_by)
    )
    assert response.status_code == 200, response.text
    assert response.json()["regrades"] == []
    assert response.json()["requests"]
    direct = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user(replacement.submitted_by),
    )
    assert direct.status_code == 409, direct.text
    assert "source agent outcome is unavailable" in direct.json()["detail"]


async def test_a_trial_harbor_already_refused_is_not_planned_as_a_regrade(
    client, session, users, fake_catalogs, stored_bundle
) -> None:
    """Review (regrade refusal): a trial whose record holds Harbor's RegradeError for
    its own version would only be refused again, so the round does not regrade it."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    trial = await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=stored_bundle,
        agent_payload={
            # A refusal binds to the Harbor that recorded it; ingest stamps its commit.
            # Review note: never None here, since uv.lock installs Harbor from git and
            # its PEP 610 record names the commit, as the other regrade tests rely on.
            HARBOR_COMMIT_KEY: running_harbor_commit(),
            "agent_result": {"n_input_tokens": None, "n_output_tokens": None},
            "exception_info": {
                "exception_type": "RegradeError",
                "exception_message": (
                    "Task 'apex-agents-v1.1/world-420-lb-02-d6b33bef' cannot regrade "
                    "source trial 'sha256-af1caf8d7200ccf393a320102__dQTrTZZ': "
                    "/logs/agent/trajectory.json: collection failed in the source "
                    "trial; the record does not contain it"
                ),
            },
        },
    )
    trial.exception_type = "RegradeError"
    await session.commit()

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 200, response.text
    assert response.json()["regrades"] == []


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


async def test_a_multi_step_trial_whose_agents_finished_is_planned_as_a_regrade(
    client, session, users, fake_catalogs, bundle_storage, tmp_path
) -> None:
    """Codex review, PR 978: Harbor records a multi-step trial's agent results per
    step and leaves the top level null, so the round reads every step's."""
    archive = await _two_step_archive(session, bundle_storage, tmp_path, "separate")
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    trial = await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=archive,
        agent_payload=_STEPS_RECORDED,
    )

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 200, response.text
    assert response.json()["regrades"] == [
        {"task_id": str(ungraded.task_id), "trial_id": str(trial.trial_id)}
    ]


async def test_a_legacy_shared_step_trial_is_planned_as_a_regrade(
    client, session, users, fake_catalogs, bundle_storage, tmp_path
) -> None:
    """A trial whose shared steps kept no container record regrades since
    2026-10-18 (Harbor keeps their recorded verdicts), so the round regrades it."""
    archive = await _two_step_archive(session, bundle_storage, tmp_path, "shared")
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    trial = await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=archive,
        agent_payload=_STEPS_RECORDED,
    )

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 200, response.text
    assert response.json()["regrades"] == [
        {"task_id": str(ungraded.task_id), "trial_id": str(trial.trial_id)}
    ]


async def test_an_unreadable_task_bundle_answers_503_not_a_rerun(
    client, session, users, fake_catalogs
) -> None:
    """Review, PR 978: a bundle the planner cannot read is an outage to retry, so
    the page answers 503 rather than failing or planning the task as a rerun."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive="sha256:" + "e" * 64,
    )

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 503, response.text


async def test_round_planning_reads_each_task_bundle_once(
    client, session, users, fake_catalogs, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review, PR 978: a round may plan hundreds of tasks, so trials sharing a
    bundle read its task.toml once, concurrently, not once per trial in turn."""
    from ge_api.services import regrade

    archive = await _two_step_archive(session, bundle_storage, tmp_path, "shared")
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    for child in children[1:]:
        await _ungraded_trial(
            session,
            child,
            task_digest=await _task_digest(session, child.task_id),
            archive=archive,
            agent_payload=_STEPS_RECORDED,
        )
    reads: list[str] = []
    real = regrade.read_bundle_files

    async def counted(storage, digest, names):
        reads.append(digest)
        return await real(storage, digest, names)

    monkeypatch.setattr(regrade, "read_bundle_files", counted)

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(children[1].submitted_by)
    )

    assert response.status_code == 200, response.text
    assert len(response.json()["regrades"]) == 2
    assert reads == [archive]


async def test_a_multi_step_trial_with_an_unfinished_step_is_run_again(
    client, session, users, fake_catalogs, bundle_storage, tmp_path
) -> None:
    """A step whose agent recorded no result leaves nothing to grade, so the round
    runs the task again rather than regrading it."""
    archive = await _two_step_archive(session, bundle_storage, tmp_path, "separate")
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    unfinished = {
        "agent_result": None,
        "step_results": [
            _STEPS_RECORDED["step_results"][0],
            {"step_name": "validator", "agent_result": None},
        ],
    }
    await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=archive,
        agent_payload=unfinished,
    )

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 200, response.text
    assert response.json()["regrades"] == []


async def test_a_task_whose_regrade_is_already_running_is_neither_planned_nor_rerun(
    client, session, users, fake_catalogs, stored_bundle
) -> None:
    """`retry-grading` hands back an active replacement, so planning
    that task again made the panel count a regrade it never launched."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    trial = await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=stored_bundle,
    )
    session.add(
        JobSubmission(
            job_id=uuid4(),
            kind=ungraded.kind,
            submitted_by=ungraded.submitted_by,
            task_id=ungraded.task_id,
            deployment=ungraded.deployment,
            environment=ungraded.environment,
            credential_source=ungraded.credential_source,
            harbor_job_config={},
            retry_of_trial_id=trial.trial_id,
            source_agent_job_id=ungraded.job_id,
            status=RunStatus.PENDING,
        )
    )
    await session.commit()

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 409, response.text
    assert "regrades are still running" in response.json()["detail"]


async def test_a_trial_whose_primary_grade_errored_is_regraded(
    client, session, users, fake_catalogs, stored_bundle
) -> None:
    """Codex on #784: a scored secondary dimension beside an errored `reward` is not a
    complete grade on the leaderboard, so the task is regraded, not re-run."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    trial = await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=stored_bundle,
    )
    session.add_all(
        [
            TrialReward(
                trial_id=trial.trial_id,
                dimension="reward",
                value=None,
                status=RewardStatus.ERRORED,
                error="judge failed",
                kind="verifier_error",
            ),
            TrialReward(
                trial_id=trial.trial_id,
                dimension="format",
                value=1.0,
                status=RewardStatus.SCORED,
            ),
        ]
    )
    await session.commit()

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 200, response.text
    assert response.json()["regrades"] == [
        {"task_id": str(ungraded.task_id), "trial_id": str(trial.trial_id)}
    ]


async def _store_captured_version(session, source: JobSubmission) -> None:
    """Rewrite the scored trial's stored harness version as Harbor once captured it."""
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == source.job_id))
    assert trial is not None
    trial.evaluation_config = {
        **trial.evaluation_config,
        "harness_version": "WARNING: update\ncodex-cli 0.155.0",
    }
    await session.commit()


async def test_a_round_stored_with_captured_version_text_is_refused_not_launched(
    client, session, users, fake_catalogs
) -> None:
    """Issue 1569: a replay is ingested under the bare version, another round, so the
    stored text is refused with the repair named instead of launching a run."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _store_captured_version(session, children[0])

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(children[0].submitted_by)
    )

    assert response.status_code == 409, response.text
    assert "not a bare version number" in response.json()["detail"]
    assert "codex-cli 0.155.0" in response.json()["detail"]


async def test_a_regrade_only_plan_of_such_a_round_is_refused_the_same_way(
    client, session, users, fake_catalogs, stored_bundle
) -> None:
    """The regrade-only plan reads the same stored version, so it refuses the same."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    trial = await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=stored_bundle,
    )
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=None,
            status=RewardStatus.ERRORED,
            error="judge failed",
            kind="verifier_error",
        )
    )
    await session.commit()
    await _store_captured_version(session, children[0])

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 409, response.text
    assert "not a bare version number" in response.json()["detail"]


async def test_a_trial_of_an_older_task_revision_is_re_run_not_regraded(
    client, session, users, fake_catalogs, stored_bundle
) -> None:
    """Review 2026-10-08: retry-grading refuses evidence for another task digest,
    so planning that trial as a regrade left its task unfinishable."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    await _ungraded_trial(
        session, ungraded, task_digest="sha256:" + "7" * 64, archive=stored_bundle
    )

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["regrades"] == []
    [request] = body["requests"]
    assert request["selection"]["task_ids"] == [str(ungraded.task_id)]


async def test_a_task_with_a_newer_version_is_re_run_not_regraded(
    client, session, users, fake_catalogs, stored_bundle
) -> None:
    """A counted regrade grades the latest version, so its grade would land outside a
    round on an older one and the plan would offer it again, paid for each time."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    ungraded = children[1]
    await _ungraded_trial(
        session,
        ungraded,
        task_digest=await _task_digest(session, ungraded.task_id),
        archive=stored_bundle,
    )
    own = await session.get(Task, ungraded.task_id)
    assert own is not None
    copied = {
        column.key: getattr(own, column.key)
        for column in sa.inspect(Task).mapper.column_attrs
        if column.key not in {"task_id", "version", "digest"}
    }
    session.add(Task(**copied, version=own.version + 1, digest="sha256:" + "8" * 64))
    await session.flush()

    response = await client.get(
        _completion_url(dataset_id), headers=as_user(ungraded.submitted_by)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["regrades"] == []
    [request] = body["requests"]
    assert request["selection"]["task_ids"] == [str(ungraded.task_id)]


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


async def test_a_task_a_matching_campaign_holds_is_not_planned(
    client, session, users, fake_catalogs
) -> None:
    """R31: the two ways to finish a benchmark never pay for one task twice."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    held = await _held_by_campaign(session, dataset_id, children[1].task_id)

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 409, preview.text
    assert preview.json()["detail"] == {
        "reason": "a campaign holds these tasks; it fills the round when it ends",
        "campaign_id": str(held),
    }


async def test_a_plan_names_the_campaign_holding_some_of_its_tasks(
    client, session, users, fake_catalogs
) -> None:
    """A campaign holding one of two missing tasks is named on the plan, which re-runs
    only the other, so the panel can link to the campaign."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    held_task, open_task = children[1].task_id, children[2].task_id
    await _own_api_key(client, session, OTHER)
    held = await _held_by_campaign(session, dataset_id, held_task)

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    assert preview.json()["campaign_id"] == str(held)
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [str(open_task)]


@pytest.mark.parametrize("status", ["open", "filling", "starting"])
async def test_a_campaign_with_no_score_yet_matches_on_its_setup(
    client, session, users, fake_catalogs, status
) -> None:
    """Before a first score it has no digest, so its locked setup names the round; a
    start commits its claims before it launches, so those count from then."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    await _held_by_campaign(
        session, dataset_id, children[1].task_id, digest=None, status=status
    )

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 409, preview.text
    assert "a campaign holds these tasks" in preview.text


async def test_an_unscored_campaign_through_another_provider_holds_nothing(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a campaign stores the identity's provider, so one through another
    provider could never fill this round and holds none of its tasks."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    await _held_by_campaign(
        session, dataset_id, children[1].task_id, digest=None, provider="openrouter"
    )

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [str(children[1].task_id)]


async def test_a_community_campaign_holds_its_tasks_from_its_own_round_only(
    client, session, users, fake_catalogs
) -> None:
    """A campaign on a custom benchmark holds the tasks it claimed out of that
    benchmark's round completion, and out of no dataset's."""
    from ge_api.db.tables import CustomBenchmark
    from ge_api.services.round_completion import (
        RoundGap,
        TaskSource,
        _tasks_in_campaigns,
    )

    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    benchmark = CustomBenchmark(
        owner_id=USER,
        name="Community round",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    held = await _held_by_campaign(
        session,
        dataset_id,
        children[1].task_id,
        custom_benchmark_id=benchmark.benchmark_id,
    )
    configuration = SimpleNamespace(
        stored_digest=ROUND_DIGEST,
        harness="codex",
        harness_version="0.155.0",
        reasoning_effort="high",
        model_provider="openai",
        model_name="gpt-5.4-mini",
    )

    def gap(source: TaskSource) -> RoundGap:
        """The round's gap on *source*."""
        return RoundGap(source, None, [], frozenset({ROUND_DIGEST}))  # type: ignore[arg-type]

    custom = TaskSource(custom_benchmark_id=benchmark.benchmark_id)
    assert await _tasks_in_campaigns(session, configuration, gap(custom)) == {
        children[1].task_id: held
    }
    dataset = TaskSource(dataset_id)
    assert await _tasks_in_campaigns(session, configuration, gap(dataset)) == {}


async def test_a_campaign_with_no_effort_matches_a_provider_default_round(
    client, session, users, fake_catalogs
) -> None:
    """A launch with no effort locks null, and its round's document says the default."""
    from ge_api.services.round_completion import (
        RoundGap,
        TaskSource,
        _tasks_in_campaigns,
    )

    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    campaign_id = await _held_by_campaign(
        session, dataset_id, children[1].task_id, digest=None, effort=None
    )
    configuration = SimpleNamespace(
        stored_digest=ROUND_DIGEST,
        harness="codex",
        harness_version="0.155.0",
        reasoning_effort="provider_default",
        model_provider="openai",
        model_name="gpt-5.4-mini",
    )

    gap = RoundGap(TaskSource(dataset_id), None, [], frozenset({ROUND_DIGEST}))  # type: ignore[arg-type]

    held = await _tasks_in_campaigns(session, configuration, gap)

    assert held == {children[1].task_id: campaign_id}


async def test_a_pooled_campaign_holds_nothing_its_version_list_leaves_out(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a comparison group's model list for the campaign's version decides
    whether its result could count, as it does for a running completion."""
    from ge_api.services.round_completion import (
        RoundGap,
        TaskSource,
        _tasks_in_campaigns,
    )

    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _held_by_campaign(session, dataset_id, children[1].task_id, digest=None)
    configuration = SimpleNamespace(
        stored_digest=ROUND_DIGEST,
        harness="codex",
        harness_version="0.155.0",
        reasoning_effort="high",
        model_provider="openai",
        model_name="gpt-5.4-mini",
    )
    gap = RoundGap(  # type: ignore[arg-type]
        TaskSource(dataset_id),
        None,
        [],
        frozenset({ROUND_DIGEST}),
        admitted={"codex": ["0.155.0"]},
        admitted_models={"codex": {"0.155.0": [("openai", "gpt-5.5")]}},
    )

    assert await _tasks_in_campaigns(session, configuration, gap) == {}


@pytest.mark.parametrize(
    "held",
    [
        {"digest": None, "model": "gpt-5.5"},
        {"digest": "sha256:" + "9" * 64},
        {"status": "ended"},
        {"state": "open"},
    ],
    ids=("another-setup", "another-digest", "ended", "returned"),
)
async def test_a_claim_that_cannot_fill_this_round_is_still_planned(
    client, session, users, fake_catalogs, held
) -> None:
    """Another setup, an ended campaign or a returned task leaves the gap open."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    await _held_by_campaign(session, dataset_id, children[1].task_id, **held)

    preview = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))

    assert preview.status_code == 200, preview.text
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [str(children[1].task_id)]
