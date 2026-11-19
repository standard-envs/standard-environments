"""Gap 8: a benchmark task's trials are readable by everyone; yours stay yours.

`routers/trials.py` restricted every non-admin to their own trials and said so
in a standing comment -- *"Cached public trials for the task explorer (SPEC 8.5)
will need a broader rule."* This is that rule. Without it no viewer can see
anyone else's runs, which means no viewer can rank benchmarks by how often they
have been run, which is the ranking the task explorer is for.

Both directions are tested, because a widening that only ever widens is
indistinguishable from deleting the rule: a stranger reads a benchmark task's
trial, and still cannot read a private task's trial or an unattached one.

The third axis is what a stranger reads, not just whether they read. `trial_uri`
is an absolute `file:///` path into the operator's home directory -- verifiably
so, the checked-in fixture at `tests/data/harbor_job_partial/.../result.json`
reads `file:///Users/djb/Projects/datasets/jobs/...` -- and `harbor_payload`
embeds that same URI plus the whole run configuration. Widening who may read a
benchmark's *results* is not a decision to publish the machine they ran on.
"""

from __future__ import annotations

import ast
import hashlib
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

import ge_api
from ge_api.db.tables import (
    Job,
    JobCredential,
    JobGatewayRoute,
    JobSubmission,
    Task,
    Trial,
    TrialAnalysis,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services.trial_analysis import prepare_trial_analysis, record_trial_analysis
from ge_api.testing import allow_only_lanes, as_user
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY
from ge_core.models.credential import CredentialRole
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayProtocol
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

# Analysis lifecycle cases share this module's public/private trial corpus and
# retained-source helpers to test authorization alongside report behavior.
RUNNER = "dev-contributor"
#: The stranger. A contributor holding `can_review`, so if visibility leaked
#: through the review capability this is the user who would see it.
STRANGER = "dev-reviewer"
ADMIN = "dev-admin"

#: A path shaped exactly like the one the real ingest writes, so the redaction
#: assertions are about the value production actually stores.
LOCAL_URI = "file:///Users/djb/Projects/datasets/jobs/2026-08-25__run/trial-a"


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _task(
    session: AsyncSession,
    *,
    name: str,
    visibility: TaskVisibility,
    provenance: TaskProvenance,
    contributor_id: str = RUNNER,
    domain: str = "office",
    difficulty: str | None = "medium",
) -> Task:
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest=_digest(name),
        contributor_id=contributor_id,
        title=name.title(),
        domain=domain,
        difficulty=difficulty,
        state=ReviewState.DRAFT,
        provenance=provenance,
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()
    await session.refresh(task)
    return task


async def _trial(
    session: AsyncSession,
    *,
    name: str,
    task: Task | None,
    submitted_by: str,
    reward: float | None = 0.75,
) -> Trial:
    trial = Trial(
        trial_id=uuid4(),
        trial_name=name,
        trial_uri=LOCAL_URI,
        task_id=task.task_id if task is not None else None,
        task_name=f"acme/{task.name}" if task is not None else "acme/unindexed",
        task_digest=task.digest if task is not None else None,
        agent_name="claude-code",
        model_name="anthropic/claude-sonnet-5",
        model_provider="anthropic",
        cost_usd=1.25,
        cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
        n_input_tokens=1000,
        n_output_tokens=250,
        submitted_by=submitted_by,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"trial_uri": LOCAL_URI, "config": {"trials_dir": "jobs/run"}},
    )
    session.add(trial)
    await session.flush()
    if reward is not None:
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="reward",
                value=reward,
                status="scored",
                # `kind` is `errored`-only: `outcome_shape` requires it null on
                # a scored row, because the kind names how a failure happened.
                kind=None,
            )
        )
        await session.flush()
    return trial


@pytest.fixture
async def corpus(session: AsyncSession, users) -> dict[str, object]:
    """One benchmark task and one private task, each with a trial by RUNNER.

    Both trials belong to RUNNER, so every assertion about STRANGER is about
    the task's visibility rather than about trial ownership -- which is the
    only way to tell the new rule from the old one.
    """
    benchmark = await _task(
        session,
        name="benchmark-task",
        visibility=TaskVisibility.BENCHMARK,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )
    private = await _task(
        session,
        name="private-task",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    return {
        "benchmark_task": benchmark,
        "private_task": private,
        "benchmark_trial": await _trial(
            session, name="bench-run", task=benchmark, submitted_by=RUNNER
        ),
        "private_trial": await _trial(
            session, name="private-run", task=private, submitted_by=RUNNER
        ),
        # `Trial.task_id` is nullable: a trial can run a bundle we never
        # indexed. It has no task to inherit visibility from, so it must stay
        # own-trials-only.
        "orphan_trial": await _trial(
            session, name="orphan-run", task=None, submitted_by=RUNNER
        ),
    }


def _ids(page: dict) -> set[str]:
    return {item["trial_id"] for item in page["items"]}


# --------------------------------------------------------------------------
# the widening
# --------------------------------------------------------------------------


async def test_stranger_reads_a_benchmark_tasks_trial(client, corpus) -> None:
    """The direction the ruling adds."""
    trial_id = str(corpus["benchmark_trial"].trial_id)
    response = await client.get(f"/trials/{trial_id}", headers=as_user(STRANGER))
    assert response.status_code == 200, response.text
    assert response.json()["trial_id"] == trial_id


async def _retain(
    session: AsyncSession,
    trial: Trial,
    tmp_path,
    *,
    submitted_by: str = RUNNER,
    agent_credential_id=None,
) -> JobSubmission:
    """Give `trial` a retained, finished source job, so `enqueue_trial_analysis`
    finds a real trajectory on disk and analysis readiness is not blocked on
    the artifact itself (ticket 170's credential-route tests all start here)."""
    source_output = tmp_path / f"source-{trial.trial_id}" / "jobs" / "source-job"
    (source_output / trial.trial_name).mkdir(parents=True)
    credentials = (
        [JobCredential(role=CredentialRole.AGENT, credential_id=agent_credential_id)]
        if agent_credential_id is not None
        else []
    )
    source = JobSubmission(
        submitted_by=submitted_by,
        status=RunStatus.SUCCEEDED,
        output_dir=str(source_output),
        harbor_job_config={},
        credentials=credentials,
    )
    session.add(source)
    await session.flush()
    session.add(Job(job_id=source.job_id, harbor_payload={}))
    await session.flush()
    trial.job_id = source.job_id
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    return source


# --------------------------------------------------------------------------
# credential-aware analysis readiness and launch (ticket 170)
# --------------------------------------------------------------------------


async def test_readiness_blocks_with_no_credential_reason_when_none_registered(
    client, session, corpus, tmp_path
) -> None:
    """A retained trial with no matching credential is a named blocker, not a
    dead one-click button (170's whole trigger evidence)."""
    trial = corpus["private_trial"]  # agent_name="claude-code" (anthropic)
    await _retain(session, trial, tmp_path)

    response = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["artifact_available"] is True
    assert body["runnable"] is False
    assert body["blocked_code"] == "no_credential"
    assert "runnable credential" in body["blocked_reason"]
    assert body["credential_options"] == []
    assert body["preselected_credential_id"] is None


async def test_readiness_lists_multiple_credentials_without_choosing_one(
    client, session, corpus, tmp_path
) -> None:
    """169's ambiguity refusal has a UI-visible counterpart: readiness must
    hand back every candidate rather than silently preferring one."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    for label in ("first_anthropic_key", "second_anthropic_key"):
        created = await client.post(
            "/settings/credentials",
            json={
                "provider": "anthropic",
                "kind": "api_key",
                "label": label,
                "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8 + label[:1],
            },
            headers=as_user(RUNNER),
        )
        assert created.status_code == 201, created.text

    response = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["runnable"] is True
    assert body["blocked_code"] is None
    assert len(body["credential_options"]) == 2
    assert body["preselected_credential_id"] is None


async def test_readiness_preselects_the_sources_own_credential(
    client, session, corpus, tmp_path
) -> None:
    """Preselection follows provenance, not "is it the default" -- the other,
    later-created, default-flagged credential must not win instead."""
    trial = corpus["private_trial"]
    source_cred = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "source_route_key",
            "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8,
        },
        headers=as_user(RUNNER),
    )
    assert source_cred.status_code == 201, source_cred.text
    source_credential_id = source_cred.json()["credential_id"]
    source_job = await _retain(
        session, trial, tmp_path, agent_credential_id=UUID(source_credential_id)
    )

    other_cred = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "unrelated_newer_key",
            "secret": "sk-ant-api03-" + "Rx9Fy3n" * 8,
        },
        headers=as_user(RUNNER),
    )
    assert other_cred.status_code == 201, other_cred.text
    await client.put(
        f"/settings/credentials/{other_cred.json()['credential_id']}/default",
        headers=as_user(RUNNER),
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["credential_options"]) == 2
    assert body["preselected_credential_id"] == source_credential_id
    assert source_job.gateway_route is None


async def test_readiness_distinguishes_expired_from_missing_credential(
    client, session, corpus, tmp_path
) -> None:
    """A revoked credential is a different repair than never having registered
    one -- "re-register it" versus "add one" (170 acceptance test 4)."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "revoked_key",
            "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8,
        },
        headers=as_user(RUNNER),
    )
    assert created.status_code == 201, created.text
    revoked = await client.delete(
        f"/settings/credentials/{created.json()['credential_id']}",
        headers=as_user(RUNNER),
    )
    assert revoked.status_code == 200, revoked.text

    response = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["runnable"] is False
    assert body["blocked_code"] == "credential_expired"
    assert "revoked" in body["blocked_reason"]
    assert body["credential_options"] == []


async def test_direct_openrouter_credential_analysis_launches(
    client, session, corpus, tmp_path
) -> None:
    """The categorical OpenRouter refusal is gone.

    `oracle` is the one agent where an explicit OpenRouter credential used to
    reach the refusal at all: it is credential-optional (`SPENDLESS_AGENTS`),
    so `select_credentials_for_job` returns whatever credential is named
    without checking it against a roster provider requirement -- exactly the
    combination the removed `if credential.provider is OPENROUTER` line
    refused (170 §3). Every other native harness has a fixed non-OpenRouter
    provider today, so this is the reachable regression case, not a stand-in.
    """
    trial = corpus["private_trial"]
    trial.agent_name = "oracle"
    await session.flush()
    await _retain(session, trial, tmp_path)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "openrouter_direct_key",
            "secret": "sk-or-v1-" + "A9x_Kd3Qw8Ex2m" * 2,
        },
        headers=as_user(RUNNER),
    )
    assert credential.status_code == 201, credential.text
    credential_id = credential.json()["credential_id"]

    readiness = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert readiness.status_code == 200, readiness.text
    assert readiness.json()["runnable"] is True
    assert readiness.json()["preselected_credential_id"] == credential_id

    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "oracle",
            "model": "openrouter/anthropic/claude-3-haiku",
            "credential_id": credential_id,
        },
        headers=as_user(RUNNER),
    )
    assert launched.status_code == 202, launched.text
    assert launched.json()["agent"] == "oracle"
    job = await session.get(JobSubmission, launched.json()["job_id"])
    assert job is not None
    assert job.credential_for(CredentialRole.AGENT) == UUID(credential_id)


