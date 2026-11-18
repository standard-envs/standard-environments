"""Runtime contract for gating one immutable draft revision.

Draft gating is deliberately below the public API in this slice.  The worker
must run Harbor against the exact CAS manifest the contributor saw, retain the
draft revision as the subject of every rung and evidence row, and never mint or
infer an immutable ``Task`` while doing so.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from argparse import Namespace
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_fixtures import job_result, rung_trial, trial_result
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables import (
    Contributor,
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    DraftRevisionRun,
    GateHistory,
    Job,
    JobSubmission,
    Review,
    Submission,
    Task,
    TaskDraft,
    Trial,
    TrialCriterionResult,
    User,
    UserCapability,
    UserCredential,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.authoring import (
    AuthoringConflict,
    AuthoringNotFound,
    create_or_resume_draft,
    create_or_resume_fork_draft,
    create_or_resume_new_draft,
    read_draft_file,
    read_draft_revision_gate,
    revert_draft,
    write_draft_file,
)
from ge_api.services.authoring_criteria import remove_draft_criterion
from ge_api.services.bundles import (
    TaskIdentityInAuthoring,
    harbor_content_digest,
    ingest_bundle,
    lock_task_identity,
)
from ge_api.services.gate import (
    GATE_KIND,
    GateRunRefused,
    bundle_path,
    materialise_bundle,
    prepare_gate_run,
)
from ge_api.services.results import _TrialEvidence, ingest_trial_result
from ge_api.services.review import IllegalTransition, claim, decide, open_submission
from ge_api.testing import API_ROOT, SuiteSession, as_user, write_bundle
from ge_core.config import Settings
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewDecision, ReviewState
from ge_core.models.task import GateOutcome, GateRung, TaskProvenance, TaskVisibility
from ge_core.ports.identity import Capability, Principal, Role
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import drive

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
REVIEWER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
QUALITY_SECRET = "sk-ant-oat01-" + "A9x_Kd3" * 8
QUALITY_CRITERIA = {
    "behavior_in_task_description",
    "behavior_in_tests",
    "informative_test_structure",
    "anti_cheating_measures",
    "structured_data_schema",
    "pinned_dependencies",
    "typos",
    "tests_or_solution_in_image",
    "test_deps_in_image",
    "hardcoded_solution",
    "file_reference_mentioned",
}


@pytest.fixture(autouse=True)
def _review_opened_before_908(monkeypatch) -> None:
    """These flows approve new, fork and private-successor drafts, which review no
    longer opens (#908); one opened before then is approved exactly like this."""
    monkeypatch.setattr(
        "ge_api.services.review.refuse_private_review", lambda _visibility: None
    )


@dataclass(frozen=True, slots=True)
class _DraftGateContract:
    result_type: type[Any]
    enqueue: Any
    record: Any


def _draft_gate_contract() -> _DraftGateContract:
    """Resolve the wished-for API while keeping pre-implementation RED clean.

    Importing missing names at collection time is a setup error.  An explicit
    assertion is instead a behavioral RED that says exactly which runtime
    surface production still has to provide.
    """
    tables: ModuleType = importlib.import_module("ge_api.db.tables")
    gate: ModuleType = importlib.import_module("ge_api.services.gate")
    required = {
        "DraftRevisionGateResult": getattr(tables, "DraftRevisionGateResult", None),
        "enqueue_draft_gate_run_idempotent": getattr(
            gate, "enqueue_draft_gate_run_idempotent", None
        ),
        "record_gate_result": getattr(gate, "record_gate_result", None),
    }
    missing = [name for name, value in required.items() if value is None]
    assert not missing, "draft gate runtime is not implemented: " + ", ".join(missing)
    return _DraftGateContract(
        result_type=required["DraftRevisionGateResult"],
        enqueue=required["enqueue_draft_gate_run_idempotent"],
        record=required["record_gate_result"],
    )


class _FakeRunner:
    """Immediate rung-aware Harbor runner with stable replay payloads."""

    def __init__(
        self,
        digest: str,
        *,
        quality_failed: str | None = None,
        malformed_quality: bool = False,
        quality_digest_mismatch: bool = False,
    ) -> None:
        self.digest = digest
        self.quality_digest_mismatch = quality_digest_mismatch
        self.submissions: list[JobSpec] = []
        self.rungs_run: list[str] = []
        self._rungs: dict[UUID, str] = {}
        self._results = {
            rung: job_result(
                [
                    rung_trial(
                        rung,
                        reward,
                        _lock_task_digest=digest,
                    )
                ]
            )
            for rung, reward in (("nop", 0.0), ("oracle", 1.0))
        }
        quality_rows = [
            {
                "id": criterion,
                "name": criterion,
                "value": 0 if criterion == quality_failed else 1,
                "raw": "fail" if criterion == quality_failed else "pass",
                "reasoning": "checked",
            }
            for criterion in sorted(QUALITY_CRITERIA)
        ]
        if malformed_quality:
            quality_rows.pop()
        self._quality_details = {
            "quality": {
                "kind": "harbor_quality_check",
                "criteria": quality_rows,
            }
        }
        self._results["claude-code"] = job_result(
            [
                trial_result(
                    _lock_task_digest=digest,
                    agent_info={
                        "name": "claude-code",
                        "version": "1.0.0",
                        "model_info": {
                            "name": "claude-sonnet-4-6",
                            "provider": "anthropic",
                        },
                    },
                    verifier_result={
                        "rewards": {
                            "reward": 1.0,
                            "quality": 0.0 if quality_failed else 1.0,
                        }
                    },
                )
            ]
        )

    @staticmethod
    def _rung(config: dict[str, Any]) -> str:
        agents = config.get("agents") or []
        assert len(agents) == 1
        return str(agents[0]["name"])

    def _write_quality_output(self, output_dir: Path) -> None:
        [trial] = self._results["claude-code"]["trial_results"]
        trial_dir = output_dir / trial["trial_name"]
        verifier_dir = trial_dir / "verifier"
        verifier_dir.mkdir(parents=True)
        (trial_dir / "result.json").write_text(json.dumps(trial))
        (trial_dir / "lock.json").write_text(
            json.dumps({"task": {"digest": trial["_lock_task_digest"]}})
        )
        (verifier_dir / "reward-details.json").write_text(
            json.dumps(self._quality_details)
        )

    async def submit(self, spec: JobSpec) -> RunHandle:
        rung = self._rung(spec.harbor_job_config)
        if rung == "claude-code" and not self.quality_digest_mismatch:
            wrapper = Path(spec.harbor_job_config["tasks"][0]["path"])
            self._results[rung]["trial_results"][0]["_lock_task_digest"] = (
                harbor_content_digest(wrapper)
            )
        self.submissions.append(spec)
        self.rungs_run.append(rung)
        self._rungs[spec.job_id] = rung
        output_dir = Path(f"/tmp/ge-draft-gate/{spec.job_id}")
        if rung == "claude-code":
            self._write_quality_output(output_dir)
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            external_ref=f"draft-{rung}",
            output_dir=output_dir,
        )

    async def status(self, handle: RunHandle) -> RunHandle:
        return handle.model_copy(update={"status": RunStatus.SUCCEEDED})

    async def cancel(self, handle: RunHandle) -> RunHandle:  # pragma: no cover
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        rung = self._rungs[handle.job_id]
        result = self._results[rung]
        if rung == "claude-code":
            return {
                key: value for key, value in result.items() if key != "trial_results"
            }
        return result


class _NonClosingSession:
    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        """Hand out the suite's session, kept open across the service's close()."""
        return SuiteSession(self._session)

    async def __aexit__(self, *exc) -> None:
        return None


class _Secrets:
    def __init__(self) -> None:
        self._materials: dict[str, str | None] = {}

    async def get(self, ref: str) -> str:
        from ge_core.ports.secrets import SecretNotFound

        if ref not in self._materials and ref.startswith(("test:quality-", "file:")):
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


async def _quality_credential(session, principal: Principal = OWNER) -> UserCredential:
    existing = await session.scalar(
        sa.select(UserCredential).where(
            UserCredential.user_id == principal.user_id,
            UserCredential.provider == CredentialProvider.ANTHROPIC,
            UserCredential.revoked_at.is_(None),
        )
    )
    if existing is not None:
        return existing
    credential = UserCredential(
        user_id=principal.user_id,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="quality-test",
        secret_ref=f"test:quality-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(credential)
    await session.flush()
    return credential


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
        WorkerSettings(
            poll_interval_seconds=0.01,
            max_launches_per_tick=1,
            max_running_jobs=1,
        ),
    )


