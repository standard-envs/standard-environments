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


























































# --------------------------------------------------------------------------
# what did not widen
# --------------------------------------------------------------------------










# --------------------------------------------------------------------------
# redaction -- what a stranger reads, not just whether
# --------------------------------------------------------------------------














def test_the_redacted_field_list_is_stated_once() -> None:
    """The list and detail routes read one constant, not two literals."""
    from ge_api.services.trial_projection import REDACTED_FIELDS

    assert set(REDACTED_FIELDS) == {"trial_uri", "submitted_by"}
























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