async def test_analyze_refusal_carries_a_structured_reason_code(
    client, session, corpus, tmp_path
) -> None:
    """The setup control needs a machine-readable code, not just a message
    beside the button truncated to a fragment (170 §5)."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)

    response = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "claude-code", "model": "anthropic/claude-sonnet-5"},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "no_credential"
    assert detail["message"] == ("analysis requires one exact runnable credential")


async def test_analysis_is_refused_on_a_deployment_without_its_lane(
    client, api_app, session, corpus, tmp_path
) -> None:
    """Analysis runs Harbor on the worker's own host, as a gate does. The hosted VM
    allows no host lane, so it says so up front and stores no job nobody would run."""
    trial = corpus["private_trial"]
    trial.agent_name = "oracle"
    await session.flush()
    await _retain(session, trial, tmp_path)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "openrouter_direct_key",
            "secret": "sk-or-v1-" + "A9x_Kd3Qw8Ex2m" * 2,
        },
        headers=as_user(RUNNER),
    )
    assert credential.status_code == 201, credential.text
    allow_only_lanes(api_app, "gcpbatch")
    refusal = "this deployment launches trials only on gcpbatch, not docker"
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))

    readiness = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "oracle",
            "model": "openrouter/anthropic/claude-3-haiku",
            "credential_id": credential.json()["credential_id"],
        },
        headers=as_user(RUNNER),
    )

    assert readiness.status_code == 200, readiness.text
    assert readiness.json()["runnable"] is False
    assert readiness.json()["blocked_reason"] == refusal
    assert launched.status_code == 409, launched.text
    assert launched.json()["detail"] == refusal
    after = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    assert after == before


async def test_analyze_with_a_different_credential_does_not_overwrite_active(
    client, session, corpus, tmp_path
) -> None:
    """Same agent and model but a different credential is still a different
    target (170 acceptance test 7): it must not silently reuse the pending
    analysis of somebody else's credential choice."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    first = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "first_key",
            "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8,
        },
        headers=as_user(RUNNER),
    )
    second = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "second_key",
            "secret": "sk-ant-api03-" + "Rx9Fy3n" * 8,
        },
        headers=as_user(RUNNER),
    )
    assert first.status_code == 201 and second.status_code == 201

    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "claude-code",
            "model": "anthropic/claude-sonnet-5",
            "credential_id": first.json()["credential_id"],
        },
        headers=as_user(RUNNER),
    )
    assert launched.status_code == 202, launched.text

    conflicting = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "claude-code",
            "model": "anthropic/claude-sonnet-5",
            "credential_id": second.json()["credential_id"],
        },
        headers=as_user(RUNNER),
    )
    assert conflicting.status_code == 409, conflicting.text
    assert "different credential" in conflicting.json()["detail"]

    repeated = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "claude-code",
            "model": "anthropic/claude-sonnet-5",
            "credential_id": first.json()["credential_id"],
        },
        headers=as_user(RUNNER),
    )
    assert repeated.status_code == 202, repeated.text
    assert repeated.json()["job_id"] == launched.json()["job_id"]


async def test_analyze_reports_unsupported_route_for_a_wrong_provider_credential(
    client, session, corpus, tmp_path
) -> None:
    """A healthy credential of the wrong provider is a route problem, not an
    expiry problem (PR 235 review): the two need different repairs."""
    trial = corpus["private_trial"]  # agent_name="claude-code" (anthropic)
    await _retain(session, trial, tmp_path)
    wrong_provider = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "wrong_provider_key",
            "secret": "sk-proj-" + "R7mQ4xZ" * 7,
        },
        headers=as_user(RUNNER),
    )
    assert wrong_provider.status_code == 201, wrong_provider.text

    response = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "claude-code",
            "model": "anthropic/claude-sonnet-5",
            "credential_id": wrong_provider.json()["credential_id"],
        },
        headers=as_user(RUNNER),
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "unsupported_route"


async def test_analyze_reports_credential_expired_for_a_revoked_supplied_credential(
    client, session, corpus, tmp_path
) -> None:
    """The same refusal path, but the supplied credential's own health is
    the problem: that must read as expired, not as an unsupported route."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "revoked_key",
            "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8,
        },
        headers=as_user(RUNNER),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(RUNNER)
    )
    assert revoked.status_code == 200, revoked.text

    response = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "claude-code",
            "model": "anthropic/claude-sonnet-5",
            "credential_id": credential_id,
        },
        headers=as_user(RUNNER),
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "credential_expired"


async def test_readiness_reports_unsupported_route_for_an_unmapped_agent(
    client, session, corpus, tmp_path
) -> None:
    """`aider` has no native credential provider mapping (a passthrough
    harness): that is a route gap, not "you forgot to register a key"."""
    trial = corpus["private_trial"]
    trial.agent_name = "aider"
    await session.flush()
    await _retain(session, trial, tmp_path)

    response = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["runnable"] is False
    assert body["blocked_code"] == "unsupported_route"
    assert "aider" in body["blocked_reason"]


async def test_readiness_reports_model_unknown_for_a_retained_trial_with_no_model(
    client, session, corpus, tmp_path
) -> None:
    """An empty model 422s at launch (`TrialAnalyzeRequest.model` requires a
    value); readiness must catch that before offering a route at all."""
    trial = corpus["private_trial"]
    trial.model_name = None
    await session.flush()
    await _retain(session, trial, tmp_path)

    response = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["runnable"] is False
    assert body["blocked_code"] == "model_unknown"


async def test_readiness_accepts_a_gateway_routed_source(
    client, session, corpus, tmp_path, api_app
) -> None:
    """Gateway sources use a fresh gateway route rather than a native credential."""
    from dataclasses import replace

    from test_jobs_api import _RecordingGatewayRouteLifecycle

    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    trial = corpus["private_trial"]
    source = await _retain(session, trial, tmp_path)
    source.gateway_route = JobGatewayRoute(
        gateway_id="test-gateway",
        key_alias=f"ge-analysis-test-{trial.trial_id}",
        model="openrouter/anthropic/claude-3-haiku",
        judge_model=None,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        token_id=None,
        secret_ref=f"test-secret-{trial.trial_id}",
    )
    await session.flush()

    response = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["runnable"] is True
    assert body["blocked_code"] is None
    assert body["blocked_reason"] is None
    assert body["credential_required"] is False


async def test_analyze_conflict_resolves_an_omitted_credential_before_comparing(
    client, session, corpus, tmp_path
) -> None:
    """A second, omitted-credential request must be checked against what it
    would *actually* resolve to -- not skipped because no id was named."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    first = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "first_key",
            "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8,
        },
        headers=as_user(RUNNER),
    )
    assert first.status_code == 201, first.text
    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "claude-code",
            "model": "anthropic/claude-sonnet-5",
            "credential_id": first.json()["credential_id"],
        },
        headers=as_user(RUNNER),
    )
    assert launched.status_code == 202, launched.text

    revoked = await client.delete(
        f"/settings/credentials/{first.json()['credential_id']}",
        headers=as_user(RUNNER),
    )
    assert revoked.status_code == 200, revoked.text
    second = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "second_key",
            "secret": "sk-ant-api03-" + "Rx9Fy3n" * 8,
        },
        headers=as_user(RUNNER),
    )
    assert second.status_code == 201, second.text

    conflicting = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "claude-code", "model": "anthropic/claude-sonnet-5"},
        headers=as_user(RUNNER),
    )
    assert conflicting.status_code == 409, conflicting.text
    assert "different credential" in conflicting.json()["detail"]


@pytest.mark.parametrize("active_owner", [RUNNER, ADMIN])
async def test_matching_active_analysis_retains_only_the_callers_healthy_key(
    client, session, corpus, tmp_path, monkeypatch, active_owner
):
    """An explicit matching target reuses its owner's chosen key across harnesses."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    trial.agent_name = "nop"
    await session.flush()
    key_ids = []
    for index, owner in enumerate((RUNNER, RUNNER, ADMIN)):
        created = await client.post(
            "/settings/credentials",
            json={
                "provider": "anthropic",
                "kind": "api_key",
                "label": f"active_key_{index}",
                "secret": "sk-ant-api03-" + f"Zq7Wm{index}p" * 8,
            },
            headers=as_user(owner),
        )
        assert created.status_code == 201, created.text
        key_ids.append(created.json()["credential_id"])
    target = {"agent": "claude-code", "model": "anthropic/claude-sonnet-5"}
    url = f"/trials/{trial.trial_id}/analyze"
    launched = await client.post(
        url,
        json={**target, "credential_id": key_ids[0 if active_owner == RUNNER else 2]},
        headers=as_user(active_owner),
    )
    assert launched.status_code == 202, launched.text

    async def no_new_admission(*args, **kwargs):
        """Returning an active attempt never performs another spend admission."""
        raise AssertionError("active analysis must not readmit spend")

    monkeypatch.setattr(
        "ge_api.services.trial_analysis.enforce_ceiling", no_new_admission
    )
    default = await client.post(url, json={}, headers=as_user(RUNNER))
    assert default.status_code == 202, default.text
    assert default.json()["job_id"] == launched.json()["job_id"]
    repeated = await client.post(url, json=target, headers=as_user(RUNNER))
    if active_owner == RUNNER:
        assert repeated.status_code == 202, repeated.text
        assert repeated.json()["job_id"] == launched.json()["job_id"]
    else:
        assert repeated.status_code == 409, repeated.text
        assert repeated.json()["detail"]["code"] == "credential_ambiguous"
    different = await client.post(
        url, json={**target, "credential_id": key_ids[1]}, headers=as_user(RUNNER)
    )
    assert different.status_code == 409, different.text
    assert "different credential" in different.json()["detail"]


async def test_analyze_conflict_treats_credentialless_and_credentialed_as_different(
    client, session, corpus, tmp_path
) -> None:
    """Null versus a real credential id is still a mismatch: the comparison
    must not skip just because one side happens to be None."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    active_job = JobSubmission(
        submitted_by=RUNNER,
        status=RunStatus.PENDING,
        kind="trial_analyze",
        credentials=[],
        harbor_job_config={},
    )
    session.add(active_job)
    await session.flush()
    session.add(
        TrialAnalysis(
            job_id=active_job.job_id,
            source_trial_id=trial.trial_id,
            agent="claude-code",
            model="anthropic/claude-sonnet-5",
        )
    )
    await session.flush()
    credentialed = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "a_key",
            "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8,
        },
        headers=as_user(RUNNER),
    )
    assert credentialed.status_code == 201, credentialed.text

    conflicting = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "claude-code",
            "model": "anthropic/claude-sonnet-5",
            "credential_id": credentialed.json()["credential_id"],
        },
        headers=as_user(RUNNER),
    )
    assert conflicting.status_code == 409, conflicting.text
    assert "different credential" in conflicting.json()["detail"]