async def _enqueue(
    session,
    draft,
    *,
    principal: Principal = OWNER,
):
    """Enqueue a gate run of *draft* as *principal*."""
    contract = _draft_gate_contract()
    service = _service(session, _FakeRunner(draft.harbor_digest), None)
    credential = await _quality_credential(session)
    return await contract.enqueue(
        session,
        draft.draft_id,
        expected_revision_id=draft.current_revision_id,
        principal=principal,
        meter=service._services.meter,
        submitted_by=principal.user_id,
        estimated_usd=0.25,
        credential_id=credential.credential_id,
    )


async def _mark_static_checks_passing(session, draft) -> None:
    result_type = _draft_gate_contract().result_type
    result = await session.get(result_type, draft.current_revision_id)
    if result is None:
        result = result_type(
            revision_id=draft.current_revision_id,
            digest=draft.harbor_digest,
            canary_present=True,
            schema_valid=True,
            quality_check_passed=False,
        )
        session.add(result)
    else:
        result.canary_present = True
        result.schema_valid = True
        result.quality_check_passed = False
    await session.flush()


async def _drive_ladder(
    session,
    storage,
    draft,
    *,
    principal: Principal = OWNER,
    runner: _FakeRunner | None = None,
):
    """Enqueue and drive the draft's gate ladder to its end."""
    runner = runner or _FakeRunner(draft.harbor_digest)
    service = _service(session, runner, storage)
    credential = await _quality_credential(session, principal)
    result = await _draft_gate_contract().enqueue(
        session,
        draft.draft_id,
        expected_revision_id=draft.current_revision_id,
        principal=principal,
        meter=service._services.meter,
        submitted_by=principal.user_id,
        estimated_usd=0.25,
        quality_estimated_usd=0.10,
        credential_id=credential.credential_id,
    )
    for _ in range(6):
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break
    return runner, result.job


async def _complete_author_run(
    session, draft, *, contributor_id: str = OWNER.user_id
) -> None:
    job = JobSubmission(
        kind="harbor_run",
        submitted_by=contributor_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add_all(
        [
            Job(job_id=job.job_id, harbor_payload={}),
            DraftRevisionRun(
                job_id=job.job_id,
                revision_id=draft.current_revision_id,
                digest=draft.harbor_digest,
            ),
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                trial_name="author-smoke",
                task_name=f"{draft.org}/{draft.name}",
                task_digest=draft.harbor_digest,
                agent_name="codex",
                model_name="openai/gpt-5.6-terra",
                submitted_by=contributor_id,
                credential_source=CredentialSource.UNKNOWN,
                finished_at=datetime.now(UTC),
                harbor_payload={},
            ),
        ]
    )
    await session.flush()


async def test_public_approval_of_a_real_passing_draft_mints_one_private_task(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """POST submission + claim + approval seals worker-produced exact evidence."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="public-approval"
    )
    await _mark_static_checks_passing(session, draft)
    await _drive_ladder(session, bundle_storage, draft)
    gate = await session.get(DraftRevisionGateResult, draft.current_revision_id)
    assert gate is not None and gate.passed and gate.evidence_history_id is not None
    history = await session.get(GateHistory, gate.evidence_history_id)
    assert history is not None and history.task_id is None
    await _complete_author_run(session, draft)

    opened = await client.post(
        "/review/submissions",
        headers=as_user(users["contributor"]),
        json={
            "draft_id": str(draft.draft_id),
            "expected_revision_id": str(draft.current_revision_id),
        },
    )
    assert opened.status_code == 201, opened.text
    assert opened.json()["task_id"] is None
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0
    tree = await client.get(
        f"/review/submissions/{opened.json()['submission_id']}/tree",
        headers=as_user(users["reviewer"]),
    )
    assert tree.status_code == 200, tree.text
    assert "instruction.md" in {entry["path"] for entry in tree.json()["entries"]}
    pinned_file = await client.get(
        f"/review/submissions/{opened.json()['submission_id']}/files/instruction.md",
        headers=as_user(users["contributor"]),
    )
    assert pinned_file.status_code == 200, pinned_file.text
    assert pinned_file.json()["revision_id"] == str(draft.current_revision_id)
    claimed = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/claim",
        headers=as_user(users["reviewer"]),
    )
    assert claimed.status_code == 200, claimed.text
    approved = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/decision",
        headers=as_user(users["reviewer"]),
        json={"decision": "approve"},
    )
    assert approved.status_code == 201, approved.text
    task = await session.scalar(
        sa.select(Task).where(
            Task.source_draft_revision_id == draft.current_revision_id
        )
    )
    assert task is not None
    assert task.digest == draft.harbor_digest
    assert task.archive_digest == draft.manifest_digest
    assert task.provenance is TaskProvenance.CONTRIBUTED
    assert task.visibility.value == "private"
    assert history.task_id == task.task_id
    projection = await session.get(ValidityGateResult, task.task_id)
    assert projection is not None
    assert projection.evidence_history_id == history.history_id

    duplicate = await client.post(
        "/review/submissions",
        headers=as_user(users["contributor"]),
        json={"task_id": str(task.task_id)},
    )
    assert duplicate.status_code == 403
    assert await session.scalar(sa.select(sa.func.count()).select_from(Submission)) == 1
    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.insert(Submission).values(
                    task_id=task.task_id,
                    contributor_id=users["contributor"],
                    target="review_only",
                    evidence_history_id=history.history_id,
                    state="submitted",
                    is_qualifying=False,
                )
            )
    await session.refresh(task)
    assert task.state is ReviewState.ACCEPTED

    # A repeat decision is a transition conflict, not a second promotion.  Keep
    # the original worker evidence and reputation projection exactly intact.
    before = (
        await session.scalar(sa.select(sa.func.count()).select_from(Task)),
        await session.scalar(sa.select(sa.func.count()).select_from(Review)),
        await session.scalar(sa.select(sa.func.count()).select_from(GateHistory)),
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)),
        await session.scalar(sa.select(sa.func.count()).select_from(Trial)),
        (await session.get(Contributor, users["contributor"])).accepted_task_count,
    )
    repeated = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/decision",
        headers=as_user(users["reviewer"]),
        json={"decision": "approve"},
    )

    assert repeated.status_code == 409
    assert (
        (
            await session.scalar(sa.select(sa.func.count()).select_from(Task)),
            await session.scalar(sa.select(sa.func.count()).select_from(Review)),
            await session.scalar(sa.select(sa.func.count()).select_from(GateHistory)),
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)),
            await session.scalar(sa.select(sa.func.count()).select_from(Trial)),
            (await session.get(Contributor, users["contributor"])).accepted_task_count,
        )
        == before
        == (1, 1, 1, 4, 4, 1)
    )


async def test_regating_clears_a_passing_drafts_submission_eligibility(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Regating clears a passing drafts submission eligibility."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="regate-fence"
    )
    await _mark_static_checks_passing(session, draft)
    await _drive_ladder(session, bundle_storage, draft)
    gate = await session.get(DraftRevisionGateResult, draft.current_revision_id)
    assert gate is not None and gate.passed

    service = _service(session, _FakeRunner(draft.harbor_digest), bundle_storage)
    credential = await _quality_credential(session, OWNER)
    await _draft_gate_contract().enqueue(
        session,
        draft.draft_id,
        expected_revision_id=draft.current_revision_id,
        principal=OWNER,
        meter=service._services.meter,
        submitted_by=OWNER.user_id,
        estimated_usd=0.25,
        quality_estimated_usd=0.10,
        credential_id=credential.credential_id,
    )
    await session.refresh(gate)
    assert not gate.passed
    with pytest.raises(IllegalTransition):
        await open_submission(
            session,
            OWNER,
            draft_id=draft.draft_id,
            expected_revision_id=draft.current_revision_id,
        )


async def _submit_claim_and_approve(
    client, session, users, draft
) -> tuple[dict, object]:
    await _complete_author_run(session, draft)
    opened = await client.post(
        "/review/submissions",
        headers=as_user(users["contributor"]),
        json={
            "draft_id": str(draft.draft_id),
            "expected_revision_id": str(draft.current_revision_id),
        },
    )
    assert opened.status_code == 201, opened.text
    claimed = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/claim",
        headers=as_user(users["reviewer"]),
    )
    assert claimed.status_code == 200, claimed.text
    approved = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/decision",
        headers=as_user(users["reviewer"]),
        json={"decision": "approve"},
    )
    return opened.json(), approved


async def test_approved_changed_successor_mints_exactly_one_next_task_version(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """A real successor gate promotes its exact changed revision, once."""
    first_draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="successor"
    )
    await _mark_static_checks_passing(session, first_draft)
    await _drive_ladder(session, bundle_storage, first_draft)
    _, first_approval = await _submit_claim_and_approve(
        client, session, users, first_draft
    )
    assert first_approval.status_code == 201, first_approval.text
    v1 = await session.scalar(
        sa.select(Task).where(
            Task.source_draft_revision_id == first_draft.current_revision_id
        )
    )
    assert v1 is not None
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == v1.task_id)
        .values(
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
    )
    await session.refresh(v1)
    assert v1.provenance is TaskProvenance.BENCHMARK_REFERENCE
    assert v1.visibility is TaskVisibility.BENCHMARK

    successor_response = await client.post(
        f"/tasks/{v1.task_id}/drafts", headers=as_user(users["contributor"])
    )
    assert successor_response.status_code == 200, successor_response.text
    successor_id = UUID(successor_response.json()["draft_id"])
    original_revision_id = UUID(successor_response.json()["current"]["revision_id"])
    edited = await client.put(
        f"/drafts/{successor_id}/files/instruction.md",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": str(original_revision_id),
            "content": "The successor has materially different instructions.\n",
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["current"]["harbor_digest"] != v1.digest
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 1

    successor = await create_or_resume_draft(session, bundle_storage, OWNER, v1.task_id)
    successor_revision = await session.get(DraftRevision, successor.current_revision_id)
    assert successor_revision is not None
    await _mark_static_checks_passing(session, successor)
    await _drive_ladder(session, bundle_storage, successor)
    gate = await session.get(DraftRevisionGateResult, successor.current_revision_id)
    assert gate is not None and gate.passed and gate.evidence_history_id is not None

    opened, approved = await _submit_claim_and_approve(
        client, session, users, successor
    )
    assert approved.status_code == 201, approved.text
    v2 = await session.scalar(
        sa.select(Task).where(
            Task.source_draft_revision_id == successor.current_revision_id
        )
    )
    assert v2 is not None
    assert v2.version == v1.version + 1
    assert v2.digest == successor_revision.harbor_digest
    assert v2.archive_digest == successor_revision.manifest_digest
    assert v2.contributor_id == v1.contributor_id
    assert v2.provenance == v1.provenance
    assert v2.visibility == v1.visibility
    assert v2.state == v1.state
    assert v1.superseded_by_task_id == v2.task_id
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 2

    repeated = await client.post(
        f"/review/submissions/{opened['submission_id']}/decision",
        headers=as_user(users["reviewer"]),
        json={"decision": "approve"},
    )
    assert repeated.status_code == 409
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 2


async def test_approved_fork_preserves_parent_digest_and_benchmark_provenance(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """Approved fork preserves parent digest and benchmark provenance."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            REVIEWER,
            write_bundle(tmp_path / "fork-parent", name="runtime/proven-parent"),
            layered=True,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    parent.visibility = TaskVisibility.LISTED
    await session.flush()
    fork = (
        await create_or_resume_fork_draft(
            session,
            bundle_storage,
            OWNER,
            parent.task_id,
            name="learning-fork",
        )
    ).draft
    await _mark_static_checks_passing(session, fork)
    await _drive_ladder(session, bundle_storage, fork)

    _, approved = await _submit_claim_and_approve(client, session, users, fork)

    assert approved.status_code == 201, approved.text
    task = await session.scalar(
        sa.select(Task).where(Task.source_draft_revision_id == fork.current_revision_id)
    )
    assert task is not None
    assert task.forked_from_digest == parent.digest
    assert task.provenance is TaskProvenance.BENCHMARK_REFERENCE
    assert task.visibility is TaskVisibility.PRIVATE
    assert task.version == 1
    assert task.contributor_id == users["contributor"]
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(Task)
                .where(Task.task_id == task.task_id)
                .values(forked_from_digest=None)
            )
            await session.flush()
    await session.refresh(parent)
    assert parent.superseded_by_task_id is None

    parent_lineage = await client.get(
        f"/tasks/{parent.task_id}/forks", headers=as_user(users["reviewer"])
    )
    lineage = await client.get(
        f"/tasks/{parent.task_id}/forks", headers=as_user(users["admin"])
    )
    assert parent_lineage.status_code == lineage.status_code == 200
    assert parent_lineage.json()["drafts"] == []
    assert parent_lineage.json()["tasks"] == []
    assert lineage.json()["drafts"] == []
    assert lineage.json()["tasks"] == [
        {
            "task_id": str(task.task_id),
            "contributor_id": users["contributor"],
            "org": task.org,
            "name": task.name,
            "version": 1,
            "digest": task.digest,
        }
    ]

    successor = await create_or_resume_draft(
        session, bundle_storage, OWNER, task.task_id
    )
    successor = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        successor.draft_id,
        "instruction.md",
        "A second learning revision.\n",
        expected_revision=successor.current_revision_id,
    )
    await _mark_static_checks_passing(session, successor)
    await _drive_ladder(session, bundle_storage, successor)
    _, successor_approved = await _submit_claim_and_approve(
        client, session, users, successor
    )
    assert successor_approved.status_code == 201, successor_approved.text
    successor_task = await session.scalar(
        sa.select(Task).where(
            Task.source_draft_revision_id == successor.current_revision_id
        )
    )
    assert successor_task is not None
    await session.refresh(parent)
    assert successor_task.forked_from_digest == parent.digest
    assert successor_task.version == 2
    await session.refresh(task)
    assert task.superseded_by_task_id == successor_task.task_id
    current_lineage = await client.get(
        f"/tasks/{parent.task_id}/forks", headers=as_user(users["admin"])
    )
    assert current_lineage.status_code == 200
    assert [item["task_id"] for item in current_lineage.json()["tasks"]] == [
        str(successor_task.task_id)
    ]


