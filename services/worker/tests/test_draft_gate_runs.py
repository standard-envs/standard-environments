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