async def test_owner_can_launch_and_read_completed_trial_analysis(
    client, session, corpus, tmp_path
) -> None:
    """Analyze is a durable operation on a retained completed trial."""
    trial = corpus["benchmark_trial"]
    source_output = tmp_path / "source" / "jobs" / "source-job"
    (source_output / trial.trial_name).mkdir(parents=True)
    source = JobSubmission(
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        output_dir=str(source_output),
        harbor_job_config={},
    )
    session.add(source)
    await session.flush()
    session.add(Job(job_id=source.job_id, harbor_payload={}))
    await session.flush()
    trial.job_id = source.job_id
    trial.finished_at = datetime.now(UTC)
    await session.flush()

    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "noop"},
        headers=as_user(RUNNER),
    )

    assert launched.status_code == 202, launched.text
    body = launched.json()
    assert body["source_trial_id"] == str(trial.trial_id)
    assert body["status"] == "pending"
    assert body["agent"] == "nop"
    assert body["model"] == "noop"
    assert body["report"] is None

    conflicting = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "different-model"},
        headers=as_user(RUNNER),
    )
    assert conflicting.status_code == 409, conflicting.text
    assert "active analysis" in conflicting.json()["detail"]
    assert "different agent or model" in conflicting.json()["detail"]

    read_back = await client.get(
        f"/trials/{trial.trial_id}/analysis", headers=as_user(RUNNER)
    )
    assert read_back.status_code == 200, read_back.text
    assert read_back.json() == body


@pytest.mark.parametrize("environment", ["docker", "gcpbatch"])
async def test_analysis_wrapper_build_finishes_before_cancellation_cleanup(
    client, session, corpus, tmp_path, api_app, monkeypatch, environment
):
    """Wrapper construction runs off-loop and cancellation drains it before cleanup."""
    import asyncio
    import threading
    from contextlib import suppress

    from harbor.analyze import analyzer

    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "noop"},
        headers=as_user(RUNNER),
    )
    assert launched.status_code == 202, launched.text
    job = await session.get(JobSubmission, UUID(launched.json()["job_id"]))
    job.environment = environment
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    roots = []
    original_assemble = analyzer.assemble_analyze_task

    def blocked_assemble(**kwargs):
        """Hold file construction open until the test releases the worker thread."""
        assert threading.get_ident() != loop_thread
        roots.append(kwargs["dest"].parent)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=10), "test did not release the builder"
        assert roots[0].is_dir(), "staging disappeared while construction was active"
        result = original_assemble(**kwargs)
        finished.set()
        return result

    monkeypatch.setattr(analyzer, "assemble_analyze_task", blocked_assemble)
    preparing = asyncio.create_task(
        prepare_trial_analysis(
            session,
            job,
            bundle_root=tmp_path / "analysis-bundles",
            storage=api_app.state.services.storage,
        )
    )
    waiting = asyncio.create_task(started.wait())
    try:
        await asyncio.wait((preparing, waiting), return_when=asyncio.FIRST_COMPLETED)
        if preparing.done():
            await preparing
        assert started.is_set()
        for _ in range(2):
            preparing.cancel()
            barrier = asyncio.Event()
            loop.call_soon(barrier.set)
            await barrier.wait()
            assert not preparing.done()
            assert roots[0].is_dir()
            assert not finished.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await preparing
        assert finished.is_set()
        assert roots[0].exists() is (environment == "docker")
    finally:
        release.set()
        waiting.cancel()
        with suppress(asyncio.CancelledError):
            await waiting
        with suppress(asyncio.CancelledError):
            await preparing


@pytest.mark.parametrize("upload_fails", [False, True])
@pytest.mark.parametrize("environment", ["docker", "gcpbatch"])
async def test_analysis_wrapper_contains_only_scrubbed_retained_evidence(
    client, session, corpus, tmp_path, api_app, monkeypatch, environment, upload_fails
) -> None:
    """Analysis wrapper contains only scrubbed retained evidence."""
    trial = corpus["benchmark_trial"]
    source_output = tmp_path / "source" / "jobs" / "source-job"
    trial_dir = source_output / trial.trial_name
    (trial_dir / "agent").mkdir(parents=True)
    secret = "sk-proj-" + "A7b9C2d4" * 8
    trajectory = trial_dir / "agent" / "trajectory.json"
    trajectory.write_text(json.dumps({"schema_version": "ATIF-v1.7", "secret": secret}))
    trajectory.chmod(0o600)
    stored = await api_app.state.services.storage.put_dir_layered(source_output)
    shutil.rmtree(source_output)
    source = JobSubmission(
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        output_dir=f"/other-host/cli-cache/{stored.digest.replace(':', '-')}",
        harbor_job_config={},
    )
    session.add(source)
    await session.flush()
    session.add(Job(job_id=source.job_id, harbor_payload={}))
    await session.flush()
    trial.job_id = source.job_id
    trial.finished_at = datetime.now(UTC)
    trial.harbor_payload = {
        "trial_uri": LOCAL_URI,
        "config": {"api_key": secret, "trials_dir": "/operator/jobs/run"},
    }
    await session.flush()

    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "noop"},
        headers=as_user(RUNNER),
    )
    analysis = await session.get(TrialAnalysis, launched.json()["job_id"])
    assert analysis is not None
    job = await session.get(JobSubmission, analysis.job_id)
    assert job is not None

    job.environment = environment
    recovery_released_connection = False

    async def release_connection() -> None:
        nonlocal recovery_released_connection
        recovery_released_connection = True

    from ge_api.services import trial_analysis

    original_read_artifact = trial_analysis.read_artifact

    def read_from_the_store(resolved, name):
        # Store-nothing: the source is read file by file from its stored tree.
        """Read the artifact, asserting it comes from the stored tree."""
        assert resolved.tree is not None
        return original_read_artifact(resolved, name)

    monkeypatch.setattr(trial_analysis, "read_artifact", read_from_the_store)

    bundle_root = api_app.state.services.settings.bundle_root
    previous_entries = set(bundle_root.iterdir()) if bundle_root.exists() else set()
    if environment == "gcpbatch":

        async def publication_fails(*args, **kwargs):
            """Fail publication after scratch files exist."""
            raise OSError("publication failed")

        with monkeypatch.context() as failing_patch:
            failing_patch.setattr(
                api_app.state.services.storage, "put_dir_layered", publication_fails
            )
            with pytest.raises(OSError, match="publication failed"):
                await prepare_trial_analysis(
                    session,
                    job,
                    bundle_root=bundle_root,
                    storage=api_app.state.services.storage,
                )
        assert set(bundle_root.iterdir()) == previous_entries

    wrapper = await prepare_trial_analysis(
        session,
        job,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=api_app.state.services.storage,
        before_recovery=release_connection,
    )

    assert recovery_released_connection
    assert not (tmp_path / "analysis-source-cache").exists()
    if environment == "gcpbatch":
        from ge_core.bundle import materialise_bundle

        assert wrapper is None
        assert set(bundle_root.iterdir()) == previous_entries
        wrapper = await materialise_bundle(
            api_app.state.services.storage,
            analysis.bundle_digest,
            tmp_path / "inspect-wrapper",
        )
    assert wrapper is not None
    copied = wrapper / "environment" / "trial" / "agent" / "trajectory.json"
    assert copied.is_file()
    assert secret not in copied.read_text()
    copied_result = wrapper / "environment" / "trial" / "result.json"
    assert copied_result.is_file()
    assert secret not in copied_result.read_text()
    assert "AnalyzeResultResponse" in (wrapper / "instruction.md").read_text()

    from ge_core.bundle import bundle_path

    retained_digest = analysis.bundle_digest
    retained_path = bundle_path(
        api_app.state.services.settings.bundle_root, retained_digest
    )
    if retained_path.exists():
        shutil.rmtree(retained_path)
    job.harbor_job_config = {**job.harbor_job_config, "tasks": []}

    async def source_unavailable(*args, **kwargs):
        """A retry must use its retained bundle when source artifacts disappear."""
        raise AssertionError("retry read the source artifacts")

    with monkeypatch.context() as retry_patch:
        retry_patch.setattr(trial_analysis, "resolve_job_trial", source_unavailable)
        await prepare_trial_analysis(
            session,
            job,
            bundle_root=api_app.state.services.settings.bundle_root,
            storage=api_app.state.services.storage,
        )
    assert job.harbor_job_config["tasks"] == [{"path": f"cas:{retained_digest}"}]
    assert retained_path.exists() is (environment == "docker")
    if environment == "docker":
        assert (retained_path / "instruction.md").read_text() == (
            wrapper / "instruction.md"
        ).read_text()

    result_name = "analysis-wrapper-trial"
    result_output = tmp_path / "analysis" / "jobs" / "analysis-job"
    artifact = result_output / result_name / "artifacts" / "analysis.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(
        json.dumps(
            {
                "summary": "The retained trajectory used legitimate work.",
                "checks": {
                    "reward_hacking": {
                        "outcome": "pass",
                        "explanation": "No grading mechanism was modified.",
                    }
                },
            }
        )
    )
    stored_result = await api_app.state.services.storage.put_dir_layered(result_output)
    shutil.rmtree(result_output)
    job.output_dir = f"cas:{stored_result.digest}"
    job.status = RunStatus.SUCCEEDED
    session.add(Job(job_id=job.job_id, harbor_payload={}))
    await session.flush()
    result_trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=result_name,
        task_name="harbor/analyze",
        agent_name="nop",
        model_name="noop",
        submitted_by=RUNNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
        finished_at=datetime.now(UTC),
    )
    session.add(result_trial)
    await session.flush()

    original_put = api_app.state.services.storage.put_bytes

    async def fail_upload(*args, **kwargs):
        """Fail only Markdown publication after Harbor has produced its result."""
        raise OSError("object store unavailable")

    if upload_fails:
        monkeypatch.setattr(api_app.state.services.storage, "put_bytes", fail_upload)

    await record_trial_analysis(
        session,
        job.job_id,
        run_status=RunStatus.SUCCEEDED,
        run_error=None,
        storage=api_app.state.services.storage,
    )
    await session.refresh(analysis)
    assert analysis.analysis_trial_id == result_trial.trial_id
    assert analysis.report["summary"] == (
        "The retained trajectory used legitimate work."
    )

    assert analysis.bundle_digest is not None
    assert (analysis.report_digest is None) is upload_fails
    assert analysis.result_recorded_at is not None
    monkeypatch.setattr(api_app.state.services.storage, "put_bytes", original_put)
    assert job.harbor_job_config["tasks"][0]["path"] == f"cas:{analysis.bundle_digest}"
    report = await client.get(
        f"/trials/{trial.trial_id}/analyses/{job.job_id}/report",
        headers=as_user(RUNNER),
    )
    assert report.status_code == 200
    assert "No grading mechanism was modified." in report.text