async def test_unchanged_successor_approval_conflicts_without_partial_promotion(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """The existing digest is a review conflict, never an IntegrityError leak."""
    first_draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="unchanged-successor"
    )
    await _mark_static_checks_passing(session, first_draft)
    await _drive_ladder(session, bundle_storage, first_draft)
    _, first_approval = await _submit_claim_and_approve(
        client, session, users, first_draft
    )
    assert first_approval.status_code == 201, first_approval.text
    v1 = await session.scalar(
        sa.select(Task).where(
            Task.source_draft_revision_id == first_draft.current_revision_id
        )
    )
    assert v1 is not None

    successor_response = await client.post(
        f"/tasks/{v1.task_id}/drafts", headers=as_user(users["contributor"])
    )
    assert successor_response.status_code == 200, successor_response.text
    successor = await create_or_resume_draft(session, bundle_storage, OWNER, v1.task_id)
    await _mark_static_checks_passing(session, successor)
    await _drive_ladder(session, bundle_storage, successor)
    gate = await session.get(DraftRevisionGateResult, successor.current_revision_id)
    assert gate is not None and gate.evidence_history_id is not None
    history = await session.get(GateHistory, gate.evidence_history_id)
    assert history is not None and history.task_id is None

    _, approval = await _submit_claim_and_approve(client, session, users, successor)
    assert approval.status_code == 409
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 1
    assert await session.scalar(sa.select(sa.func.count()).select_from(Review)) == 1
    assert (
        await session.get(Contributor, users["contributor"])
    ).accepted_task_count == 1
    assert history.task_id is None


