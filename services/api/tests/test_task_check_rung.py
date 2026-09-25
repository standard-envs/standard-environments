"""The check rung on an immutable task: nop -> oracle -> check (ticket 135).

`quality_check_passed` is a conjunct of the generated `passed` column, and
until this ticket nothing could ever write it on a *task* -- the durable
association table was draft-only. So `GateOutcome.PASSING` was unreachable for
every task in the index, `gate.passed` was false on a perfect ladder, and the
workbench's Submit button was therefore permanently disabled. The survey called
that "the hard submit gate's missing conjunct".

What is defended here is exactly that: a task ladder that runs all three rungs
reaches `PASSING`, seals immutable evidence, and satisfies
`evaluate_submission_eligibility` -- which keys off `gate.passed` and therefore
needed no change of its own, a claim this file asserts rather than assumes.

The runner is a fake, for the same reason `test_gate_runs.py` uses one: what is
under test is our bookkeeping around three Harbor jobs, not Harbor. The check
rung's wrapper is assembled for real, by the pinned `harbor.analyze.checker`,
so the evaluator definition and the criterion set are the real ones.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    DraftQualityCheckRun,
    GateHistory,
    JobSubmission,
    UserCredential,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.bundles import harbor_content_digest, ingest_bundle
from ge_api.services.gate import GATE_KIND, enqueue_gate_run
from ge_api.services.quality import (
    QUALITY_AGENT,
    QUALITY_MODEL,
    load_quality_definition,
)
from ge_api.services.submission_eligibility import (
    SubmissionEligibilityCode,
    SubmissionEligibilityError,
    evaluate_submission_eligibility,
)
from ge_api.testing import as_user, write_bundle
from ge_core.config import Settings
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.review import SubmissionTarget
from ge_core.models.task import GateOutcome, GateRung
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import drive

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
QUALITY_SECRET = "sk-ant-oat01-" + "A9x_Kd3" * 8


# --------------------------------------------------------------------------
# Harbor payloads, kept local
# --------------------------------------------------------------------------
# `services/worker/tests/harbor_fixtures.py` has richer versions, but the test
# directories carry no `__init__.py` and pytest puts only the collected file's
# own directory on `sys.path` -- importing it here would work only when the
# worker suite happens to be collected in the same run.


def _trial(
    *,
    agent: str,
    reward_map: dict[str, float],
    lock_digest: str,
    model: str | None = None,
    started: datetime,
) -> dict[str, Any]:
    trial_id = str(uuid4())
    return {
        "id": trial_id,
        "task_name": "acme/widget",
        "trial_name": f"{agent}__{trial_id[:7]}",
        "trial_uri": f"file:///trials/{agent}",
        "task_id": {"org": "acme", "name": "widget", "ref": "1"},
        "source": "acme/benchmark-v1",
        "task_checksum": "0" * 64,
        "_lock_task_digest": lock_digest,
        "config": {"trial_name": f"{agent}__{trial_id[:7]}"},
        "agent_info": {
            "name": agent,
            "version": "1.0.0",
            "model_info": ({"name": model, "provider": "anthropic"} if model else {}),
        },
        "agent_result": None,
        "verifier_result": {"rewards": reward_map},
        "verifier_environment_mode": "separate",
        "exception_info": None,
        "started_at": started.isoformat(),
        "finished_at": (started.replace(minute=started.minute + 1)).isoformat(),
    }


def _job_result(trials: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "started_at": datetime(2026, 8, 27, 9, 0, tzinfo=UTC).isoformat(),
        "updated_at": datetime(2026, 8, 27, 9, 5, tzinfo=UTC).isoformat(),
        "finished_at": datetime(2026, 8, 27, 9, 5, tzinfo=UTC).isoformat(),
        "n_total_trials": len(trials),
        "stats": {
            "n_completed_trials": len(trials),
            "n_errored_trials": 0,
            "n_running_trials": 0,
            "n_pending_trials": 0,
            "n_cancelled_trials": 0,
            "n_retries": 0,
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
            "cost_usd": 0.0,
            "evals": {},
        },
        "trial_results": trials,
    }


class _LadderRunner:
    """Answers nop, oracle, and the check child, each in its own job."""

    def __init__(
        self,
        digest: str,
        *,
        check_failed: str | None = None,
        check_reasoning: str | None = "checked",
    ) -> None:
        self.digest = digest
        self.check_failed = check_failed
        self.agents_run: list[str] = []
        self.submissions: list[JobSpec] = []
        self._by_job: dict[UUID, str] = {}
        started = datetime(2026, 8, 27, 10, 0, tzinfo=UTC)
        self._results = {
            GateRung.NOP.value: _job_result(
                [
                    _trial(
                        agent="nop",
                        reward_map={"reward": 0.0},
                        lock_digest=digest,
                        started=started,
                    )
                ]
            ),
            GateRung.ORACLE.value: _job_result(
                [
                    _trial(
                        agent="oracle",
                        reward_map={"reward": 1.0},
                        lock_digest=digest,
                        started=started,
                    )
                ]
            ),
        }
        criteria = load_quality_definition().criteria
        self._check_details = {
            "quality": {
                "kind": "harbor_quality_check",
                "criteria": [
                    {
                        "id": name,
                        "name": name,
                        "value": 0 if name == check_failed else 1,
                        "raw": "fail" if name == check_failed else "pass",
                        **({"reasoning": check_reasoning} if check_reasoning else {}),
                    }
                    for name in criteria
                ],
            }
        }
        self._results[QUALITY_AGENT] = _job_result(
            [
                _trial(
                    agent=QUALITY_AGENT,
                    model=QUALITY_MODEL,
                    reward_map={
                        "reward": 1.0,
                        "quality": 0.0 if check_failed else 1.0,
                    },
                    lock_digest=digest,
                    started=started,
                )
            ]
        )

    @staticmethod
    def _agent(config: dict[str, Any]) -> str:
        agents = config.get("agents") or []
        assert len(agents) == 1, f"a gate job names one agent, got {agents}"
        return str(agents[0]["name"])

    def _write_check_output(self, output_dir: Path) -> None:
        """The check child's trials are read off disk, not from `collect`.

        Its wrapper is a task Harbor built for us, so the trial's lock digest
        is the *wrapper's* -- which is exactly why the worker must not resolve
        a check trial to the task under review.
        """
        [trial] = self._results[QUALITY_AGENT]["trial_results"]
        trial_dir = output_dir / trial["trial_name"]
        verifier_dir = trial_dir / "verifier"
        verifier_dir.mkdir(parents=True)
        (trial_dir / "result.json").write_text(
            json.dumps(
                {k: v for k, v in trial.items() if not k.startswith("_ge_")},
            )
        )
        (trial_dir / "lock.json").write_text(
            json.dumps({"task": {"digest": trial["_lock_task_digest"]}})
        )
        (verifier_dir / "reward-details.json").write_text(
            json.dumps(self._check_details)
        )

    async def submit(self, spec: JobSpec) -> RunHandle:
        agent = self._agent(spec.harbor_job_config)
        if agent == QUALITY_AGENT:
            wrapper = Path(spec.harbor_job_config["tasks"][0]["path"])
            self._results[agent]["trial_results"][0]["_lock_task_digest"] = (
                harbor_content_digest(wrapper)
            )
        self.submissions.append(spec)
        self.agents_run.append(agent)
        self._by_job[spec.job_id] = agent
        output_dir = Path(f"/tmp/ge-task-check/{spec.job_id}")
        if agent == QUALITY_AGENT:
            self._write_check_output(output_dir)
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            external_ref=f"task-{agent}",
            output_dir=output_dir,
            started_at=datetime.now(UTC),
        )

    async def status(self, handle: RunHandle) -> RunHandle:
        return handle.model_copy(update={"status": RunStatus.SUCCEEDED})

    async def cancel(self, handle: RunHandle) -> RunHandle:  # pragma: no cover
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        agent = self._by_job[handle.job_id]
        result = self._results[agent]
        if agent == QUALITY_AGENT:
            return {k: v for k, v in result.items() if k != "trial_results"}
        return result


class _Secrets:
    def __init__(self) -> None:
        self._materials: dict[str, str | None] = {}

    async def get(self, ref: str) -> str:
        from ge_core.ports.secrets import SecretNotFound

        if ref not in self._materials and ref.startswith(("test:check-", "file:")):
            return QUALITY_SECRET
        material = self._materials.get(ref)
        if material is None:
            raise SecretNotFound(ref)
        return material

    async def put(self, secret: str) -> str:
        ref = f"test:stored-{uuid4()}"
        self._materials[ref] = secret
        return ref

    async def delete(self, ref: str) -> None:
        self._materials[ref] = None


class _NonClosingSession:
    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc) -> None:
        return None


def _service(session, runner, storage) -> JobService:
    from ge_core.adapters.factory import build_services

    services = replace(
        build_services(Settings()), storage=storage, runner=runner, secrets=_Secrets()
    )

    class _Sessionmaker:
        def __call__(self):
            return _NonClosingSession(session)

    return JobService(
        _Sessionmaker(),
        services,
        WorkerSettings(poll_interval_seconds=0.01),
    )


@pytest.fixture
async def gated_task(session, users, bundle_storage, tmp_path):
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


@pytest.fixture
async def claude_credential(session, users) -> UserCredential:
    credential = UserCredential(
        user_id=CONTRIBUTOR.user_id,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="check-rung",
        secret_ref=f"test:check-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(credential)
    await session.flush()
    return credential


async def _drive(
    session,
    task,
    bundle_storage,
    bundle_root: Path,
    *,
    credential_id: UUID | None,
    quality_estimated_usd: float | None,
    runner: _LadderRunner | None = None,
) -> tuple[_LadderRunner, ValidityGateResult | None]:
    runner = runner or _LadderRunner(task.digest)
    service = _service(session, runner, bundle_storage)
    await enqueue_gate_run(
        session,
        task,
        meter=service._services.meter,
        bundle_root=bundle_root,
        submitted_by=CONTRIBUTOR.user_id,
        estimated_usd=0.25,
        quality_estimated_usd=quality_estimated_usd,
        quality_credential_id=credential_id,
    )
    # Bounded: three rungs, never six.
    for _ in range(6):
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break
    gate = await session.get(ValidityGateResult, task.task_id)
    if gate is not None:
        await session.refresh(gate)
    return runner, gate


# --------------------------------------------------------------------------
# the acceptance property: PASSING is reachable for a task
# --------------------------------------------------------------------------


async def test_a_task_ladder_climbs_to_the_check_rung_and_passes(
    session, gated_task, claude_credential, bundle_storage, tmp_path
) -> None:
    """nop -> oracle -> check, and the fifth conjunct is finally written."""
    runner, gate = await _drive(
        session,
        gated_task,
        bundle_storage,
        tmp_path / "bundles",
        credential_id=claude_credential.credential_id,
        quality_estimated_usd=0.10,
    )

    assert runner.agents_run == [
        GateRung.NOP.value,
        GateRung.ORACLE.value,
        QUALITY_AGENT,
    ]
    assert gate is not None
    assert gate.nop_reward == 0.0
    assert gate.oracle_reward == 1.0
    assert gate.quality_check_passed is True
    assert gate.passed is True
    assert gate.outcome is GateOutcome.PASSING
    assert gate.checked_at is not None

    gate_runs = list(
        await session.scalars(
            sa.select(ValidityGateRun).where(
                ValidityGateRun.task_id == gated_task.task_id
            )
        )
    )
    for gate_run in gate_runs:
        spendless_job = await session.get(JobSubmission, gate_run.job_id)
        assert spendless_job is not None
        assert spendless_job.credential_for(CredentialRole.AGENT) is None
    check_run = await session.scalar(
        sa.select(DraftQualityCheckRun).where(
            DraftQualityCheckRun.task_id == gated_task.task_id
        )
    )
    assert check_run is not None
    check_job = await session.get(JobSubmission, check_run.job_id)
    assert check_job is not None
    assert (
        check_job.credential_for(CredentialRole.AGENT)
        == claude_credential.credential_id
    )


async def test_explicit_judge_credential_is_the_only_binding_on_nop_and_oracle(
    client, session, gated_task, bundle_storage
) -> None:
    """The public gate route preserves an explicit judge without agent guesses."""
    headers = as_user(CONTRIBUTOR.user_id)
    credential_ids: list[UUID] = []
    for index in range(3):
        response = await client.post(
            "/settings/credentials",
            json={
                "provider": "anthropic",
                "kind": "oauth_subscription",
                "label": f"credential {index}",
                "secret": "sk-ant-oat01-" + str(index) + "A9x_Kd3" * 8,
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        credential_ids.append(UUID(response.json()["credential_id"]))

    selected_judge_id = credential_ids[0]
    response = await client.post(
        f"/tasks/{gated_task.task_id}/gate",
        json={
            "estimated_usd": 0.0,
            "judge_credential_id": str(selected_judge_id),
        },
        headers=headers,
    )

    assert response.status_code == 202, response.text
    nop_job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert nop_job is not None
    assert nop_job.credential_for(CredentialRole.JUDGE) == selected_judge_id
    assert nop_job.credential_for(CredentialRole.AGENT) is None

    service = _service(session, _LadderRunner(gated_task.digest), bundle_storage)
    oracle_run = None
    for _ in range(3):
        await drive(service)
        oracle_run = await session.scalar(
            sa.select(ValidityGateRun).where(
                ValidityGateRun.task_id == gated_task.task_id,
                ValidityGateRun.rung == GateRung.ORACLE,
            )
        )
        if oracle_run is not None:
            break

    assert oracle_run is not None
    oracle_job = await session.get(JobSubmission, oracle_run.job_id)
    assert oracle_job is not None
    assert oracle_job.credential_for(CredentialRole.JUDGE) == selected_judge_id
    assert oracle_job.credential_for(CredentialRole.AGENT) is None


async def test_the_check_run_is_recorded_against_the_task_it_checked(
    session, gated_task, claude_credential, bundle_storage, tmp_path
) -> None:
    """The durable association names the task, not a draft revision."""
    _, gate = await _drive(
        session,
        gated_task,
        bundle_storage,
        tmp_path / "bundles",
        credential_id=claude_credential.credential_id,
        quality_estimated_usd=0.10,
    )
    assert gate is not None and gate.passed

    check = await session.scalar(
        sa.select(DraftQualityCheckRun).where(
            DraftQualityCheckRun.task_id == gated_task.task_id
        )
    )
    assert check is not None
    assert check.revision_id is None
    assert check.digest == gated_task.digest
    assert check.result_recorded_at is not None
    assert check.trial_id is not None
    definition = load_quality_definition()
    assert (check.agent, check.model) == (definition.agent, definition.model)

    oracle = await session.get(ValidityGateRun, check.predecessor_oracle_job_id)
    assert oracle is not None and oracle.rung is GateRung.ORACLE
    assert oracle.task_id == gated_task.task_id

    history = await session.get(GateHistory, gate.evidence_history_id)
    assert history is not None
    assert history.task_id == gated_task.task_id
    assert history.draft_revision_id is None
    assert history.outcome is GateOutcome.PASSING
    assert history.quality_check_passed is True
    assert check.evidence_history_id == history.history_id


async def test_task_detail_reports_each_completed_rung_and_the_quality_report(
    client, session, gated_task, claude_credential, bundle_storage, tmp_path
) -> None:
    """The task read is the public seam for gate progress and check evidence."""
    _, gate = await _drive(
        session,
        gated_task,
        bundle_storage,
        tmp_path / "bundles",
        credential_id=claude_credential.credential_id,
        quality_estimated_usd=0.10,
    )
    assert gate is not None and gate.passed

    response = await client.get(
        f"/tasks/{gated_task.task_id}", headers=as_user(CONTRIBUTOR.user_id)
    )

    assert response.status_code == 200, response.text
    validity_gate = response.json()["validity_gate"]
    assert [(rung["rung"], rung["status"]) for rung in validity_gate["rungs"]] == [
        ("nop", "pass"),
        ("oracle", "pass"),
        ("check", "pass"),
    ]
    report = validity_gate["quality_report"]
    assert UUID(report["trial_id"])
    assert report["agent"] == QUALITY_AGENT
    assert report["model"] == QUALITY_MODEL
    assert report["criteria"] == [
        {
            "id": name,
            "outcome": "pass",
            "explanation": "checked",
        }
        for name in load_quality_definition().criteria
    ]


async def test_task_workspace_reports_pending_then_running_rung_lifecycle(
    client, session, gated_task, bundle_storage, tmp_path
) -> None:
    """Null rewards never make the browser guess whether a rung is active."""
    service = _service(session, _LadderRunner(gated_task.digest), bundle_storage)
    job = await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        bundle_root=tmp_path / "bundles",
        submitted_by=CONTRIBUTOR.user_id,
        estimated_usd=0.25,
    )

    async def statuses() -> list[tuple[str, str]]:
        response = await client.get(
            f"/tasks/{gated_task.task_id}/workspace",
            headers=as_user(CONTRIBUTOR.user_id),
        )
        assert response.status_code == 200, response.text
        return [
            (rung["rung"], rung["status"])
            for rung in response.json()["validity_gate"]["rungs"]
        ]

    assert await statuses() == [
        ("nop", "pending"),
        ("oracle", "not_run"),
        ("check", "not_run"),
    ]
    job.status = RunStatus.RUNNING
    await session.flush()
    assert await statuses() == [
        ("nop", "running"),
        ("oracle", "not_run"),
        ("check", "not_run"),
    ]


@pytest.mark.parametrize(
    ("environment", "region"),
    [("docker", None), ("gcpbatch", "us-east1")],
)
async def test_task_workspace_reports_the_active_rung_execution_lane(
    client,
    session,
    gated_task,
    bundle_storage,
    tmp_path,
    environment,
    region,
) -> None:
    """Active gate facts name their server-owned execution lane."""
    service = _service(session, _LadderRunner(gated_task.digest), bundle_storage)
    job = await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        bundle_root=tmp_path / "bundles",
        submitted_by=CONTRIBUTOR.user_id,
        estimated_usd=0.25,
        environment=environment,
    )
    job.sandbox_region = region
    await session.flush()

    response = await client.get(
        f"/tasks/{gated_task.task_id}/workspace",
        headers=as_user(CONTRIBUTOR.user_id),
    )

    assert response.status_code == 200, response.text
    nop = response.json()["validity_gate"]["rungs"][0]
    assert nop == {
        "rung": "nop",
        "status": "pending",
        "job_id": str(job.job_id),
        "trial_id": None,
        "environment": environment,
        "region": region,
    }


async def test_task_workspace_does_not_mix_a_new_ladder_with_old_rungs(
    client, session, gated_task, claude_credential, bundle_storage, tmp_path
) -> None:
    """A re-gate starts a new ladder instead of borrowing the prior verdict."""
    _, gate = await _drive(
        session,
        gated_task,
        bundle_storage,
        tmp_path / "bundles",
        credential_id=claude_credential.credential_id,
        quality_estimated_usd=0.10,
    )
    assert gate is not None and gate.passed

    service = _service(session, _LadderRunner(gated_task.digest), bundle_storage)
    new_job = await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        bundle_root=tmp_path / "bundles",
        submitted_by=CONTRIBUTOR.user_id,
        estimated_usd=0.25,
        quality_estimated_usd=0.10,
        quality_credential_id=claude_credential.credential_id,
    )
    await session.execute(
        sa.update(ValidityGateRun)
        .where(ValidityGateRun.job_id == new_job.job_id)
        .values(requested_at=datetime(2027, 1, 1, tzinfo=UTC))
    )
    await session.flush()

    response = await client.get(
        f"/tasks/{gated_task.task_id}/workspace",
        headers=as_user(CONTRIBUTOR.user_id),
    )
    assert response.status_code == 200, response.text
    validity_gate = response.json()["validity_gate"]
    assert [(rung["rung"], rung["status"]) for rung in validity_gate["rungs"]] == [
        ("nop", "pending"),
        ("oracle", "not_run"),
        ("check", "not_run"),
    ]
    assert validity_gate["quality_report"] is None


async def test_task_detail_keeps_a_completed_report_without_explanations(
    client, session, gated_task, claude_credential, bundle_storage, tmp_path
) -> None:
    """Outcome evidence remains visible when Harbor retained no prose."""
    _, gate = await _drive(
        session,
        gated_task,
        bundle_storage,
        tmp_path / "bundles",
        credential_id=claude_credential.credential_id,
        quality_estimated_usd=0.10,
        runner=_LadderRunner(gated_task.digest, check_reasoning=None),
    )
    assert gate is not None and gate.passed

    response = await client.get(
        f"/tasks/{gated_task.task_id}", headers=as_user(CONTRIBUTOR.user_id)
    )

    assert response.status_code == 200, response.text
    report = response.json()["validity_gate"]["quality_report"]
    assert report is not None
    assert report["criteria"]
    assert all(criterion["explanation"] is None for criterion in report["criteria"])


async def test_a_failed_check_criterion_keeps_the_gate_shut(
    session, gated_task, claude_credential, bundle_storage, tmp_path
) -> None:
    """A single failing rubric criterion is a failing gate, not a warning."""
    failing = load_quality_definition().criteria[0]
    _, gate = await _drive(
        session,
        gated_task,
        bundle_storage,
        tmp_path / "bundles",
        credential_id=claude_credential.credential_id,
        quality_estimated_usd=0.10,
        runner=_LadderRunner(gated_task.digest, check_failed=failing),
    )

    assert gate is not None
    assert gate.nop_reward == 0.0 and gate.oracle_reward == 1.0
    assert gate.quality_check_passed is False
    assert gate.passed is False
    assert gate.outcome is GateOutcome.CHECKS_FAILED
    assert gate.evidence_history_id is None


async def test_an_unbudgeted_ladder_still_stops_at_oracle(
    session, gated_task, claude_credential, bundle_storage, tmp_path
) -> None:
    """No check budget, no check rung -- and the row says so honestly.

    The corpus sweep (`ge-api gate --all`) and every caller written before the
    check rung existed pass no `quality_estimated_usd`. Those ladders behave
    exactly as they did: two rungs, `quality_check_passed` false, and an
    outcome of `checks_failed` -- which is true, the check has not run.
    """
    runner, gate = await _drive(
        session,
        gated_task,
        bundle_storage,
        tmp_path / "bundles",
        credential_id=claude_credential.credential_id,
        quality_estimated_usd=None,
    )

    assert runner.agents_run == [GateRung.NOP.value, GateRung.ORACLE.value]
    assert gate is not None
    assert gate.quality_check_passed is False
    assert gate.outcome is GateOutcome.CHECKS_FAILED
    assert gate.gate_error is None


# --------------------------------------------------------------------------
# the wrapper Harbor will actually execute
# --------------------------------------------------------------------------


def test_the_check_wrapper_is_a_prebuilt_image_task(tmp_path: Path) -> None:
    """The check rung does not run in our verifier image, and needs no judge.

    `assemble_check_task` copies Harbor's own `check-task-template/task.toml`
    verbatim, so the wrapper pins `python:3.13-slim` regardless of what the
    task under review is built on, and declares no `[verifier]` image. Our
    verifier is two stdlib scripts: the *judging* is done by the agent, which
    writes `check-result.json`, and the verifier only validates it. So nothing
    about this rung waits on the rebuilt `apex-agents-env` image.
    """
    from ge_api.services.quality import assemble_quality_check_task

    source = write_bundle(tmp_path / "bundle")
    wrapper = tmp_path / "wrapper"
    assemble_quality_check_task(source, wrapper)

    config = (wrapper / "task.toml").read_text()
    assert 'docker_image = "python:3.13-slim"' in config
    assert "[verifier]" in config and "verifier_image" not in config

    script = (wrapper / "tests" / "test.sh").read_bytes()
    # Harbor executes a `.sh` verifier directly, so the shebang has to be at
    # byte 0 -- `textwrap.dedent` silently stopped stripping when an escaped
    # newline landed mid-block, and every line came out indented by eight
    # spaces with `#!/bin/bash` no longer a shebang at all.
    assert script.startswith(b"#!/bin/bash\n")
    assert (wrapper / "tests" / "test.sh").stat().st_mode & 0o111
    for line in script.decode().splitlines():
        assert line == line.lstrip() or line.startswith("  "), line


# --------------------------------------------------------------------------
# the submit conjunct
# --------------------------------------------------------------------------


async def test_submission_eligibility_requires_the_check_rung(
    session, gated_task, claude_credential, bundle_storage, tmp_path
) -> None:
    """Eligibility keys off `gate.passed`, so the check lands for free.

    Asserted rather than assumed: `evaluate_submission_eligibility` reads the
    generated column, `quality_check_passed` is one of its conjuncts, and this
    is the test that says the conjunct is load-bearing rather than decorative.
    """
    _, gate = await _drive(
        session,
        gated_task,
        bundle_storage,
        tmp_path / "bundles",
        credential_id=claude_credential.credential_id,
        quality_estimated_usd=0.10,
    )
    assert gate is not None and gate.passed

    eligibility = await evaluate_submission_eligibility(
        session, gated_task.task_id, SubmissionTarget.REVIEW_ONLY
    )
    assert eligibility.evidence_history_id == gate.evidence_history_id

    # Withdraw only the check verdict; every other conjunct is untouched.
    await session.execute(
        sa.update(ValidityGateResult)
        .where(ValidityGateResult.task_id == gated_task.task_id)
        .values(quality_check_passed=False)
    )
    await session.flush()
    await session.refresh(gate)
    assert gate.passed is False

    with pytest.raises(SubmissionEligibilityError) as refusal:
        await evaluate_submission_eligibility(
            session, gated_task.task_id, SubmissionTarget.REVIEW_ONLY
        )
    assert refusal.value.code is SubmissionEligibilityCode.GATE_NOT_PASSING