async def test_succeeded_analysis_with_no_result_records_a_readable_error(
    client, session, corpus, tmp_path
) -> None:
    trial = corpus["benchmark_trial"]
    source_output = tmp_path / "source" / "jobs" / "source-job"
    (source_output / trial.trial_name).mkdir(parents=True)
    source = JobSubmission(
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        output_dir=str(source_output),
        harbor_job_config={},
    )
    session.add(source)
    await session.flush()
    session.add(Job(job_id=source.job_id, harbor_payload={}))
    trial.job_id = source.job_id
    trial.finished_at = datetime.now(UTC)
    await session.flush()

    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "noop"},
        headers=as_user(RUNNER),
    )
    analysis = await session.get(TrialAnalysis, launched.json()["job_id"])
    assert analysis is not None
    analysis_job = await session.get(JobSubmission, analysis.job_id)
    assert analysis_job is not None
    analysis_job.status = RunStatus.SUCCEEDED
    await session.flush()

    await record_trial_analysis(
        session,
        analysis.job_id,
        run_status=RunStatus.SUCCEEDED,
        run_error=None,
    )

    await session.refresh(analysis)
    assert analysis.result_recorded_at is not None
    assert analysis.error == (
        "analysis result invalid: expected exactly one trial, got 0"
    )
    read_back = await client.get(
        f"/trials/{trial.trial_id}/analysis", headers=as_user(RUNNER)
    )
    assert read_back.status_code == 200, read_back.text
    assert read_back.json()["status"] == "succeeded"
    assert read_back.json()["error"] == analysis.error


async def test_analysis_source_filesystem_errors_remain_retryable(
    client, session, corpus, tmp_path, api_app, monkeypatch
) -> None:
    """A storage failure leaves result recording retryable."""
    from ge_api.services import trial_analysis

    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    response = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "noop"},
        headers=as_user(RUNNER),
    )
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    job.output_dir = str(tmp_path / "analysis")
    session.add(Job(job_id=job.job_id, harbor_payload={}))
    await session.flush()
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            trial_name="analysis",
            task_name="analysis",
            agent_name="nop",
            credential_source=CredentialSource.UNKNOWN,
            submitted_by=RUNNER,
            harbor_payload={},
        )
    )
    await session.flush()

    async def fail_lookup(*args, **kwargs):
        """Model an unavailable object store after execution completes."""
        raise OSError("mount temporarily unavailable")

    monkeypatch.setattr(trial_analysis, "resolve_job_trial", fail_lookup)
    with pytest.raises(OSError, match="mount temporarily unavailable"):
        await record_trial_analysis(
            session,
            job.job_id,
            run_status=RunStatus.SUCCEEDED,
            run_error=None,
            storage=api_app.state.services.storage,
        )
    analysis = await session.get(TrialAnalysis, job.job_id)
    assert analysis.result_recorded_at is None
    assert analysis.report_digest is None


async def test_stranger_sees_scores_costs_and_agent_metadata(client, corpus) -> None:
    """Exactly what the ruling says is readable, asserted field by field.

    These four are what make a benchmark result a result. If any of them were
    redacted the endpoint would be widened in name only.
    """
    trial_id = str(corpus["benchmark_trial"].trial_id)
    body = (await client.get(f"/trials/{trial_id}", headers=as_user(STRANGER))).json()

    assert body["agent_name"] == "claude-code"
    assert body["model_name"] == "anthropic/claude-sonnet-5"
    assert body["model_provider"] == "anthropic"
    assert body["cost_usd"] == 1.25
    assert body["cost_measurement_source"] == "harbor_context"
    assert body["n_input_tokens"] == 1000
    assert body["n_output_tokens"] == 250
    assert [(r["dimension"], r["value"]) for r in body["rewards"]] == [("reward", 0.75)]


async def test_trial_detail_serves_the_criterion_evidence_behind_its_score(
    client, session, corpus
) -> None:
    """A public score includes its scrubbed, criterion-level explanation."""
    trial = corpus["benchmark_trial"]
    session.add(
        TrialCriterionResult(
            trial_id=trial.trial_id,
            dimension="mean_score",
            criterion_id="ver_grounded",
            criterion_name="states_the_governing_rule",
            score=1.0,
            weight=2.0,
            passed=True,
            raw="yes",
            reasoning="The answer cites the controlling rule.",
            description="State the governing rule",
            status="scored",
            error=None,
            attempts=1,
            kind="agent",
            judge_agent="codex",
            judge_model="gpt-5.6-terra",
        )
    )
    await session.flush()

    body = (
        await client.get(f"/trials/{trial.trial_id}", headers=as_user(STRANGER))
    ).json()

    assert body["criterion_results"] == [
        {
            "dimension": "mean_score",
            "criterion_id": "ver_grounded",
            "criterion_name": "states_the_governing_rule",
            "score": 1.0,
            "weight": 2.0,
            "passed": True,
            "raw": "yes",
            "reasoning": "The answer cites the controlling rule.",
            "description": "State the governing rule",
            "status": "scored",
            "error": None,
            "attempts": 1,
            "kind": "agent",
            "judge_agent": "codex",
            "judge_model": "gpt-5.6-terra",
        }
    ]


async def test_only_a_scored_trial_with_no_record_says_why_it_is_off_the_board(
    client, session, corpus
) -> None:
    """A scored trial names the check that kept it off the leaderboard; a void one
    names none, since the leaderboard would not count it anyway (#1777)."""
    scored: Trial = corpus["benchmark_trial"]
    scored.finished_at = datetime.now(UTC)
    scored.evaluation_config_unrecorded = "cli_version_missing"
    void = await _trial(
        session, name="void-run", task=corpus["benchmark_task"], submitted_by=RUNNER
    )
    void.finished_at = datetime.now(UTC)
    void.exception_type = "AgentTimeoutError"
    void.evaluation_config_unrecorded = "cli_version_missing"
    await session.flush()
    why = {
        "reason": "cli_version_missing",
        "text": "The CLI or its version was not recorded.",
    }
    task_id = corpus["benchmark_task"].task_id

    page = (
        await client.get(f"/trials?task_id={task_id}", headers=as_user(STRANGER))
    ).json()
    listed = {
        item["trial_id"]: item["leaderboard_unrecorded"] for item in page["items"]
    }
    details = {
        trial.trial_id: (
            await client.get(f"/trials/{trial.trial_id}", headers=as_user(STRANGER))
        ).json()["leaderboard_unrecorded"]
        for trial in (scored, void)
    }

    assert listed == {str(scored.trial_id): why, str(void.trial_id): None}
    assert details == {scored.trial_id: why, void.trial_id: None}


async def test_a_regraded_trial_leaves_its_reason_to_the_grade_that_replaced_it(
    client, session, corpus
) -> None:
    """A completed regrade replaces a scored trial on the leaderboard, so only the
    counted replacement names why it has no record (#1777, Devin review)."""
    original: Trial = corpus["benchmark_trial"]
    original.finished_at = datetime.now(UTC)
    original.evaluation_config_unrecorded = "cli_version_missing"
    task: Task = corpus["benchmark_task"]
    regrade = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=RUNNER,
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=original.trial_id,
    )
    session.add(regrade)
    await session.flush()
    session.add(Job(job_id=regrade.job_id, n_total_trials=1, harbor_payload={}))
    await session.flush()
    replacement = await _trial(session, name="regraded", task=task, submitted_by=RUNNER)
    replacement.job_id = regrade.job_id
    replacement.finished_at = datetime.now(UTC)
    replacement.evaluation_config_unrecorded = "judge_model_unnamed"
    await session.flush()

    page = (
        await client.get(f"/trials?task_id={task.task_id}", headers=as_user(STRANGER))
    ).json()
    listed = {
        item["trial_id"]: item["leaderboard_unrecorded"] for item in page["items"]
    }
    original_detail = (
        await client.get(f"/trials/{original.trial_id}", headers=as_user(STRANGER))
    ).json()
    replacement_detail = (
        await client.get(f"/trials/{replacement.trial_id}", headers=as_user(RUNNER))
    ).json()

    assert listed[str(original.trial_id)] is None
    assert original_detail["leaderboard_unrecorded"] is None
    assert replacement_detail["leaderboard_unrecorded"] == {
        "reason": "judge_model_unnamed",
        "text": "The judge's model was left to its CLI and never named.",
    }


async def test_benchmark_trial_appears_in_a_strangers_list(client, corpus) -> None:
    """And in the count, not only in the rows.

    A page filtered where the total is not renders "1-1 of 3" over one row,
    which tells the caller precisely how much they are not being shown.
    """
    page = (await client.get("/trials", headers=as_user(STRANGER))).json()
    assert page["total"] == 1
    assert _ids(page) == {str(corpus["benchmark_trial"].trial_id)}


async def test_task_id_filter_returns_a_strangers_benchmark_runs(
    client, corpus
) -> None:
    """`?task_id=` is how the task explorer's Runs section asks the question."""
    task_id = corpus["benchmark_task"].task_id
    page = (
        await client.get(f"/trials?task_id={task_id}", headers=as_user(STRANGER))
    ).json()
    assert page["total"] == 1
    assert _ids(page) == {str(corpus["benchmark_trial"].trial_id)}


async def test_analysis_eligibility_requires_a_retained_source_job(
    client, session, corpus
) -> None:
    trial = corpus["private_trial"]
    trial.finished_at = datetime.now(UTC)
    await session.flush()

    missing_job = (await client.get("/trials", headers=as_user(RUNNER))).json()["items"]
    row = next(item for item in missing_job if item["trial_id"] == str(trial.trial_id))
    assert row["can_analyze"] is False

    source = JobSubmission(
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        output_dir=None,
        harbor_job_config={},
    )
    session.add(source)
    await session.flush()
    session.add(Job(job_id=source.job_id, harbor_payload={}))
    await session.flush()
    trial.job_id = source.job_id
    await session.flush()

    null_output = (await client.get("/trials", headers=as_user(RUNNER))).json()["items"]
    row = next(item for item in null_output if item["trial_id"] == str(trial.trial_id))
    assert row["can_analyze"] is False

    source.output_dir = "/retained/jobs/source"
    await session.flush()
    retained = (await client.get("/trials", headers=as_user(RUNNER))).json()["items"]
    row = next(item for item in retained if item["trial_id"] == str(trial.trial_id))
    assert row["can_analyze"] is True

    await session.delete(source)
    await session.flush()
    deleted_job = (await client.get("/trials", headers=as_user(RUNNER))).json()["items"]
    row = next(item for item in deleted_job if item["trial_id"] == str(trial.trial_id))
    assert row["can_analyze"] is False