@pytest.mark.parametrize(
    "loser_decision", [ReviewDecision.APPROVE, ReviewDecision.REJECT]
)
async def test_two_sessions_serialize_draft_decisions_on_submission_row(
    database_url: str,
    bundle_storage,
    tmp_path: Path,
    loser_decision: ReviewDecision,
) -> None:
    """A competing decision waits, refreshes, and loses without partial writes."""
    from alembic import command
    from alembic.config import Config

    database_name = f"ge_draft_approval_race_{uuid4().hex}"
    source_url = sa.engine.make_url(database_url)
    admin_url = source_url.set(database="postgres")
    race_url = source_url.set(database=database_name)
    admin_engine = create_async_engine(
        admin_url, isolation_level="AUTOCOMMIT", poolclass=sa.pool.NullPool
    )
    race_engine = create_async_engine(race_url, poolclass=sa.pool.NullPool)
    created_database = False
    loser_task = None

    def migrate() -> None:
        config = Config(str(API_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(API_ROOT / "migrations"))
        sync_url = race_url.render_as_string(hide_password=False).replace(
            "+asyncpg", "+psycopg"
        )
        config.cmd_opts = Namespace(x=[f"url={sync_url}"])
        command.upgrade(config, "head")

    contributor_id = f"approval-contributor-{uuid4().hex}"
    reviewer_id = f"approval-reviewer-{uuid4().hex}"
    contributor = Principal(user_id=contributor_id, role=Role.CONTRIBUTOR)
    reviewer = Principal(
        user_id=reviewer_id,
        role=Role.CONTRIBUTOR,
        capabilities=frozenset({Capability.CAN_REVIEW}),
    )
    factory = async_sessionmaker(race_engine, expire_on_commit=False)
    try:
        async with admin_engine.connect() as admin:
            await admin.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
        created_database = True
        await asyncio.to_thread(migrate)

        async with factory() as setup:
            setup.add_all(
                [
                    User(
                        user_id=contributor_id,
                        role=Role.CONTRIBUTOR,
                        display_name="Approval Contributor",
                    ),
                    User(
                        user_id=reviewer_id,
                        role=Role.CONTRIBUTOR,
                        display_name="Approval Reviewer",
                    ),
                ]
            )
            await setup.flush()
            setup.add_all(
                [
                    Contributor(
                        user_id=contributor_id,
                        handle=contributor_id,
                    ),
                    UserCapability(
                        user_id=reviewer_id, capability=Capability.CAN_REVIEW
                    ),
                ]
            )
            await setup.flush()
            draft = await create_or_resume_new_draft(
                setup,
                bundle_storage,
                contributor,
                org="race",
                name=f"approval-{uuid4().hex}",
            )
            await _mark_static_checks_passing(setup, draft)
            await _drive_ladder(
                setup,
                bundle_storage,
                draft,
                principal=contributor,
            )
            await _complete_author_run(setup, draft, contributor_id=contributor.user_id)
            submission = await open_submission(
                setup,
                contributor,
                draft_id=draft.draft_id,
                expected_revision_id=draft.current_revision_id,
            )
            await claim(setup, submission, reviewer)
            submission_id = submission.submission_id
            gate = await setup.get(DraftRevisionGateResult, draft.current_revision_id)
            assert gate is not None and gate.evidence_history_id is not None
            history_id = gate.evidence_history_id
            await setup.commit()

        async with factory() as winner, factory() as loser, factory() as observer:
            await winner.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
            await loser.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
            winner_submission = await winner.scalar(
                sa.select(Submission).where(Submission.submission_id == submission_id)
            )
            loser_submission = await loser.scalar(
                sa.select(Submission).where(Submission.submission_id == submission_id)
            )
            assert winner_submission is not None and loser_submission is not None
            await winner.execute(
                sa.select(Submission)
                .where(Submission.submission_id == submission_id)
                .with_for_update()
            )
            loser_pid = await loser.scalar(sa.text("SELECT pg_backend_pid()"))
            loser_task = asyncio.create_task(
                decide(
                    loser,
                    loser_submission,
                    reviewer,
                    loser_decision,
                    storage=bundle_storage,
                )
            )

            wait_event = None
            for _ in range(100):
                wait_event = await observer.scalar(
                    sa.text(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                    ).bindparams(pid=loser_pid)
                )
                if wait_event == "Lock":
                    break
                await asyncio.sleep(0.01)
            assert wait_event == "Lock", "second approval never blocked on Submission"

            await decide(
                winner,
                winner_submission,
                reviewer,
                ReviewDecision.APPROVE,
                storage=bundle_storage,
            )
            await winner.commit()

            with pytest.raises(IllegalTransition):
                await loser_task
            await loser.rollback()

            assert (
                await observer.scalar(sa.select(sa.func.count()).select_from(Task)) == 1
            )
            assert (
                await observer.scalar(sa.select(sa.func.count()).select_from(Review))
                == 1
            )
            accepted = await observer.scalar(
                sa.select(Contributor.accepted_task_count).where(
                    Contributor.user_id == contributor_id
                )
            )
            assert accepted == 1
            history = await observer.get(GateHistory, history_id)
            assert history is not None and history.task_id is not None
    finally:
        if loser_task is not None and not loser_task.done():
            loser_task.cancel()
            with suppress(asyncio.CancelledError):
                await loser_task
        await race_engine.dispose()
        if created_database:
            async with admin_engine.connect() as admin:
                for _ in range(100):
                    connections = await admin.scalar(
                        sa.text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = :name"
                        ).bindparams(name=database_name)
                    )
                    if not connections:
                        break
                    await asyncio.sleep(0.01)
                assert not connections, (
                    f"connections to disposable database {database_name} did not close"
                )
                await admin.exec_driver_sql(f'DROP DATABASE "{database_name}"')
        await admin_engine.dispose()