# --------------------------------------------------------------------------
# what did not widen
# --------------------------------------------------------------------------


async def test_private_tasks_trial_is_still_refused(client, corpus) -> None:
    """404, not 403: a stranger must not learn the trial exists."""
    trial_id = str(corpus["private_trial"].trial_id)
    response = await client.get(f"/trials/{trial_id}", headers=as_user(STRANGER))
    assert response.status_code == 404, response.text

    page = (await client.get("/trials", headers=as_user(STRANGER))).json()
    assert trial_id not in _ids(page)


async def test_a_trial_with_no_task_is_still_own_only(client, corpus) -> None:
    """`Trial.task_id` is nullable, and null inherits no visibility.

    An `EXISTS` matches nothing for a null `task_id`, which is the safe
    direction -- a join written as an outer one would have made every
    unindexed trial public.
    """
    trial_id = str(corpus["orphan_trial"].trial_id)
    assert (
        await client.get(f"/trials/{trial_id}", headers=as_user(STRANGER))
    ).status_code == 404
    assert (
        await client.get(f"/trials/{trial_id}", headers=as_user(RUNNER))
    ).status_code == 200


async def test_the_owner_still_sees_everything(client, corpus) -> None:
    """The widening added a disjunct; it did not replace the original one."""
    page = (await client.get("/trials", headers=as_user(RUNNER))).json()
    assert page["total"] == 3
    assert _ids(page) == {
        str(corpus["benchmark_trial"].trial_id),
        str(corpus["private_trial"].trial_id),
        str(corpus["orphan_trial"].trial_id),
    }


async def test_rewards_route_follows_the_same_rule(client, corpus) -> None:
    """`/trials/{id}/rewards` shares `_get_visible_trial`, so it moves together.

    It reached the old rule through the same helper and would silently keep the
    old one if the helper had been bypassed rather than changed.
    """
    benchmark = str(corpus["benchmark_trial"].trial_id)
    private = str(corpus["private_trial"].trial_id)
    assert (
        await client.get(f"/trials/{benchmark}/rewards", headers=as_user(STRANGER))
    ).status_code == 200
    assert (
        await client.get(f"/trials/{private}/rewards", headers=as_user(STRANGER))
    ).status_code == 404


# --------------------------------------------------------------------------
# redaction -- what a stranger reads, not just whether
# --------------------------------------------------------------------------


async def test_a_strangers_view_withholds_the_operators_filesystem(
    client, corpus
) -> None:
    """**The disclosure half of the ruling, decided narrowly.**

    `trial_uri` is an absolute path into the machine that ran the trial and
    `harbor_payload` embeds it alongside the full run config. Neither is part
    of what makes a benchmark result meaningful, and the scrubber does not
    touch them -- it masks credentials by shape, by design.
    """
    trial_id = str(corpus["benchmark_trial"].trial_id)
    body = (await client.get(f"/trials/{trial_id}", headers=as_user(STRANGER))).json()

    assert body["redacted"] is True
    assert body["trial_uri"] is None
    assert body["submitted_by"] is None
    assert body["harbor_payload"] == {}
    # The strongest form of the assertion: the operator's home directory must
    # not appear anywhere in the response, under any field name. A field added
    # later that reintroduces the path fails here without anyone remembering
    # to extend REDACTED_FIELDS.
    assert "/Users/" not in json.dumps(body)


async def test_the_owner_still_gets_the_whole_document(client, corpus) -> None:
    """Redaction is about the reader, not about the record.

    Without this, "redact the payload" and "stop storing the payload" would
    pass the same tests.
    """
    trial_id = str(corpus["benchmark_trial"].trial_id)
    body = (await client.get(f"/trials/{trial_id}", headers=as_user(RUNNER))).json()

    assert body["redacted"] is False
    assert body["trial_uri"] == LOCAL_URI
    assert body["submitted_by"] == RUNNER
    assert body["harbor_payload"]["config"]["trials_dir"] == "jobs/run"


async def test_admins_read_unredacted(client, corpus) -> None:
    """An admin who cannot see where a trial ran cannot debug the run.

    They already bypass every other read rule in `services.visibility`, so
    carving them out here would be the inconsistency, not the rule.
    """
    trial_id = str(corpus["benchmark_trial"].trial_id)
    body = (await client.get(f"/trials/{trial_id}", headers=as_user(ADMIN))).json()
    assert body["redacted"] is False
    assert body["trial_uri"] == LOCAL_URI


async def test_admins_cannot_retry_grading_for_another_users_trial(
    client, session, corpus, tmp_path
) -> None:
    trial: Trial = corpus["benchmark_trial"]  # type: ignore[assignment]
    source = JobSubmission(
        submitted_by=RUNNER,
        task_id=trial.task_id,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        harbor_job_config={},
        output_dir=str(tmp_path / "retained"),
    )
    session.add(source)
    await session.flush()
    session.add(Job(job_id=source.job_id, harbor_payload={}, n_total_trials=1))
    await session.flush()
    trial.job_id = source.job_id
    trial.exception_type = "VerifierTimeoutError"
    trial.harbor_payload = {"agent_result": {"completed": True}}
    await session.flush()

    detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(ADMIN))
    retry = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(ADMIN)
    )

    assert detail.status_code == 200
    assert detail.json()["grading_retryable"] is False
    assert detail.json()["grading_retry_job_id"] is None
    assert retry.status_code == 404


async def test_the_list_redacts_too(client, corpus) -> None:
    """The list and the detail must not disagree about what is public.

    They are two call sites of one projection precisely so this cannot drift;
    the test exists because "one of the two forgot" is the failure that would
    otherwise ship silently.
    """
    page = (await client.get("/trials", headers=as_user(STRANGER))).json()
    row = page["items"][0]
    assert row["redacted"] is True
    assert row["trial_uri"] is None
    assert row["submitted_by"] is None
    # And the promoted metrics survived redaction.
    assert row["cost_usd"] == 1.25
    assert row["agent_name"] == "claude-code"


async def test_an_unknown_trial_is_404_for_everyone(client, corpus) -> None:
    for who in (RUNNER, STRANGER, ADMIN):
        assert (
            await client.get(f"/trials/{uuid4()}", headers=as_user(who))
        ).status_code == 404


def test_the_redacted_field_list_is_stated_once() -> None:
    """The list and detail routes read one constant, not two literals."""
    from ge_api.services.trial_projection import REDACTED_FIELDS

    assert set(REDACTED_FIELDS) == {"trial_uri", "submitted_by"}


async def test_visibility_change_moves_trial_visibility_with_it(
    client, session, corpus
) -> None:
    """The rule reads `tasks.visibility` live, rather than copying it.

    Demoting a task from `benchmark` withdraws its trials in the same act.
    A rule that snapshotted visibility onto the trial at ingest would pass
    every other test here and fail this one.
    """
    task: Task = corpus["benchmark_task"]  # type: ignore[assignment]
    trial_id = str(corpus["benchmark_trial"].trial_id)
    assert (
        await client.get(f"/trials/{trial_id}", headers=as_user(STRANGER))
    ).status_code == 200

    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert (
        await client.get(f"/trials/{trial_id}", headers=as_user(STRANGER))
    ).status_code == 404


async def test_a_published_tasks_trials_are_public_like_its_runs(
    client, session, users
) -> None:
    """The run predicate and the trial predicate name the same public set.

    Added with PR 102 (Devin): `job_visible_to` gained the listed+accepted
    class first, which let a stranger see a published task's run rows while
    every trial id on them 404'd — and traces follow run visibility by the
    principal's ruling 7, so the trial page was the one closed door in an
    otherwise open corridor.
    """
    from uuid import uuid4

    from ge_api.db.tables import Task, Trial
    from ge_core.models.market import CredentialSource
    from ge_core.models.review import ReviewState
    from ge_core.models.task import TaskVisibility

    task = Task(
        org="acme",
        name=f"published-{uuid4().hex[:8]}",
        version=1,
        digest="sha256:" + "d" * 64,
        contributor_id="dev-contributor",
        title="Published task",
        domain="office",
        visibility=TaskVisibility.LISTED,
        state=ReviewState.ACCEPTED,
    )
    session.add(task)
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        task_id=task.task_id,
        trial_name="t-published",
        task_name=f"{task.org}/{task.name}",
        agent_name="claude-code",
        submitted_by="dev-contributor",
        harbor_payload={},
        credential_source=CredentialSource.UNKNOWN,
    )
    session.add(trial)
    await session.commit()

    # Any authenticated stranger reads it, redacted.
    stranger = await client.get(
        f"/trials/{trial.trial_id}", headers={"X-Dev-User": "dev-lab"}
    )
    assert stranger.status_code == 200, stranger.text
    assert stranger.json()["redacted"] is True


async def test_failed_only_surfaces_a_classified_attempt_failure(
    client, session, corpus
) -> None:
    """A 166 attempt failure records no exception_type; `failed_only` must still
    return it, matched on the structured attempt outcome."""
    trial = corpus["benchmark_trial"]
    assert trial.exception_type is None
    before = (
        await client.get("/trials?failed_only=true", headers=as_user(STRANGER))
    ).json()
    assert before["total"] == 0

    trial.harbor_payload = {**trial.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await session.flush()

    after = (
        await client.get("/trials?failed_only=true", headers=as_user(STRANGER))
    ).json()
    assert after["total"] == 1
    assert _ids(after) == {str(trial.trial_id)}


@pytest.mark.parametrize("owner", [RUNNER, ADMIN])
@pytest.mark.parametrize("surface", ["payload", "analysis"])
async def test_owner_deleted_trial_keeps_audit_without_result_or_analysis(
    client, session, corpus, monkeypatch, tmp_path, surface, owner
):
    """Deletion withholds the Harbor result and disables analysis in both views."""
    from harbor.models.trial.result import TrialResult

    from ge_api.services import owned_run_deletion

    trial = corpus["private_trial"]
    source = JobSubmission(
        submitted_by=owner,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        environment="docker",
        output_dir=str(tmp_path / "retained"),
        harbor_job_config={},
    )
    session.add(source)
    await session.flush()
    session.add(Job(job_id=source.job_id, harbor_payload={}))
    trial.job_id = source.job_id
    trial.submitted_by = owner
    trial.finished_at = datetime.now(UTC)
    payload = TrialResult.model_validate(
        {
            "id": str(trial.trial_id),
            "task_name": trial.task_name,
            "trial_name": trial.trial_name,
            "trial_uri": LOCAL_URI,
            "task_id": {"path": "/tasks/private"},
            "task_checksum": trial.task_digest,
            "config": {"task": {"path": "/tasks/private"}, "agent": {"name": "nop"}},
            "agent_info": {"name": "nop", "version": "1"},
            "verifier_result": {"rewards": {"reward": 0.75}},
        }
    ).model_dump(mode="json")
    trial.harbor_payload = payload
    await session.flush()

    async def no_files(*args):
        """Exercise deletion transactions without external cleanup."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", no_files)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", no_files)
    path = f"/trials/{trial.trial_id}"
    before = await client.get(path, headers=as_user(owner))
    assert before.status_code == 200
    assert before.json()["harbor_payload"]["verifier_result"]["rewards"] == {
        "reward": 0.75
    }
    assert before.json()["can_analyze"] is True
    preview = await client.post(
        "/runs/delete/preview",
        json={"job_ids": [str(source.job_id)]},
        headers=as_user(owner),
    )
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        "/runs/delete",
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(owner),
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted_job_ids"] == [str(source.job_id)]
    after = await client.get(path, headers=as_user(owner))
    if owner == RUNNER:
        assert after.status_code == 404
        listed = await client.get("/trials", headers=as_user(owner))
        assert str(trial.trial_id) not in _ids(listed.json())
        return
    assert after.status_code == 200
    assert after.json()["trial_id"] == str(trial.trial_id)
    assert after.json()["cost_usd"] == before.json()["cost_usd"]
    if surface == "payload":
        assert after.json()["harbor_payload"] == {}
        assert after.json()["rewards"] == []
        await session.refresh(trial)
        assert trial.harbor_payload == payload
    else:
        assert after.json()["can_analyze"] is False
        listed = await client.get("/trials", headers=as_user(owner))
        row = next(
            item
            for item in listed.json()["items"]
            if item["trial_id"] == str(trial.trial_id)
        )
        assert row["can_analyze"] is False


async def test_analysis_defaults_and_timestamped_history(
    client, session, corpus, tmp_path, api_app, monkeypatch
):
    """A finished analysis permits another run and remains individually readable."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    trial.agent_name = "nop"
    trial.model_name = "test/model"
    await session.flush()
    url = f"/trials/{trial.trial_id}"
    first = await client.post(f"{url}/analyze", json={}, headers=as_user(RUNNER))
    assert first.status_code == 202, first.text
    repeated = await client.post(f"{url}/analyze", json={}, headers=as_user(RUNNER))
    assert repeated.json()["job_id"] == first.json()["job_id"]
    job = await session.get(JobSubmission, UUID(first.json()["job_id"]))
    job.status = RunStatus.SUCCEEDED
    analysis = await session.get(TrialAnalysis, job.job_id)
    analysis.report = {"summary": "Original result", "checks": {}}
    analysis.result_recorded_at = datetime.now(UTC)
    await session.flush()
    second = await client.post(f"{url}/analyze", json={}, headers=as_user(RUNNER))
    assert second.status_code == 202, second.text
    assert second.json()["job_id"] != first.json()["job_id"]
    history = await client.get(f"{url}/analyses", headers=as_user(RUNNER))
    assert history.status_code == 200, history.text
    assert len(history.json()["items"]) == 2
    assert history.json()["items"][0]["created_at"]
    from contextlib import contextmanager

    original_reader = api_app.state.services.storage.open_reader
    read_sizes = []

    @contextmanager
    def bounded_reader(*args, **kwargs):
        """Assert the download never requests the entire blob at once."""
        with original_reader(*args, **kwargs) as stream:

            class Reader:
                """A read-size probe around the real verified stream."""

                def read(self, size=-1):
                    """Track requested chunks without changing their contents."""
                    read_sizes.append(size)
                    return stream.read(size)

            yield Reader()

    monkeypatch.setattr(api_app.state.services.storage, "open_reader", bounded_reader)
    report = await client.get(
        f"{url}/analyses/{job.job_id}/report", headers=as_user(RUNNER)
    )
    assert report.status_code == 200, report.text
    assert "Original result" in report.text
    assert read_sizes and all(0 < size <= 65536 for size in read_sizes)
    assert "text/markdown" in report.headers["content-type"]
    forbidden = await client.get(
        f"{url}/analyses/{job.job_id}/report", headers=as_user(STRANGER)
    )
    assert forbidden.status_code in (403, 404)

    for suffix in ("", "/report"):
        mismatched = await client.get(
            f"/trials/{corpus['benchmark_trial'].trial_id}/analyses/{job.job_id}{suffix}",
            headers=as_user(RUNNER),
        )
        assert mismatched.status_code == 404


@pytest.mark.parametrize("funding", ["platform", "byo_api_key"])
async def test_analysis_rebuilds_gateway_route(
    client, session, corpus, tmp_path, api_app, funding
):
    """A retained route admits fresh analysis without borrowing an old job token."""
    from dataclasses import replace

    from test_jobs_api import (
        _RecordingGatewayRouteLifecycle,
        _with_deepseek_byok,
        _with_gateway_registry,
    )

    from ge_api.deps import get_harness_registry
    from ge_api.services.jobs import _litellm_byok_intent

    trial = corpus["private_trial"]
    source = await _retain(session, trial, tmp_path)
    trial.agent_name = "goose"
    trial.model_name = "deepseek/deepseek-flash"
    if funding == "byo_api_key":
        credential = await _with_deepseek_byok(api_app, session, tmp_path)
        registry = await api_app.dependency_overrides[get_harness_registry]()
        intent = await _litellm_byok_intent(
            session,
            api_app.state.services.gateway_route_lifecycle,
            registry,
            api_app.state.model_catalogs,
            job_id=source.job_id,
            submitted_by=RUNNER,
            credential_id=credential.credential_id,
            targets=(),
            agents=["goose"],
            models=[trial.model_name],
            self_hosted={},
            judge_selector=None,
            judge_credential_id=None,
        )
        source.gateway_route = intent.route_row(job_id=source.job_id)
    else:
        api_app.state.services = replace(
            api_app.state.services,
            gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
        )
        _with_gateway_registry(api_app, smoke_proven=True)
        source.gateway_route = JobGatewayRoute(
            gateway_id="https://gateway.example",
            key_alias=f"ge-job-{source.job_id}",
            model=trial.model_name,
            protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
            secret_ref=f"secret://source/{source.job_id}",
            token_id="expired-source-token",
        )
    await session.flush()
    refused = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"model": "another-model"},
        headers=as_user(RUNNER),
    )
    assert refused.status_code == 409, refused.text
    assert "retained model" in refused.text
    response = await client.post(
        f"/trials/{trial.trial_id}/analyze", json={}, headers=as_user(RUNNER)
    )
    assert response.status_code == 202, response.text
    job = await session.get(
        JobSubmission,
        UUID(response.json()["job_id"]),
        options=[sa.orm.selectinload(JobSubmission.gateway_route)],
    )
    route = job.gateway_route
    assert route is not None
    assert route.job_id != source.job_id
    assert route.token_id is None
    assert route.secret_ref != source.gateway_route.secret_ref
    assert route.model == "deepseek/deepseek-flash"
    assert route.funding_route == funding
    assert route.judge_model is None
    assert "gateway_channel" in job.harbor_job_config
    assert not api_app.state.services.gateway_route_lifecycle.prepared


@pytest.mark.parametrize("terminal", [RunStatus.FAILED, RunStatus.CANCELLED])
async def test_analysis_reruns_after_unsuccessful_attempt(
    client, session, corpus, tmp_path, terminal
):
    """A terminal failure remains in history and cannot block another analysis."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    first = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "noop"},
        headers=as_user(RUNNER),
    )
    job = await session.get(JobSubmission, UUID(first.json()["job_id"]))
    job.status = terminal
    job.last_error = "original failure" if terminal is RunStatus.FAILED else None
    await session.flush()
    second = await client.post(
        f"/trials/{trial.trial_id}/analyze", json={}, headers=as_user(RUNNER)
    )
    assert second.status_code == 202, second.text
    assert second.json()["job_id"] != first.json()["job_id"]
    old = await client.get(
        f"/trials/{trial.trial_id}/analyses/{job.job_id}", headers=as_user(RUNNER)
    )
    assert old.json()["status"] == terminal.value
    assert old.json()["error"] == job.last_error


async def test_analysis_defaults_belong_to_the_requesting_user(
    client, session, corpus, tmp_path
):
    """An owner's defaults cannot be replaced by an admin's previous analysis."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    trial.agent_name, trial.model_name = "nop", "source-model"
    await session.flush()
    first = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "admin-model"},
        headers=as_user(ADMIN),
    )
    assert first.status_code == 202, first.text
    job = await session.get(JobSubmission, UUID(first.json()["job_id"]))
    job.status = RunStatus.SUCCEEDED
    await session.flush()
    rerun = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={},
        headers=as_user(RUNNER),
    )
    assert rerun.status_code == 202, rerun.text
    assert rerun.json()["model"] == "source-model"


async def test_analysis_changed_agent_does_not_inherit_source_credential(
    client, session, corpus, tmp_path, monkeypatch
):
    """A changed harness selects its own credential rather than borrowing one."""
    from types import SimpleNamespace

    from ge_api.services import trial_analysis

    trial = corpus["private_trial"]
    source = await _retain(session, trial, tmp_path)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "source_key",
            "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8,
        },
        headers=as_user(RUNNER),
    )
    credential_id = UUID(credential.json()["credential_id"])
    source.credentials = [
        JobCredential(role=CredentialRole.AGENT, credential_id=credential_id)
    ]
    await session.flush()
    seen = []

    async def select(session, **kwargs):
        """Observe credential defaulting at the existing selection boundary."""
        seen.append(kwargs["agent_credential_id"])
        return {CredentialRole.AGENT: SimpleNamespace(credential_id=credential_id)}

    monkeypatch.setattr(trial_analysis, "select_credentials_for_job", select)
    response = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "goose",
            "model": trial.model_name,
        },
        headers=as_user(RUNNER),
    )
    assert response.status_code == 202, response.text
    assert seen == [None]


async def test_analysis_spend_refusal_creates_no_attempt(
    client, session, corpus, tmp_path, api_app, monkeypatch
):
    """Admission refuses exhausted spend before creating a durable analysis."""
    from ge_core.ports.meter import CeilingDecision

    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)

    async def refuse(**kwargs):
        """Return the cost-meter's normal exhausted-balance decision."""
        return CeilingDecision(
            allowed=False, estimated_usd=0, reason="balance exhausted"
        )

    monkeypatch.setattr(api_app.state.services.meter, "check_ceiling", refuse)
    response = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={
            "agent": "nop",
            "model": "noop",
        },
        headers=as_user(RUNNER),
    )
    assert response.status_code == 402, response.text
    assert "balance exhausted" in response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(TrialAnalysis)) == 0
    )


def test_analysis_report_openapi_matches_markdown(api_app):
    """Generated clients see the download's actual media type."""
    response = api_app.openapi()["paths"][
        "/trials/{trial_id}/analyses/{analysis_id}/report"
    ]["get"]["responses"]["200"]
    assert set(response["content"]) == {"text/markdown"}