async def test_successor_approval_and_edit_share_task_then_draft_lock_order(
    database_url: str,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """Approval takes identity, Task, then Draft, as an edit does, so a sealed edit
    cannot deadlock it."""
    from alembic import command
    from alembic.config import Config

    database_name = f"ge_draft_approval_edit_{uuid4().hex}"
    source_url = sa.engine.make_url(database_url)
    admin_url = source_url.set(database="postgres")
    race_url = source_url.set(database=database_name)
    admin_engine = create_async_engine(
        admin_url, isolation_level="AUTOCOMMIT", poolclass=sa.pool.NullPool
    )
    race_engine = create_async_engine(race_url, poolclass=sa.pool.NullPool)
    created_database = False
    approval_task: asyncio.Task[Any] | None = None

    def migrate() -> None:
        config = Config(str(API_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(API_ROOT / "migrations"))
        sync_url = race_url.render_as_string(hide_password=False).replace(
            "+asyncpg", "+psycopg"
        )
        config.cmd_opts = Namespace(x=[f"url={sync_url}"])
        command.upgrade(config, "head")

    contributor_id = f"approval-edit-contributor-{uuid4().hex}"
    reviewer_id = f"approval-edit-reviewer-{uuid4().hex}"
    contributor = Principal(user_id=contributor_id, role=Role.CONTRIBUTOR)
    reviewer = Principal(
        user_id=reviewer_id,
        role=Role.CONTRIBUTOR,
        capabilities=frozenset({Capability.CAN_REVIEW}),
    )
    factory = async_sessionmaker(race_engine, expire_on_commit=False)
    try:
        async with admin_engine.connect() as admin:
            await admin.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
        created_database = True
        await asyncio.to_thread(migrate)

        async with factory() as setup:
            setup.add_all(
                [
                    User(
                        user_id=contributor_id,
                        role=Role.CONTRIBUTOR,
                        display_name="Approval Edit Contributor",
                    ),
                    User(
                        user_id=reviewer_id,
                        role=Role.CONTRIBUTOR,
                        display_name="Approval Edit Reviewer",
                    ),
                ]
            )
            await setup.flush()
            setup.add_all(
                [
                    Contributor(user_id=contributor_id, handle=contributor_id),
                    UserCapability(
                        user_id=reviewer_id, capability=Capability.CAN_REVIEW
                    ),
                ]
            )
            await setup.flush()
            base = (
                await ingest_bundle(
                    setup,
                    bundle_storage,
                    contributor,
                    write_bundle(
                        tmp_path / "approval-edit-base",
                        name=f"race/approval-edit-{uuid4().hex}",
                    ),
                    layered=True,
                )
            ).task
            draft = await create_or_resume_draft(
                setup, bundle_storage, contributor, base.task_id
            )
            draft = await write_draft_file(
                setup,
                bundle_storage,
                contributor,
                draft.draft_id,
                "instruction.md",
                "A successor revision awaiting approval.\n",
                expected_revision=draft.current_revision_id,
            )
            await _mark_static_checks_passing(setup, draft)
            await _drive_ladder(
                setup,
                bundle_storage,
                draft,
                principal=contributor,
            )
            await _complete_author_run(setup, draft, contributor_id=contributor.user_id)
            submission = await open_submission(
                setup,
                contributor,
                draft_id=draft.draft_id,
                expected_revision_id=draft.current_revision_id,
            )
            await claim(setup, submission, reviewer)
            await setup.refresh(base)
            base_task_id = base.task_id
            base_identity = (base.org, base.name)
            draft_id = draft.draft_id
            revision_id = draft.current_revision_id
            submission_id = submission.submission_id
            await setup.commit()

        async with factory() as editor, factory() as approver, factory() as observer:
            await editor.execute(sa.text("SET LOCAL lock_timeout = '3s'"))
            await approver.execute(sa.text("SET LOCAL lock_timeout = '3s'"))
            # An edit's order: the task identity, then its Task row.
            await lock_task_identity(editor, *base_identity)
            await editor.execute(
                sa.select(Task).where(Task.task_id == base_task_id).with_for_update()
            )
            submission = await approver.get(Submission, submission_id)
            assert submission is not None
            approval_pid = await approver.scalar(sa.text("SELECT pg_backend_pid()"))
            approval_task = asyncio.create_task(
                decide(
                    approver,
                    submission,
                    reviewer,
                    ReviewDecision.APPROVE,
                    storage=bundle_storage,
                )
            )

            wait_event = None
            for _ in range(100):
                wait_event = await observer.scalar(
                    sa.text(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                    ).bindparams(pid=approval_pid)
                )
                if wait_event == "Lock":
                    break
                await asyncio.sleep(0.01)
            assert wait_event == "Lock", "approval never waited on the edit's locks"

            with pytest.raises(AuthoringConflict, match="sealed"):
                await write_draft_file(
                    editor,
                    bundle_storage,
                    contributor,
                    draft_id,
                    "instruction.md",
                    "must not edit a submitted revision\n",
                    expected_revision=revision_id,
                )
            await editor.rollback()
            await approval_task
            await approver.commit()

            assert (
                await observer.scalar(sa.select(sa.func.count()).select_from(Task)) == 2
            )
            accepted = await observer.get(Submission, submission_id)
            assert accepted is not None and accepted.state is ReviewState.ACCEPTED
    finally:
        if approval_task is not None and not approval_task.done():
            approval_task.cancel()
            with suppress(asyncio.CancelledError):
                await approval_task
        await race_engine.dispose()
        if created_database:
            async with admin_engine.connect() as admin:
                for _ in range(100):
                    connections = await admin.scalar(
                        sa.text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = :name"
                        ).bindparams(name=database_name)
                    )
                    if not connections:
                        break
                    await asyncio.sleep(0.01)
                assert not connections, (
                    f"connections to disposable database {database_name} did not close"
                )
                await admin.exec_driver_sql(f'DROP DATABASE "{database_name}"')
        await admin_engine.dispose()


async def test_direct_ingest_ignores_an_accepted_draft_reservation(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """Direct ingest ignores an accepted draft reservation."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="accepted-reservation"
    )
    await _mark_static_checks_passing(session, draft)
    await _drive_ladder(session, bundle_storage, draft)
    await _complete_author_run(session, draft)
    opened = await client.post(
        "/review/submissions",
        headers=as_user(users["contributor"]),
        json={
            "draft_id": str(draft.draft_id),
            "expected_revision_id": str(draft.current_revision_id),
        },
    )
    assert opened.status_code == 201, opened.text
    root = await materialise_bundle(
        bundle_storage, draft.manifest_digest, tmp_path / "reserved-raw-bundle"
    )
    with pytest.raises(TaskIdentityInAuthoring):
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    claimed = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/claim",
        headers=as_user(users["reviewer"]),
    )
    assert claimed.status_code == 200, claimed.text
    approved = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/decision",
        headers=as_user(users["reviewer"]),
        json={"decision": "approve"},
    )
    assert approved.status_code == 201, approved.text
    result = await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    assert result.created is False


async def test_submitted_draft_is_sealed_until_changes_are_resubmitted(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """All authoring writers fence the pinned revision until resubmit releases it."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="sealed-revision"
    )
    draft = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/quality/rubric.toml",
        """[judge]
judge = "claude-code"

[[criterion]]
id = "sealed-judge"
description = "This rubric is pinned by submission."
""",
        expected_revision=draft.current_revision_id,
    )
    await _mark_static_checks_passing(session, draft)
    await _drive_ladder(session, bundle_storage, draft)
    await _complete_author_run(session, draft)
    credential = await _quality_credential(session)
    opened = await client.post(
        "/review/submissions",
        headers=as_user(users["contributor"]),
        json={
            "draft_id": str(draft.draft_id),
            "expected_revision_id": str(draft.current_revision_id),
        },
    )
    assert opened.status_code == 201, opened.text

    async def assert_sealed() -> None:
        write = await client.put(
            f"/drafts/{draft.draft_id}/files/instruction.md",
            headers=as_user(users["contributor"]),
            json={
                "expected_revision_id": str(draft.current_revision_id),
                "content": "a forbidden update\n",
            },
        )
        gate = await client.post(
            f"/drafts/{draft.draft_id}/gate",
            headers=as_user(users["contributor"]),
            json={
                "expected_revision_id": str(draft.current_revision_id),
                "estimated_usd": 0.0,
                "quality_estimated_usd": 0.0,
                "credential_id": str(credential.credential_id),
            },
        )
        assert write.status_code == gate.status_code == 409
        with pytest.raises(AuthoringConflict, match="sealed"):
            await revert_draft(
                session,
                bundle_storage,
                OWNER,
                draft.draft_id,
                draft.current_revision_id,
                expected_revision=draft.current_revision_id,
            )
        with pytest.raises(AuthoringConflict, match="sealed"):
            await remove_draft_criterion(
                session,
                bundle_storage,
                OWNER,
                draft.draft_id,
                "sealed-judge",
                expected_revision=draft.current_revision_id,
            )

    await assert_sealed()  # submitted
    claimed = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/claim",
        headers=as_user(users["reviewer"]),
    )
    assert claimed.status_code == 200, claimed.text
    await assert_sealed()  # in_review
    requested = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/decision",
        headers=as_user(users["reviewer"]),
        json={"decision": "request_changes"},
    )
    assert requested.status_code == 201, requested.text
    await assert_sealed()  # changes_requested

    resubmitted = await client.post(
        f"/review/submissions/{opened.json()['submission_id']}/resubmit",
        headers=as_user(users["contributor"]),
    )
    assert resubmitted.status_code == 200, resubmitted.text
    write = await client.put(
        f"/drafts/{draft.draft_id}/files/instruction.md",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": str(draft.current_revision_id),
            "content": "the corrected revision\n",
        },
    )
    assert write.status_code == 200, write.text
    assert write.json()["current"]["revision_id"] != str(draft.current_revision_id)


async def test_quality_failure_is_a_completed_nonpassing_gate_with_exact_evidence(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Quality failure is a completed nonpassing gate with exact evidence."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="quality-fail"
    )
    await _mark_static_checks_passing(session, draft)
    runner = _FakeRunner(draft.harbor_digest, quality_failed="anti_cheating_measures")

    runner, _ = await _drive_ladder(
        session,
        bundle_storage,
        draft,
        runner=runner,
    )

    gate = await session.get(DraftRevisionGateResult, draft.current_revision_id)
    assert gate is not None
    assert gate.checked_at is not None
    assert gate.quality_check_passed is False
    assert gate.outcome is GateOutcome.CHECKS_FAILED
    assert gate.evidence_history_id is None
    quality = await session.scalar(
        sa.select(DraftQualityCheckRun).where(
            DraftQualityCheckRun.revision_id == draft.current_revision_id
        )
    )
    assert quality is not None
    assert quality.trial_id is not None
    assert quality.result_recorded_at is not None
    assert quality.evidence_history_id is None
    public = await read_draft_revision_gate(
        session, OWNER, draft.draft_id, draft.current_revision_id
    )
    assert public.quality_failed_criteria == ("anti_cheating_measures",)


async def test_malformed_quality_evidence_voids_without_sealing_history(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Malformed quality evidence voids without sealing history."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="quality-malformed"
    )
    await _mark_static_checks_passing(session, draft)
    runner = _FakeRunner(draft.harbor_digest, malformed_quality=True)

    runner, _ = await _drive_ladder(
        session,
        bundle_storage,
        draft,
        runner=runner,
    )

    gate = await session.get(DraftRevisionGateResult, draft.current_revision_id)
    assert gate is not None
    assert gate.outcome is GateOutcome.VOID
    assert gate.gate_error is not None
    assert gate.evidence_history_id is None
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(GateHistory)
            .where(GateHistory.draft_revision_id == draft.current_revision_id)
        )
        == 0
    )


async def test_quality_trial_for_a_different_wrapper_cannot_seal_history(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Quality trial for a different wrapper cannot seal history."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="quality-wrong-wrapper"
    )
    await _mark_static_checks_passing(session, draft)
    runner = _FakeRunner(draft.harbor_digest, quality_digest_mismatch=True)

    await _drive_ladder(
        session,
        bundle_storage,
        draft,
        runner=runner,
    )

    gate = await session.get(DraftRevisionGateResult, draft.current_revision_id)
    assert gate is not None
    assert gate.outcome is GateOutcome.VOID
    assert gate.evidence_history_id is None