async def _gateway_analysis_source(session, corpus, tmp_path, api_app, *, byok=False):
    """Retain a source with a production-shaped platform or BYOK route."""
    from dataclasses import replace

    from test_jobs_api import (
        _RecordingGatewayRouteLifecycle,
        _with_deepseek_byok,
        _with_gateway_registry,
    )

    trial = corpus["private_trial"]
    source = await _retain(session, trial, tmp_path)
    trial.agent_name = "goose"
    trial.model_name = "deepseek/deepseek-flash"
    credential = await _with_deepseek_byok(api_app, session, tmp_path) if byok else None
    if not byok:
        api_app.state.services = replace(
            api_app.state.services,
            gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
        )
        _with_gateway_registry(api_app, smoke_proven=True)
    if not credential:
        source.gateway_route = JobGatewayRoute(
            gateway_id="https://gateway.example",
            key_alias=f"ge-job-{source.job_id}",
            model=trial.model_name,
            protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
            secret_ref=f"secret://source/{source.job_id}",
            funding_route="byo_api_key" if byok else "platform",
            credential_id=credential.credential_id if credential else None,
            provider=credential.provider if credential else None,
        )
    if credential:
        from ge_api.deps import get_harness_registry
        from ge_api.services.jobs import _litellm_byok_intent

        intent = await _litellm_byok_intent(
            session,
            api_app.state.services.gateway_route_lifecycle,
            await api_app.dependency_overrides[get_harness_registry](),
            api_app.state.model_catalogs,
            job_id=source.job_id,
            submitted_by=RUNNER,
            credential_id=credential.credential_id,
            targets=(),
            agents=["goose"],
            models=[trial.model_name],
            self_hosted={},
            judge_selector=None,
            judge_credential_id=None,
        )
        source.gateway_route = intent.route_row(job_id=source.job_id)
    await session.flush()
    return trial, source, credential


async def test_gateway_readiness_exposes_replacement_byok_key(
    client, session, corpus, tmp_path, api_app
):
    """Revoked source keys can be repaired with a caller-owned replacement."""
    from ge_api.services.credentials import register_credential
    from ge_core.models.credential import CredentialKind, CredentialProvider

    trial, _, old = await _gateway_analysis_source(
        session, corpus, tmp_path, api_app, byok=True
    )
    old.revoked_at = datetime.now(UTC)
    replacement = await register_credential(
        session,
        api_app.state.services.secrets,
        user_id=RUNNER,
        provider=CredentialProvider.DEEPSEEK,
        kind=CredentialKind.API_KEY,
        label="replacement",
        secret="sk-deepseek-replacement-A9x_Kd3Qw8Ex2m",
        salt="replacement",
    )
    await session.flush()
    readiness = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert readiness.status_code == 200
    assert readiness.json()["credential_required"] is True
    assert [c["credential_id"] for c in readiness.json()["credential_options"]] == [
        str(replacement.credential_id)
    ]
    assert readiness.json()["preselected_credential_id"] == str(
        replacement.credential_id
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"credential_id": str(replacement.credential_id)},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 202, response.text


async def test_gateway_active_analysis_rejects_changed_credential(
    client, session, corpus, tmp_path, api_app
):
    """An explicit key change cannot silently reuse another key on an active job."""
    trial, _, credential = await _gateway_analysis_source(
        session, corpus, tmp_path, api_app, byok=True
    )
    url = f"/trials/{trial.trial_id}/analyze"
    response = await client.post(url, json={}, headers=as_user(RUNNER))
    assert response.status_code == 202, response.text
    conflict = await client.post(
        url, json={"credential_id": str(uuid4())}, headers=as_user(RUNNER)
    )
    assert conflict.status_code == 409
    assert "different credential" in conflict.text
    for payload in ({}, {"credential_id": str(credential.credential_id)}):
        reused = await client.post(url, json=payload, headers=as_user(RUNNER))
        assert reused.status_code == 202
        assert reused.json()["job_id"] == response.json()["job_id"]


async def test_gateway_readiness_requires_available_lifecycle(
    client, session, corpus, tmp_path, api_app
):
    """Readiness reports an unavailable gateway before launch."""
    from dataclasses import replace

    trial, _, _ = await _gateway_analysis_source(session, corpus, tmp_path, api_app)
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=None
    )
    response = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert response.status_code == 200
    assert response.json()["runnable"] is False
    assert response.json()["blocked_code"] == "unsupported_route"
    assert "gateway is unavailable" in response.json()["blocked_reason"]


async def test_platform_analysis_estimate_enforces_real_ceiling(
    client, session, corpus, tmp_path, api_app, monkeypatch
):
    """A zero balance refuses analysis using the actual ceiling decision."""
    from ge_core.ports.meter import SpendCeiling

    trial, _, _ = await _gateway_analysis_source(session, corpus, tmp_path, api_app)
    estimates = []

    async def check(**kwargs):
        """Exercise the real ceiling rule and record its estimate."""
        estimates.append(kwargs["estimated_usd"])
        return SpendCeiling(user_id=RUNNER, balance_usd=0).check(
            estimated_usd=kwargs["estimated_usd"]
        )

    monkeypatch.setattr(api_app.state.services.meter, "check_ceiling", check)
    response = await client.post(
        f"/trials/{trial.trial_id}/analyze", json={}, headers=as_user(RUNNER)
    )
    assert response.status_code == 402, response.text
    assert estimates == [1.5]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(TrialAnalysis)) == 0
    )
    assert not api_app.state.services.gateway_route_lifecycle.prepared


async def test_platform_analysis_persists_estimate_before_active_reuse(
    client, session, corpus, tmp_path, api_app, monkeypatch
):
    """A fresh analysis reserves its estimate; active reuse does not admit again."""
    from ge_core.ports.meter import SpendCeiling

    trial, _, _ = await _gateway_analysis_source(session, corpus, tmp_path, api_app)
    estimates = []

    async def check(**kwargs):
        """Exercise the real ceiling rule and record its estimate."""
        estimates.append(kwargs["estimated_usd"])
        return SpendCeiling(user_id=RUNNER, balance_usd=2).check(
            estimated_usd=kwargs["estimated_usd"]
        )

    monkeypatch.setattr(api_app.state.services.meter, "check_ceiling", check)
    url = f"/trials/{trial.trial_id}/analyze"
    response = await client.post(url, json={}, headers=as_user(RUNNER))
    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job.estimated_usd == 1.5
    reused = await client.post(url, json={}, headers=as_user(RUNNER))
    assert reused.json()["job_id"] == str(job.job_id)
    assert estimates == [1.5]


async def test_analysis_retains_legacy_self_hosted_alias(
    client, session, corpus, tmp_path, api_app, monkeypatch
):
    """Legacy aliases use self-hosted proof and retain their route on analysis."""
    from test_self_hosted_run_api import _registry

    from ge_api.services import jobs

    trial, source, _ = await _gateway_analysis_source(
        session, corpus, tmp_path, api_app
    )
    alias = "sh-00000000-legacy-model"
    trial.model_name = source.gateway_route.model = alias
    _registry(api_app)
    readmissions = []

    async def readmit(session, route, **kwargs):
        """Record retained alias admission separately from transport proof."""
        readmissions.append((route.model, kwargs))

    monkeypatch.setattr(jobs, "_readmit_self_hosted_route", readmit)
    await session.flush()
    response = await client.post(
        f"/trials/{trial.trial_id}/analyze", json={}, headers=as_user(RUNNER)
    )
    assert response.status_code == 202, response.text
    job = await session.get(
        JobSubmission,
        UUID(response.json()["job_id"]),
        options=[sa.orm.selectinload(JobSubmission.gateway_route)],
    )
    assert job.gateway_route.model == alias
    assert job.harbor_job_config["agents"][0]["model_name"].endswith(alias)
    assert readmissions == [(alias, {"user_id": RUNNER, "agent_only": True})]


async def test_report_download_commits_and_releases_session_before_stream(
    client, session, corpus, tmp_path, api_app, monkeypatch
):
    """Lazy report retention commits before a download releases its connection."""
    from ge_api.routers import trials as routes

    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "noop"},
        headers=as_user(RUNNER),
    )
    analysis = await session.get(TrialAnalysis, UUID(launched.json()["job_id"]))
    analysis.report = {"summary": "retained report"}
    await session.flush()
    calls = []

    async def visible(*args):
        """Supply the already-authorized report for the download lifecycle check."""
        return analysis

    class RequestSession:
        """Track transaction release around a real session."""

        def __getattr__(self, name):
            """Forward reads and writes to the fixture transaction."""
            return getattr(session, name)

        async def commit(self):
            """Commit lazy retention before releasing the connection."""
            assert analysis.report_digest is not None
            await session.commit()
            calls.append("commit")

        async def close(self):
            """Release the session before any response bytes are consumed."""
            await session.close()
            calls.append("close")

    monkeypatch.setattr(routes, "_visible_analysis", visible)
    response = await routes.get_trial_analysis_report(
        principal=None,
        session=RequestSession(),
        services=api_app.state.services,
        trial_id=trial.trial_id,
        analysis_id=analysis.job_id,
    )
    assert calls == ["commit", "close"]
    assert not session.in_transaction()
    body = b"".join([chunk async for chunk in response.body_iterator])
    assert b"retained report" in body
    saved = await session.get(TrialAnalysis, analysis.job_id)
    assert saved.report_digest is not None


async def test_readiness_repairs_the_callers_previous_analysis_target(
    client, session, corpus, tmp_path
):
    """Repair choices follow the inherited analysis harness instead of the source."""
    trial = corpus["private_trial"]
    await _retain(session, trial, tmp_path)
    trial.agent_name, trial.model_name = "nop", "source-model"
    previous = JobSubmission(
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        kind="trial_analyze",
    )
    session.add(previous)
    await session.flush()
    session.add(
        TrialAnalysis(
            job_id=previous.job_id,
            source_trial_id=trial.trial_id,
            agent="claude-code",
            model="anthropic/claude-sonnet-5",
        )
    )
    await session.flush()
    key = await client.post(
        "/settings/credentials",
        headers=as_user(RUNNER),
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "replacement",
            "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8,
        },
    )
    assert key.status_code == 201, key.text
    readiness = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(RUNNER)
    )
    assert readiness.status_code == 200
    assert readiness.json()["agent"] == "claude-code"
    assert readiness.json()["model"] == "anthropic/claude-sonnet-5"
    assert [c["credential_id"] for c in readiness.json()["credential_options"]] == [
        key.json()["credential_id"]
    ]
    response = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        headers=as_user(RUNNER),
        json={"credential_id": key.json()["credential_id"]},
    )
    assert response.status_code == 202, response.text
    assert response.json()["agent"] == "claude-code"
    other = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user(ADMIN)
    )
    assert other.json()["agent"] == "nop"


async def test_gateway_readiness_applies_owner_key_spend_permission(
    client, session, corpus, tmp_path, api_app
):
    """A hosted administrator cannot spend an owner's platform key via Analyze."""
    from test_jobs_api import _hosted

    trial, _, _ = await _gateway_analysis_source(session, corpus, tmp_path, api_app)
    _hosted(api_app)
    response = await client.get(
        f"/trials/{trial.trial_id}/analysis-readiness", headers=as_user("dev-dev")
    )
    assert response.status_code == 200
    assert response.json()["runnable"] is False
    assert response.json()["blocked_code"] == "unsupported_route"
    assert "owner" in response.json()["blocked_reason"]


async def test_analysis_changed_gateway_harness_uses_its_proven_protocol(
    client, session, corpus, tmp_path, api_app
):
    """A changed analyzer uses its proven protocol and preserves the source route."""
    from dataclasses import replace

    from test_jobs_api import _RecordingGatewayRouteLifecycle, _with_gateway_registry

    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="claude-code")
    lifecycle = _RecordingGatewayRouteLifecycle()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=lifecycle
    )
    trial = corpus["private_trial"]
    source = await _retain(session, trial, tmp_path)
    trial.agent_name = "goose"
    trial.model_name = "openrouter/inclusionai/ling-3.0-flash-fin:free"
    source.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{source.job_id}",
        model=trial.model_name,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        token_id=None,
        secret_ref=lifecycle.secret_ref(source.job_id),
    )
    await session.flush()
    response = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "claude-code", "model": trial.model_name},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 202, response.text
    analysis_job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert (
        analysis_job.gateway_route.protocol
        == GatewayProtocol.ANTHROPIC_COMPATIBLE.value
    )
    assert analysis_job.gateway_route.model == trial.model_name
    from ge_api.deps import get_harness_registry

    registry = await api_app.dependency_overrides[get_harness_registry]()
    proof = registry.platform_litellm_plan(("claude-code",), trial.model_name)
    assert (
        analysis_job.harbor_job_config["gateway_channel"]
        == proof.delivery().as_mapping()
    )
    assert analysis_job.harbor_job_config["agents"] == [
        {"name": "claude-code", "model_name": proof.harbor_model}
    ]
    await session.refresh(source.gateway_route)
    assert source.gateway_route.protocol == GatewayProtocol.OPENAI_COMPATIBLE.value


@pytest.mark.parametrize(
    "source_agent,target_agent", [("goose", "claude-code"), ("claude-code", "goose")]
)
@pytest.mark.parametrize("top_k", [False, True])
async def test_analysis_protocol_switch_readmits_self_hosted_sampling(
    client,
    session,
    corpus,
    tmp_path,
    api_app,
    users,
    bundle_storage,
    source_agent,
    target_agent,
    top_k,
):
    """A new protocol must still reproduce the self-hosted sampling snapshot."""
    from contextlib import contextmanager

    from test_self_hosted_run_api import (
        _connected_endpoint,
        _failed_self_hosted_job,
        _registry,
        _set_sampling,
        wired,
    )
    from test_self_hosted_run_api import (
        task as endpoint_task,
    )

    with contextmanager(wired.__wrapped__)(api_app, tmp_path):
        _registry(api_app, self_hosted_harness=(source_agent, target_agent))
        endpoint = await _connected_endpoint(client, api_app)
        alias = endpoint["models"][0]["gateway_alias"]
        sampling = {"temperature": 0.6, **({"top_k": 20} if top_k else {})}
        saved = await _set_sampling(client, endpoint, alias, sampling)
        assert saved.status_code == 200, saved.text
        task = await endpoint_task.__wrapped__(session, users, bundle_storage, tmp_path)
        source = await _failed_self_hosted_job(
            client, session, task, alias, harness=source_agent
        )
        session.add(Job(job_id=source.job_id, harbor_payload={}))
        await session.flush()
        route = source.gateway_route
        source_protocol = route.protocol
        source_sampling = dict(route.model_sampling)
        assert source_sampling == (
            {"temperature": 0.6} if source_agent == "claude-code" else sampling
        )
        trial = corpus["private_trial"]
        trial.job_id = source.job_id
        trial.agent_name = source_agent
        trial.model_name = f"openai/{alias}"
        trial.finished_at = datetime.now(UTC)
        retained = tmp_path / "retained-source"
        (retained / trial.trial_name).mkdir(parents=True)
        source.output_dir = str(retained)
        await session.flush()
        response = await client.post(
            f"/trials/{trial.trial_id}/analyze",
            json={"agent": target_agent, "model": trial.model_name},
            headers=as_user(RUNNER),
        )
        if top_k:
            assert response.status_code == 409, response.text
            assert "sampling changed" in response.json()["detail"]["message"]
            assert (
                await session.scalar(
                    sa.select(sa.func.count())
                    .select_from(TrialAnalysis)
                    .where(TrialAnalysis.source_trial_id == trial.trial_id)
                )
                == 0
            )
        else:
            assert response.status_code == 202, response.text
            analysis_job = await session.get(
                JobSubmission, UUID(response.json()["job_id"])
            )
            expected = (
                GatewayProtocol.ANTHROPIC_COMPATIBLE
                if target_agent == "claude-code"
                else GatewayProtocol.OPENAI_COMPATIBLE
            )
            assert analysis_job.gateway_route.protocol == expected.value
            assert analysis_job.gateway_route.model_sampling == source_sampling
        await session.refresh(route)
        assert route.protocol == source_protocol
        assert route.model_sampling == source_sampling


@pytest.mark.parametrize("effort", ["low", "high", "secret-unrecognized-effort"])
async def test_trial_effort_projects_retained_config_without_exposing_kwargs(
    client, session, corpus, effort
) -> None:
    """List/detail retain each trial's safe effort for shared-job comparisons."""
    trial = corpus["benchmark_trial"]
    trial.harbor_payload = {
        "agent_info": {"name": "codex"},
        "config": {
            "agent": {"kwargs": {"reasoning_effort": effort, "api_key": "secret"}}
        },
    }
    await session.flush()
    expected = effort if effort in {"low", "high"} else None
    for viewer in (RUNNER, STRANGER):
        detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(viewer))
        assert detail.status_code == 200
        assert detail.json()["reasoning_effort"] == expected
        page = await client.get("/trials", headers=as_user(viewer))
        row = next(
            item
            for item in page.json()["items"]
            if item["trial_id"] == str(trial.trial_id)
        )
        assert row["reasoning_effort"] == expected
        assert "harbor_payload" not in row
        assert "secret" not in json.dumps(row)
        if viewer == STRANGER:
            assert "secret" not in detail.text


@pytest.mark.parametrize("provenance", ["trial", "job"])
async def test_native_analysis_retains_private_provenance_after_source_deletion(
    client, session, corpus, tmp_path, api_app, provenance
):
    """Native analysis preserves source privacy through staging and ingest."""
    from test_attempt_outcome_ingest import _trial_result

    from ge_api.services.results import ingest_trial_result
    from ge_api.services.visibility import private_job

    trial = corpus["private_trial"]
    source = await _retain(session, trial, tmp_path)
    if provenance == "trial":
        trial.owner_only = True
    else:
        source.harbor_job_config = {"skill_overlay": {"owner_only": True}}
    await session.flush()
    launched = await client.post(
        f"/trials/{trial.trial_id}/analyze",
        json={"agent": "nop", "model": "noop"},
        headers=as_user(RUNNER),
    )
    assert launched.status_code == 202, launched.text
    job = await session.get(JobSubmission, UUID(launched.json()["job_id"]))
    assert private_job(job)
    assert "skill_overlay" not in job.harbor_job_config
    job.harbor_job_config = {
        key: value
        for key, value in job.harbor_job_config.items()
        if key != "owner_only"
    }
    await prepare_trial_analysis(
        session,
        job,
        bundle_root=tmp_path / "analysis-bundles",
        storage=api_app.state.services.storage,
    )
    assert private_job(job)
    assert (
        await client.get(f"/jobs/{job.job_id}", headers=as_user("dev-admin"))
    ).status_code == 404
    derived_id = uuid4()
    session.add(Job(job_id=job.job_id))
    await session.flush()
    await ingest_trial_result(
        session,
        _trial_result(derived_id, usage=1, rewards={"reward": 1}),
        job_id=job.job_id,
        submitted_by=RUNNER,
    )
    derived = await session.get(Trial, derived_id)
    assert derived.owner_only
    assert (
        await client.get(f"/trials/{derived_id}", headers=as_user(RUNNER))
    ).status_code == 200
    listed = await client.get("/trials", headers=as_user("dev-admin"))
    assert str(derived_id) not in _ids(listed.json())
    await session.delete(source)
    await session.flush()
    assert private_job(job)
    await session.delete(job)
    await session.flush()
    await session.refresh(derived)
    assert derived.job_id is None
    for suffix in ("", "/files"):
        response = await client.get(
            f"/trials/{derived_id}{suffix}", headers=as_user("dev-admin")
        )
        assert response.status_code == 404, response.text


@pytest.mark.parametrize(
    "module",
    ["routers/trials.py", "services/trial_projection.py", "services/observability.py"],
)
def test_a_trial_read_selects_counted_trials_without_the_run_group_module(
    module: str,
) -> None:
    """Trial reads take their counted-trial query from beside `trial_read`, never from
    the run-group outcome module (PR 1848 reviews)."""
    tree = ast.parse((Path(ge_api.__file__).parent / module).read_text())
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    }

    assert "ge_api.services.group_trial_outcomes" not in imported


@pytest.mark.parametrize(
    "module",
    ["services/trial_artifacts.py", "services/trial_stream.py"],
)
def test_trial_artifact_and_stream_services_do_not_import_trial_projection(
    module: str,
) -> None:
    """`trial_projection` imports from `trial_artifacts`, so ownership checks live in
    `services/visibility.py` rather than creating a reverse import."""
    tree = ast.parse((Path(ge_api.__file__).parent / module).read_text())
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }

    assert "ge_api.services.trial_projection" not in imported


@pytest.mark.parametrize(
    ("submitted_by", "owner_only", "user_id", "role", "expected"),
    [
        ("alice", False, "alice", Role.CONTRIBUTOR, True),
        ("alice", True, "alice", Role.CONTRIBUTOR, True),
        ("alice", False, "bob", Role.CONTRIBUTOR, False),
        ("alice", False, "admin-1", Role.ADMIN, True),
        ("alice", True, "admin-1", Role.ADMIN, False),
    ],
)
def test_visibility_viewer_owns_matches_submitter_admin_and_owner_only(
    submitted_by: str,
    owner_only: bool,
    user_id: str,
    role: Role,
    expected: bool,
) -> None:
    """`visibility.viewer_owns` admits the submitter and, unless `owner_only`,
    an admin."""
    from types import SimpleNamespace

    from ge_api.services.visibility import viewer_owns

    trial = SimpleNamespace(submitted_by=submitted_by, owner_only=owner_only)
    principal = Principal(user_id=user_id, email=f"{user_id}@example.com", role=role)
    assert viewer_owns(trial, principal) is expected  # type: ignore[arg-type]