async def test_sealed_quality_criterion_evidence_is_database_append_only(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Sealed quality criterion evidence is database append only."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="quality-append-only"
    )
    await _mark_static_checks_passing(session, draft)
    runner, _ = await _drive_ladder(
        session,
        bundle_storage,
        draft,
    )
    quality = await session.scalar(
        sa.select(DraftQualityCheckRun).where(
            DraftQualityCheckRun.revision_id == draft.current_revision_id
        )
    )
    assert quality is not None and quality.result_recorded_at is not None

    replay = deepcopy(runner._results["claude-code"]["trial_results"][0])
    replay["verifier_result"]["rewards"]["quality"] = 0.0
    replay_details = deepcopy(runner._quality_details)
    replay_details["quality"]["criteria"][0].update({"raw": "fail", "value": 0})
    await ingest_trial_result(
        session,
        replay,
        job_id=quality.job_id,
        submitted_by=OWNER.user_id,
        resolve_task_by_digest=False,
        _evidence=_TrialEvidence(
            reward_details=replay_details,
            reward_details_present=True,
        ),
    )
    first = await session.scalar(
        sa.select(TrialCriterionResult)
        .where(TrialCriterionResult.trial_id == quality.trial_id)
        .order_by(TrialCriterionResult.criterion_id)
    )
    assert first is not None and first.raw == "pass" and first.score == 1.0

    association_mutations = (
        sa.update(DraftQualityCheckRun)
        .where(DraftQualityCheckRun.job_id == quality.job_id)
        .values(result_recorded_at=None, trial_id=None, evidence_history_id=None),
        sa.delete(DraftQualityCheckRun).where(
            DraftQualityCheckRun.job_id == quality.job_id
        ),
    )
    for mutation in association_mutations:
        with pytest.raises(sa.exc.DBAPIError, match="sealed draft quality run"):
            async with session.begin_nested():
                await session.execute(mutation)

    with pytest.raises(sa.exc.DBAPIError, match="sealed draft quality evidence"):
        async with session.begin_nested():
            await session.execute(
                sa.update(TrialCriterionResult)
                .where(
                    TrialCriterionResult.trial_id == quality.trial_id,
                    TrialCriterionResult.dimension == "quality",
                )
                .values(raw="fail", score=0.0, passed=False)
            )


async def test_enqueue_pins_expected_revision_and_is_idempotent(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Enqueue pins expected revision and is idempotent."""
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="runtime",
        name="pinned-enqueue",
    )

    first = await _enqueue(
        session,
        draft,
    )
    second = await _enqueue(
        session,
        draft,
    )

    assert first.created is True
    assert second.created is False
    assert second.job.job_id == first.job.job_id
    run = await session.get(ValidityGateRun, first.job.job_id)
    assert run is not None
    assert run.task_id is None
    assert run.draft_revision_id == draft.current_revision_id
    assert run.digest == draft.harbor_digest
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0


async def test_pending_quality_child_is_the_idempotent_active_draft_workflow(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Pending quality child is the idempotent active draft workflow."""
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="runtime",
        name="quality-idempotent",
    )
    await _mark_static_checks_passing(session, draft)
    runner = _FakeRunner(draft.harbor_digest)
    service = _service(session, runner, bundle_storage)
    credential = await _quality_credential(session)
    contract = _draft_gate_contract()
    request = dict(
        expected_revision_id=draft.current_revision_id,
        principal=OWNER,
        meter=service._services.meter,
        submitted_by=OWNER.user_id,
        estimated_usd=0.25,
        quality_estimated_usd=0.10,
        credential_id=credential.credential_id,
    )
    await contract.enqueue(session, draft.draft_id, **request)

    quality = None
    for _ in range(6):
        await drive(service)
        quality = await session.scalar(
            sa.select(DraftQualityCheckRun).where(
                DraftQualityCheckRun.revision_id == draft.current_revision_id
            )
        )
        if quality is not None:
            break
    assert quality is not None
    assert quality.result_recorded_at is None

    replay = await contract.enqueue(session, draft.draft_id, **request)

    assert replay.created is False
    assert replay.job.job_id == quality.job_id
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(DraftQualityCheckRun)
        )
        == 1
    )


async def test_active_oracle_replay_requires_the_original_quality_allocation(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Active oracle replay requires the original quality allocation."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="oracle-intent"
    )
    await _mark_static_checks_passing(session, draft)
    runner = _FakeRunner(draft.harbor_digest)
    service = _service(session, runner, bundle_storage)
    credential = await _quality_credential(session)
    contract = _draft_gate_contract()
    request = dict(
        expected_revision_id=draft.current_revision_id,
        principal=OWNER,
        meter=service._services.meter,
        submitted_by=OWNER.user_id,
        estimated_usd=0.25,
        quality_estimated_usd=0.10,
        credential_id=credential.credential_id,
    )
    await contract.enqueue(session, draft.draft_id, **request)
    await drive(service)
    oracle = await session.scalar(
        sa.select(JobSubmission)
        .join(ValidityGateRun, ValidityGateRun.job_id == JobSubmission.job_id)
        .where(ValidityGateRun.rung == GateRung.ORACLE)
    )
    assert oracle is not None and oracle.status is RunStatus.PENDING

    replay = await contract.enqueue(session, draft.draft_id, **request)
    assert replay.created is False and replay.job.job_id == oracle.job_id
    with pytest.raises(GateRunRefused, match="quality_estimated_usd"):
        await contract.enqueue(
            session, draft.draft_id, **{**request, "quality_estimated_usd": 0.11}
        )


async def test_legacy_draft_oracle_without_quality_allocation_fails_closed(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Legacy draft oracle without quality allocation fails closed."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="legacy-quality"
    )
    await _mark_static_checks_passing(session, draft)
    runner = _FakeRunner(draft.harbor_digest)
    service = _service(session, runner, bundle_storage)
    credential = await _quality_credential(session)
    await _draft_gate_contract().enqueue(
        session,
        draft.draft_id,
        expected_revision_id=draft.current_revision_id,
        principal=OWNER,
        meter=service._services.meter,
        submitted_by=OWNER.user_id,
        estimated_usd=0.25,
        credential_id=credential.credential_id,
    )
    for _ in range(4):
        await drive(service)

    gate = await session.get(DraftRevisionGateResult, draft.current_revision_id)
    assert gate is not None and gate.outcome is GateOutcome.VOID
    assert "must be re-run" in (gate.gate_error_detail or "")
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(DraftQualityCheckRun)
        )
        == 0
    )


async def test_enqueue_hides_foreign_draft_and_cannot_bill_its_owner(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Enqueue hides foreign draft and cannot bill its owner."""
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="runtime",
        name="foreign-enqueue",
    )
    contract = _draft_gate_contract()
    service = _service(session, _FakeRunner(draft.harbor_digest), bundle_storage)

    with pytest.raises(AuthoringNotFound):
        await contract.enqueue(
            session,
            draft.draft_id,
            expected_revision_id=draft.current_revision_id,
            principal=REVIEWER,
            meter=service._services.meter,
            submitted_by=OWNER.user_id,
        )

    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(ValidityGateRun)
            .where(ValidityGateRun.draft_revision_id == draft.current_revision_id)
        )
        == 0
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.submitted_by == OWNER.user_id)
        )
        == 0
    )


async def test_enqueue_rejects_submitter_different_from_authorized_principal(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Enqueue rejects submitter different from authorized principal."""
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="runtime",
        name="mismatched-submitter",
    )
    contract = _draft_gate_contract()
    service = _service(session, _FakeRunner(draft.harbor_digest), bundle_storage)

    with pytest.raises(GateRunRefused, match="submitter"):
        await contract.enqueue(
            session,
            draft.draft_id,
            expected_revision_id=draft.current_revision_id,
            principal=OWNER,
            meter=service._services.meter,
            submitted_by=REVIEWER.user_id,
        )

    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(ValidityGateRun)
            .where(ValidityGateRun.draft_revision_id == draft.current_revision_id)
        )
        == 0
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.submitted_by == REVIEWER.user_id)
        )
        == 0
    )


async def test_stale_revision_cannot_be_enqueued_after_an_edit(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Stale revision cannot be enqueued after an edit."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="stale-enqueue"
    )
    edited = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "instruction.md",
        "newer bytes\n",
        expected_revision=draft.current_revision_id,
    )

    with pytest.raises(AuthoringConflict) as caught:
        await _enqueue(
            session,
            draft,
        )

    assert caught.value.current_revision_id == edited.current_revision_id
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(ValidityGateRun)
            .where(ValidityGateRun.draft_revision_id == draft.current_revision_id)
        )
        == 0
    )


async def test_worker_materialises_the_pinned_old_manifest_after_a_later_edit(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Worker materialises the pinned old manifest after a later edit."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="old-revision"
    )
    original = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "instruction.md"
    )
    queued = await _enqueue(
        session,
        draft,
    )
    edited = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "instruction.md",
        "this edit happened after enqueue\n",
        expected_revision=draft.current_revision_id,
    )
    assert edited.current_revision_id != draft.current_revision_id

    root = await prepare_gate_run(
        session, queued.job, storage=bundle_storage, bundle_root=tmp_path / "bundles"
    )

    assert (root / "instruction.md").read_text() == original.content
    assert harbor_content_digest(root) == draft.harbor_digest
    assert root.name == draft.manifest_digest.replace(":", "-")
    assert f'name = "{draft.org}/{draft.name}"' in (root / "task.toml").read_text()


async def test_worker_refuses_materialised_bytes_whose_digest_changed(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Worker refuses materialised bytes whose digest changed."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="corrupt-materialise"
    )
    queued = await _enqueue(
        session,
        draft,
    )

    class _CorruptingStorage:
        def __getattr__(self, name: str):
            return getattr(bundle_storage, name)

        async def materialise_dir(self, digest: str, target: Path) -> None:
            await bundle_storage.materialise_dir(digest, target)
            (target / "instruction.md").write_text("different bytes\n")

    with pytest.raises(GateRunRefused, match="digest"):
        await prepare_gate_run(
            session,
            queued.job,
            storage=_CorruptingStorage(),
            bundle_root=tmp_path / "bundles",
        )


async def test_worker_refuses_a_manifest_whose_task_identity_disagrees_with_draft(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Worker refuses a manifest whose task identity disagrees with draft."""
    source = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="source-identity"
    )
    draft_id, revision_id = uuid4(), uuid4()
    mismatched = TaskDraft(
        draft_id=draft_id,
        contributor_id=OWNER.user_id,
        org="runtime",
        name="database-identity",
        base_task_id=None,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest=source.manifest_digest,
        harbor_digest=source.harbor_digest,
        created_by=OWNER.user_id,
    )
    session.add_all([mismatched, revision])
    await session.flush()
    wished = replace(
        source,
        draft_id=draft_id,
        current_revision_id=revision_id,
        org="runtime",
        name="database-identity",
    )
    queued = await _enqueue(
        session,
        wished,
    )

    with pytest.raises(GateRunRefused, match="identity"):
        await prepare_gate_run(
            session,
            queued.job,
            storage=bundle_storage,
            bundle_root=tmp_path / "bundles",
        )


async def test_ladder_propagates_draft_subject_and_replay_does_not_duplicate_history(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Ladder propagates draft subject and replay does not duplicate history."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="whole-ladder"
    )
    await _mark_static_checks_passing(session, draft)

    runner, _ = await _drive_ladder(session, bundle_storage, draft)

    assert runner.rungs_run == ["nop", "oracle", "claude-code"]
    runs = list(
        await session.scalars(
            sa.select(ValidityGateRun)
            .where(ValidityGateRun.draft_revision_id == draft.current_revision_id)
            .order_by(ValidityGateRun.rung)
        )
    )
    assert [run.rung for run in runs] == [GateRung.NOP, GateRung.ORACLE]
    assert all(run.task_id is None for run in runs)
    assert all(run.digest == draft.harbor_digest for run in runs)
    assert runs[1].predecessor_job_id == runs[0].job_id
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.job_id.in_([run.job_id for run in runs]))
            .order_by(Trial.agent_name)
        )
    )
    assert [(trial.agent_name, trial.task_id) for trial in trials] == [
        ("nop", None),
        ("oracle", None),
    ]

    result_type = _draft_gate_contract().result_type
    projection = await session.get(result_type, draft.current_revision_id)
    assert projection is not None
    assert projection.digest == draft.harbor_digest
    assert projection.nop_reward == 0.0
    assert projection.oracle_reward == 1.0
    assert projection.passed is True
    history = await session.scalar(
        sa.select(GateHistory).where(
            GateHistory.draft_revision_id == draft.current_revision_id
        )
    )
    assert history is not None
    assert history.task_id is None
    assert history.digest == draft.harbor_digest
    quality = await session.scalar(
        sa.select(DraftQualityCheckRun).where(
            DraftQualityCheckRun.revision_id == draft.current_revision_id
        )
    )
    assert quality is not None
    quality_job = await session.get(JobSubmission, quality.job_id)
    assert quality_job is not None and quality_job.estimated_usd == 0.10
    before = (
        projection.nop_reward,
        projection.oracle_reward,
        projection.checked_at,
        projection.evidence_history_id,
    )

    await _draft_gate_contract().record(
        session,
        runs[1].job_id,
        run_status=RunStatus.SUCCEEDED,
        meter=_service(session, runner, bundle_storage)._services.meter,
    )

    await session.refresh(projection)
    assert (
        projection.nop_reward,
        projection.oracle_reward,
        projection.checked_at,
        projection.evidence_history_id,
    ) == before
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(GateHistory)
            .where(GateHistory.draft_revision_id == draft.current_revision_id)
        )
        == 1
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0


async def test_draft_trials_do_not_auto_resolve_an_existing_task_by_same_digest(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Draft trials do not auto resolve an existing task by same digest."""
    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            OWNER,
            write_bundle(tmp_path / "task", name="runtime/same-digest"),
            layered=True,
        )
    ).task
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    assert draft.harbor_digest == task.digest
    runner = _FakeRunner(draft.harbor_digest)
    service = _service(session, runner, bundle_storage)
    queued = await _draft_gate_contract().enqueue(
        session,
        draft.draft_id,
        expected_revision_id=draft.current_revision_id,
        principal=OWNER,
        meter=service._services.meter,
        submitted_by=OWNER.user_id,
        credential_id=(await _quality_credential(session)).credential_id,
    )

    await drive(service)

    trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == queued.job.job_id)
    )
    assert trial is not None
    await session.refresh(task)
    assert trial.task_digest == task.digest
    assert trial.task_id is None
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Task)
            .where(Task.org == task.org, Task.name == task.name)
        )
        == 1
    )


async def test_edit_enqueue_race_rejects_the_stale_revision(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """An enqueue waiting on the draft lock must observe the winning edit."""
    contract = _draft_gate_contract()
    user_id = f"draft-gate-race-{uuid4()}"
    principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    draft_id: UUID | None = None
    old_revision_id: UUID | None = None
    enqueue_task: asyncio.Task[Any] | None = None
    try:
        async with factory() as setup:
            setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
            await setup.flush()
            draft = await create_or_resume_new_draft(
                setup,
                bundle_storage,
                principal,
                # Its own org: committed rows outlive the test; an org has one owner.
                org=user_id,
                name=uuid4().hex,
            )
            draft_id = draft.draft_id
            old_revision_id = draft.current_revision_id
            await setup.commit()

        async with factory() as editor, factory() as enqueuer, factory() as observer:
            await editor.execute(
                sa.select(TaskDraft)
                .where(TaskDraft.draft_id == draft_id)
                .with_for_update()
            )
            edited = await write_draft_file(
                editor,
                bundle_storage,
                principal,
                draft_id,
                "instruction.md",
                "the winning edit\n",
                expected_revision=old_revision_id,
            )
            pid = await enqueuer.scalar(sa.text("SELECT pg_backend_pid()"))
            meter = _service(
                enqueuer, _FakeRunner(edited.harbor_digest), bundle_storage
            )._services.meter
            enqueue_task = asyncio.create_task(
                contract.enqueue(
                    enqueuer,
                    draft_id,
                    expected_revision_id=old_revision_id,
                    principal=principal,
                    meter=meter,
                    submitted_by=user_id,
                )
            )
            wait_event = None
            for _ in range(100):
                wait_event = await observer.scalar(
                    sa.text(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                    ),
                    {"pid": pid},
                )
                if wait_event == "Lock":
                    break
                await asyncio.sleep(0.01)
            assert wait_event == "Lock", "enqueue did not serialize on the draft row"

            await editor.commit()
            with pytest.raises(AuthoringConflict) as caught:
                await enqueue_task
            await enqueuer.rollback()
            assert caught.value.current_revision_id == edited.current_revision_id

        async with factory() as verify:
            assert (
                await verify.scalar(
                    sa.select(sa.func.count())
                    .select_from(JobSubmission)
                    .where(JobSubmission.submitted_by == user_id)
                )
                == 0
            )
    finally:
        if enqueue_task is not None and not enqueue_task.done():
            enqueue_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await enqueue_task
        if draft_id is not None:
            async with isolated_engine.begin() as cleanup:
                await cleanup.execute(
                    sa.text(
                        "DELETE FROM job_submissions WHERE submitted_by = :user_id"
                    ),
                    {"user_id": user_id},
                )
                # Use the production deletion opt-in without changing shared schema.
                await cleanup.execute(
                    sa.text("SELECT set_config('ge.draft_delete', 'on', true)")
                )
                await cleanup.execute(
                    sa.text("DELETE FROM draft_revisions WHERE draft_id = :draft_id"),
                    {"draft_id": draft_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM task_drafts WHERE draft_id = :draft_id"),
                    {"draft_id": draft_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM orgs WHERE name = :user_id"),
                    {"user_id": user_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM users WHERE user_id = :user_id"),
                    {"user_id": user_id},
                )


async def test_a_remote_lane_draft_gate_checks_identity_without_a_tree(
    session, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """SN-U6: on gcpbatch the runner materialises its own copy, so the claim
    checks the draft from its manifest and writes nothing (red before)."""
    import tempfile

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="remote-gate"
    )
    queued = await _enqueue(
        session,
        draft,
    )
    queued.job.environment = "gcpbatch"

    def refuse(*_a, **_k):
        """Fail the test on any filesystem write."""
        raise AssertionError("a remote-lane gate claim must not write a tree")

    monkeypatch.setattr(tempfile, "mkstemp", refuse)
    monkeypatch.setattr(tempfile, "mkdtemp", refuse)
    root = await prepare_gate_run(
        session, queued.job, storage=bundle_storage, bundle_root=tmp_path / "bundles"
    )

    assert root == bundle_path(tmp_path / "bundles", draft.manifest_digest)
    assert not (tmp_path / "bundles").exists()


async def test_a_remote_lane_draft_gate_refuses_a_corrupt_stored_file(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A remote lane draft gate refuses a corrupt stored file."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="remote-corrupt"
    )
    queued = await _enqueue(
        session,
        draft,
    )
    queued.job.environment = "gcpbatch"

    class _CorruptingStorage:
        """The real store, with each revision file's bytes replaced on read."""

        def __getattr__(self, name: str):
            """Everything else from the real store."""
            return getattr(bundle_storage, name)

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            """Return manifests as stored and other objects corrupted."""
            data = await bundle_storage.get_prefix(digest, max_bytes)
            if max_bytes == 1 or data.startswith(b"{"):
                return data
            return b"different bytes\n"

    with pytest.raises(GateRunRefused):
        await prepare_gate_run(
            session,
            queued.job,
            storage=_CorruptingStorage(),
            bundle_root=tmp_path / "bundles",
        )


async def test_a_task_quality_check_materialises_the_manifest_its_oracle_pinned(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork Update may store the task's modes onto another manifest after its oracle
    ran; the quality claim still assembles from the manifest that oracle pinned."""
    from ge_api.services.draft_quality import enqueue_draft_quality_check
    from ge_api.services.gate import enqueue_gate_run
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    root = write_bundle(tmp_path / "bundle")
    ingested = await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    task, meter = ingested.task, NoopCostMeter(MeterSettings())
    pinned = task.archive_digest
    assert pinned is not None
    credential = await _quality_credential(session)
    oracle = await enqueue_gate_run(
        session,
        task,
        meter=meter,
        submitted_by=OWNER.user_id,
        estimated_usd=0.25,
        quality_estimated_usd=0.10,
        quality_credential_id=credential.credential_id,
        rung=GateRung.ORACLE,
    )
    oracle_run = await session.get(ValidityGateRun, oracle.job_id)
    assert oracle_run is not None
    quality = await enqueue_draft_quality_check(
        session, oracle_run, oracle, meter=meter
    )
    script = root / "tests" / "test.sh"
    script.chmod(0o644 if script.stat().st_mode & 0o111 else 0o755)
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    await session.flush()
    assert task.archive_digest != pinned

    wrapper = await prepare_gate_run(
        session, quality.job, storage=bundle_storage, bundle_root=tmp_path / "bundles"
    )

    assert bundle_path(wrapper.parent / "revisions", pinned).is_dir()
    assert not bundle_path(wrapper.parent / "revisions", task.archive_digest).exists()


async def test_quality_check_is_refused_on_a_remote_lane() -> None:
    """Quality checks still require a local lane; Harbor analysis has a CAS wrapper."""
    from types import SimpleNamespace

    from ge_api.db.tables import DraftQualityCheckRun

    class _Session:
        """The one session read the claim makes."""

        async def get(self, model, key):
            """A quality-check row for that model, else nothing."""
            del key
            return object() if model is DraftQualityCheckRun else None

    job = SimpleNamespace(job_id=uuid4(), environment="gcpbatch", harbor_job_config={})
    with pytest.raises(GateRunRefused, match="local lane, not gcpbatch"):
        await prepare_gate_run(  # type: ignore[arg-type]
            _Session(), job, storage=None, bundle_root=Path("bundles")
        )


async def test_cancelled_analysis_records_terminal_history(
    session, users, bundle_storage, monkeypatch
) -> None:
    """Worker cancellation preserves the analysis outcome even without a result file."""
    from ge_api.db.tables import TrialAnalysis

    source = Trial(
        trial_id=uuid4(),
        trial_name="source",
        task_name="analysis/source",
        agent_name="nop",
        submitted_by=OWNER.user_id,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    job = JobSubmission(
        submitted_by=OWNER.user_id,
        kind="trial_analyze",
        status=RunStatus.RUNNING,
        harbor_job_config={"agents": [{"name": "nop", "model_name": "noop"}]},
        external_ref="analysis-cancelled",
        environment="docker",
        credentials=[],
        gateway_route=None,
        model_route=None,
    )
    session.add_all([source, job])
    await session.flush()
    analysis = TrialAnalysis(
        job_id=job.job_id, source_trial_id=source.trial_id, agent="nop", model="noop"
    )
    session.add(analysis)
    await session.flush()
    runner = _FakeRunner("sha256:" + "a" * 64)
    service = _service(session, runner, bundle_storage)

    async def no_output(handle):
        """A cancelled Harbor process may not have written an aggregate."""
        raise FileNotFoundError("cancelled before output")

    async def acknowledge(*args):
        """Leave cleanup to its existing tests after actual terminal recording."""
        return None

    monkeypatch.setattr(runner, "collect", no_output)
    monkeypatch.setattr(service, "_cleanup_and_ack_terminal", acknowledge)
    handle = RunHandle(
        job_id=job.job_id, status=RunStatus.CANCELLED, external_ref=job.external_ref
    )
    await service._finish_terminal(session, job, handle, handle)
    await session.refresh(analysis)
    assert analysis.result_recorded_at is not None
    assert analysis.error == "analysis job cancelled"


@pytest.mark.parametrize(
    "path", ["queued", "inactive", "exhausted", "provider-blocked"]
)
async def test_direct_cancelled_analysis_ack_records_history(
    session, users, bundle_storage, monkeypatch, path
) -> None:
    """Direct cancellation acknowledgement records and preserves analysis history."""
    from ge_api.db.tables import TrialAnalysis
    from ge_core.harbor.evidence import EvidenceCleanupResult
    from ge_core.ports.runner import RuntimeState

    source = Trial(
        trial_id=uuid4(),
        trial_name="source",
        task_name="analysis/source",
        agent_name="nop",
        submitted_by=OWNER.user_id,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    job = JobSubmission(
        submitted_by=OWNER.user_id,
        kind="trial_analyze",
        status=RunStatus.PENDING if path == "queued" else RunStatus.RUNNING,
        harbor_job_config={},
        environment="docker",
        credentials=[],
        gateway_route=None,
        model_route=None,
        provider_phases=[],
        max_attempts=1,
    )
    session.add_all([source, job])
    await session.flush()
    analysis = TrialAnalysis(
        job_id=job.job_id, source_trial_id=source.trial_id, agent="nop", model="noop"
    )
    session.add(analysis)
    await session.flush()
    service = _service(session, _FakeRunner("sha256:" + "a" * 64), bundle_storage)

    async def runtime_state(_job):
        """Represent a queued job or a runner that proves no process remains."""
        return None if path == "queued" else RuntimeState.INACTIVE

    async def cleanup(_job):
        """Exhaust the configured cleanup bound only for the stalled paths."""
        return EvidenceCleanupResult(
            complete=path in ("queued", "inactive"),
            progressed=False,
            provider_blocked=path == "provider-blocked",
        )

    monkeypatch.setattr(service, "_runtime_state", runtime_state)
    monkeypatch.setattr(service, "_discard_run_secrets", cleanup)
    outcome = await service._finish_cancellation(session, job, finish=True)
    await session.refresh(job)
    await session.refresh(analysis)
    assert outcome.status is RunStatus.CANCELLED
    assert job.status is RunStatus.CANCELLED
    expected_error = {
        "queued": "analysis job cancelled",
        "inactive": "analysis job cancelled",
        "exhausted": "runtime cleanup made no progress",
        "provider-blocked": "runtime cleanup blocked by provider liveness",
    }[path]
    assert analysis.result_recorded_at is not None
    assert analysis.error == expected_error
    recorded_at = analysis.result_recorded_at
    job.last_error = "later acknowledgement must preserve the original outcome"
    await service._ack_terminal(session, job, status=RunStatus.CANCELLED)
    await session.refresh(analysis)
    assert analysis.result_recorded_at == recorded_at
    assert analysis.error == expected_error
