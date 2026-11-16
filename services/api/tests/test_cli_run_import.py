"""Project one multi-task CLI job into ordinary task runs plus analyses."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CLI_TASK_RUN,
    CLI_TRIAL_ANALYSIS,
    Agent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CliJobImport,
    Dataset,
    Job,
    JobSubmission,
    Model,
    Task,
    Trial,
    TrialAnalysis,
    TrialReward,
    User,
)
from ge_api.services import cli_run_import, results
from ge_api.services.cli_run_artifacts import (
    CliAnalysisArtifact,
    CliTrialArtifact,
    DatasetRunInventory,
)
from ge_api.services.cli_run_import import (
    CliRunArtifactError,
    CliRunImportConflict,
    CliRunImportReport,
    apply_cli_run_import,
    plan_cli_run_import,
)
from ge_api.services.results import _TrialCandidate, _TrialEvidence
from ge_api.services.runs import HARBOR_RUN_KIND, RunFilters, list_runs
from ge_api.services.trial_analysis import TRIAL_ANALYZE_KIND
from ge_api.testing import as_user
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import task_reference_digest
from ge_core.layer_manifest import decode_layer_manifest
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

ADMIN = Principal(user_id="dev-admin", role=Role.ADMIN)


def _typed_calls_evidence(trial: Path) -> _TrialEvidence:
    from ge_core.harbor.attempt_outcome import collect_agent_model_call_evidence

    agent = trial / "agent"
    agent.mkdir(exist_ok=True)
    (agent / "trajectory.json").write_text(
        json.dumps({"steps": [{"source": "agent", "model_name": "openai/gpt-oss"}] * 3})
    )
    count, digest = collect_agent_model_call_evidence(trial)
    return _TrialEvidence(agent_model_calls=count, agent_model_calls_digest=digest)


async def test_prelock_trial_identities_has_one_order_for_reversed_datasets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    async def lock_identity(session, lock_key):
        del session
        calls.append(lock_key)

    monkeypatch.setattr(results, "_lock_runtime_identity", lock_identity)
    alpha = {
        "agent_info": {
            "name": "agy",
            "version": "2",
            "model_info": {"name": "gpt-5.5", "provider": "openai"},
        }
    }
    beta = {
        "agent_info": {
            "name": "claude-code",
            "version": "1",
            "model_info": {"name": "claude-sonnet", "provider": "anthropic"},
        }
    }

    await results.prelock_trial_identities(  # type: ignore[arg-type]
        object(), [beta, alpha, beta]
    )
    forward = tuple(calls)
    calls.clear()
    await results.prelock_trial_identities(  # type: ignore[arg-type]
        object(), [alpha, beta, alpha]
    )

    assert tuple(calls) == forward
    assert len(calls) == 4

    reserved_cycle: dict[str, object] = {}
    reserved_cycle["self"] = reserved_cycle
    calls.clear()
    await results.prelock_trial_identities(  # type: ignore[arg-type]
        object(), [{**alpha, "_ge_excessive": reserved_cycle}]
    )
    assert calls == [
        results._runtime_identity_lock_key("agent", ("agy", "2")),
        results._runtime_identity_lock_key("model", ("gpt-5.5", "openai")),
    ]


async def test_prelock_trial_identities_bounds_lock_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    async def lock_identity(session, lock_key):
        del session
        calls.append(lock_key)

    monkeypatch.setattr(results, "_lock_runtime_identity", lock_identity)
    trials = [
        {
            "agent_info": {
                "name": f"agent-{index}",
                "version": "1",
                "model_info": {
                    "name": f"model-{index}",
                    "provider": "provider",
                },
            }
        }
        for index in range(5_000)
    ]

    await results.prelock_trial_identities(  # type: ignore[arg-type]
        object(), trials
    )

    assert len(calls) <= 2 * results._RUNTIME_IDENTITY_LOCK_STRIPES
    assert len(calls) == len(set(calls))


def test_runtime_identity_lock_keys_are_stable_and_domain_separated() -> None:
    identity = ("agy", "2")

    agent_key = results._runtime_identity_lock_key("agent", identity)

    assert agent_key == results._runtime_identity_lock_key("agent", identity)
    assert agent_key != results._runtime_identity_lock_key("model", identity)
    assert -(2**63) <= agent_key < 2**63


@pytest.mark.parametrize(
    ("intern", "identity"),
    [
        (results._intern_agent, {"name": "agy", "version": 2}),
        (results._intern_model, {"name": "gpt-5.5", "provider": 7}),
    ],
)
async def test_non_string_identity_fields_are_rejected_before_upsert(
    intern, identity: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match="must be a string"):
        await intern(object(), identity)


async def test_preserve_artifacts_translates_expected_io_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve artifacts translates expected io failure."""
    job = type("Job", (), {"output_dir": None})()
    trial = object()

    class Session:
        async def get(self, model, identity):
            return job if model is JobSubmission else trial

        async def flush(self) -> None:
            pytest.fail("failed artifact preservation flushed the session")

    async def store(*args: object, **kwargs: object) -> None:
        raise OSError("source trial became unreadable")

    monkeypatch.setattr(cli_run_import, "store_cli_trial_artifacts", store)

    with pytest.raises(
        CliRunArtifactError,
        match="artifact preservation failed.*source trial became unreadable",
    ):
        await cli_run_import._preserve_artifacts(
            Session(),  # type: ignore[arg-type]
            job_id=uuid4(),
            trial_id=uuid4(),
            trial_name="task-a__trial",
            source_job_dir=tmp_path / "job",
            source_trial_dir=tmp_path / "job/task-a__trial",
            storage=object(),  # type: ignore[arg-type]
            snapshot_root=tmp_path / "cache",
        )


async def test_preserve_artifacts_does_not_translate_programmer_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve artifacts does not translate programmer errors."""
    job = type("Job", (), {"output_dir": None})()
    trial = object()

    class Session:
        async def get(self, model, identity):
            return job if model is JobSubmission else trial

    async def store(*args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected implementation defect")

    monkeypatch.setattr(cli_run_import, "store_cli_trial_artifacts", store)

    with pytest.raises(AssertionError, match="unexpected implementation defect"):
        await cli_run_import._preserve_artifacts(
            Session(),  # type: ignore[arg-type]
            job_id=uuid4(),
            trial_id=uuid4(),
            trial_name="task-a__trial",
            source_job_dir=tmp_path / "job",
            source_trial_dir=tmp_path / "job/task-a__trial",
            storage=object(),  # type: ignore[arg-type]
            snapshot_root=tmp_path / "cache",
        )


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _commit(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[:40]


async def _publication(session) -> tuple[UUID, list[Task]]:
    dataset = Dataset(
        name="example/benchmark",
        org="example",
        version="1.0.0",
        content_hash=_digest("dataset"),
        task_count=3,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="git_commit",
            source_revision_value=_commit("source"),
            manifest_digest=_digest("manifest"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="harbor-convert",
            converter_version="1",
            converter_source_commit=_commit("converter"),
            converter_mapping_digest=_digest("mapping"),
            harbor_version="1",
            source_upstream="https://example.invalid/benchmark",
            source_digest=_digest("source"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            created_by=ADMIN.user_id,
        )
    )
    await session.flush()
    tasks: list[Task] = []
    for ordinal, marker in enumerate(("a", "b", "c")):
        task = Task(
            org="example",
            name=f"task-{marker}",
            version=1,
            digest=_digest(f"canonical-{marker}"),
            archive_digest=_digest(f"archive-{marker}"),
            contributor_id=ADMIN.user_id,
            title=f"Task {marker}",
            domain="science",
            state=ReviewState.DRAFT,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
        session.add(task)
        await session.flush()
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset.dataset_id,
                ordinal=ordinal,
                source_task_id=f"task-{marker}",
                harbor_name=f"example/task-{marker}",
                bundle_path=f"tasks/task-{marker}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=_digest(f"bundle-{marker}"),
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=1,
                dimensions=["reward"],
                app_identities=[],
            )
        )
        tasks.append(task)
    await session.flush()
    return dataset.dataset_id, tasks


async def _publication_sharing_tasks(session, tasks: list[Task]) -> UUID:
    dataset = Dataset(
        name="example/benchmark",
        org="example",
        version="2.0.0",
        content_hash=_digest("dataset-v2"),
        task_count=len(tasks),
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="git_commit",
            source_revision_value=_commit("source-v2"),
            manifest_digest=_digest("manifest-v2"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="harbor-convert",
            converter_version="1",
            converter_source_commit=_commit("converter-v2"),
            converter_mapping_digest=_digest("mapping-v2"),
            harbor_version="1",
            source_upstream="https://example.invalid/benchmark",
            source_digest=_digest("source-v2"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            created_by=ADMIN.user_id,
        )
    )
    for ordinal, task in enumerate(tasks):
        marker = chr(ord("a") + ordinal)
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset.dataset_id,
                ordinal=ordinal,
                source_task_id=f"task-{marker}",
                harbor_name=f"example/task-{marker}",
                bundle_path=f"tasks/task-{marker}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=_digest(f"bundle-v2-{marker}"),
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=1,
                dimensions=["reward"],
                app_identities=[],
            )
        )
    await session.flush()
    return dataset.dataset_id


def _candidate(payload: dict[str, object]) -> _TrialCandidate:
    return _TrialCandidate(result=payload, evidence=_TrialEvidence())


def _inventory(root: Path) -> DatasetRunInventory:
    source_job_id = uuid4()
    source_job_dir = root / "source-job"
    source_job_dir.mkdir(parents=True)
    (source_job_dir / "job.log").write_text("source log\n")
    source_job = {
        "id": str(source_job_id),
        "started_at": "2026-08-25T22:02:16Z",
        "finished_at": "2026-08-25T22:05:54Z",
        "n_total_trials": 3,
        "stats": {"n_completed_trials": 3, "n_errored_trials": 0},
    }
    trials: list[CliTrialArtifact] = []
    for marker in ("a", "b", "c"):
        source_trial_id = uuid4()
        source_trial_name = f"task-{marker}__trial"
        historical_digest = _digest(f"canonical-{marker}")
        source_payload: dict[str, object] = {
            "id": str(source_trial_id),
            "trial_name": source_trial_name,
            "task_name": f"example/task-{marker}",
            "_lock_task_digest": historical_digest,
            "agent_info": {
                "name": "codex",
                "version": "1",
                "model_info": {"name": "gpt-5.5", "provider": "openai"},
            },
            "verifier_result": {"rewards": {"reward": 1.0}},
            "started_at": "2026-08-25T22:02:16Z",
            "finished_at": "2026-08-25T22:03:16Z",
            "exception_info": None,
        }
        source_trial_dir = source_job_dir / source_trial_name
        (source_trial_dir / "agent").mkdir(parents=True)
        (source_trial_dir / "verifier").mkdir()
        (source_trial_dir / "agent/trajectory.json").write_text('{"steps": []}\n')
        (source_trial_dir / "agent/codex.txt").write_text("done\n")
        (source_trial_dir / "verifier/reward-details.json").write_text("{}\n")
        analysis_job_id = uuid4()
        analysis_trial_id = uuid4()
        analysis_trial_name = f"analysis-{marker}"
        analysis_job_dir = root / "analysis" / marker
        analysis_trial_dir = analysis_job_dir / analysis_trial_name
        (analysis_trial_dir / "agent").mkdir(parents=True)
        (analysis_trial_dir / "agent/trajectory.json").write_text('{"steps": []}\n')
        analysis_payload: dict[str, object] = {
            "id": str(analysis_trial_id),
            "trial_name": analysis_trial_name,
            "task_name": f"analyze-{source_trial_name}",
            "_lock_task_digest": _digest(f"analysis-lock-{marker}"),
            "agent_info": {
                "name": "codex",
                "version": "1",
                "model_info": {"name": "gpt-5.5", "provider": "openai"},
            },
            "verifier_result": {"rewards": {"reward": 1.0}},
            "finished_at": "2026-08-25T22:06:16Z",
            "exception_info": None,
        }
        report = {
            "summary": f"legitimate analysis {marker}",
            "checks": {
                "reward_hacking": {
                    "outcome": "pass",
                    "explanation": "no manipulation",
                },
                "task_specification": {
                    "outcome": "pass",
                    "explanation": "well specified",
                },
            },
        }
        analysis = CliAnalysisArtifact(
            source_harbor_job_id=analysis_job_id,
            source_analysis_trial_id=analysis_trial_id,
            target_trial_name=source_trial_name,
            job_ref=f"jobs/example/analyze/{marker}",
            trial_ref=f"jobs/example/analyze/{marker}/analysis-{marker}",
            job_digest=_digest(f"analysis-job-{marker}"),
            trial_digest=_digest(f"analysis-trial-{marker}"),
            report_digest=_digest(f"analysis-report-{marker}"),
            report=report,
            agent="codex",
            model="openai/gpt-5.5",
            job_payload={
                "id": str(analysis_job_id),
                "n_total_trials": 1,
                "stats": {"n_completed_trials": 1, "n_errored_trials": 0},
            },
            trial_candidate=_candidate(analysis_payload),
            source_job_dir=analysis_job_dir,
            source_trial_dir=analysis_trial_dir,
        )
        trials.append(
            CliTrialArtifact(
                catalog_dataset_id="example/benchmark",
                verification_run_id="accepted-run",
                source_harbor_job_id=source_job_id,
                source_trial_id=source_trial_id,
                trial_name=source_trial_name,
                task_name=f"example/task-{marker}",
                source_task_id_hint=f"task-{marker}",
                executed_task_digest=historical_digest,
                job_ref="jobs/example/source/run",
                trial_ref=f"jobs/example/source/run/{source_trial_name}",
                job_digest=_digest("source-job"),
                trial_digest=_digest(f"source-trial-{marker}"),
                job_payload=source_job,
                trial_candidate=_candidate(source_payload),
                source_job_dir=source_job_dir,
                source_trial_dir=source_trial_dir,
                analysis=analysis,
            )
        )
    return DatasetRunInventory("example/benchmark", "accepted-run", tuple(trials))


async def _apply(session, inventory: DatasetRunInventory, root: Path):
    """Apply *inventory* from *root* as the importer."""
    return await apply_cli_run_import(
        session,
        inventory,
        ADMIN,
        storage=LocalFileStorage(root / "objects"),
        snapshot_root=root / "artifact-cache",
    )


def _with_runtime_identities(
    inventory: DatasetRunInventory, names: tuple[str, ...]
) -> DatasetRunInventory:
    def candidate_with_identity(
        candidate: _TrialCandidate, name: str
    ) -> _TrialCandidate:
        payload = dict(candidate.result)
        agent_info = dict(payload.get("agent_info") or {})
        model_info = dict(agent_info.get("model_info") or {})
        agent_info.update(
            name=name,
            version="1",
            model_info={
                **model_info,
                "name": f"model-{name}",
                "provider": "test-provider",
            },
        )
        payload["agent_info"] = agent_info
        return replace(candidate, result=payload)

    return replace(
        inventory,
        trials=tuple(
            replace(
                artifact,
                trial_candidate=candidate_with_identity(artifact.trial_candidate, name),
                analysis=replace(
                    artifact.analysis,
                    agent=name,
                    model=f"test-provider/model-{name}",
                    trial_candidate=candidate_with_identity(
                        artifact.analysis.trial_candidate, name
                    ),
                ),
            )
            for artifact, name in zip(inventory.trials, names, strict=True)
        ),
    )


@pytest.mark.parametrize("second_import_kind", ["cli", "batch"])
async def test_reversed_dataset_identity_orders_do_not_deadlock(
    isolated_engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    second_import_kind: str,
) -> None:
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    suffix = uuid4().hex[:12]
    alpha = f"agy-{suffix}"
    beta = f"claude-code-{suffix}"
    first = _with_runtime_identities(
        _inventory(tmp_path / "first"), (alpha, beta, alpha)
    )
    second = _with_runtime_identities(
        _inventory(tmp_path / "second"), (beta, alpha, beta)
    )
    batch_job_id = uuid4()
    async with factory() as setup:
        setup.add(
            User(
                user_id=ADMIN.user_id,
                role=ADMIN.role,
                display_name="CLI import race admin",
            )
        )
        await setup.flush()
        first_dataset_id, tasks = await _publication(setup)
        second_dataset_id = await _publication_sharing_tasks(setup, tasks)
        setup.add(
            cli_run_import._submission(
                job_id=batch_job_id,
                kind=HARBOR_RUN_KIND,
                task_id=tasks[0].task_id,
                payload=second.trials[0].job_payload,
                principal=ADMIN,
                status=RunStatus.SUCCEEDED,
            )
        )
        await setup.commit()

    first = replace(
        first,
        publication_dataset_id=first_dataset_id,
    )
    second = replace(
        second,
        publication_dataset_id=second_dataset_id,
    )

    first_locks = asyncio.Barrier(2)
    unordered_upserts = asyncio.Barrier(2)
    lock_calls_by_task: dict[object, int] = {}
    intern_calls_by_task: dict[object, int] = {}
    prelocked_tasks: set[object] = set()
    original_lock_identity = results._lock_runtime_identity
    original_intern_agent = results._intern_agent

    async def synchronize_first_identity_lock(session, lock_key):
        task = asyncio.current_task()
        assert task is not None
        prelocked_tasks.add(task)
        call_count = lock_calls_by_task.get(task, 0)
        lock_calls_by_task[task] = call_count + 1
        if call_count == 0:
            await asyncio.wait_for(first_locks.wait(), timeout=5)
        return await original_lock_identity(session, lock_key)

    async def synchronize_unordered_agent_upsert(session, agent_info):
        task = asyncio.current_task()
        assert task is not None
        call_count = intern_calls_by_task.get(task, 0)
        intern_calls_by_task[task] = call_count + 1
        if task not in prelocked_tasks and call_count == 0:
            await asyncio.wait_for(unordered_upserts.wait(), timeout=5)
        return await original_intern_agent(session, agent_info)

    monkeypatch.setattr(
        results, "_lock_runtime_identity", synchronize_first_identity_lock
    )
    monkeypatch.setattr(results, "_intern_agent", synchronize_unordered_agent_upsert)

    async def apply_and_commit(inventory: DatasetRunInventory, root: Path):
        async with factory() as session:
            report = await _apply(session, inventory, root)
            await session.commit()
            return report

    async def ingest_batch_and_commit():
        async with factory() as session:
            summary = await results.ingest_job_result(
                session,
                batch_job_id,
                second.trials[0].job_payload,
                submitted_by=ADMIN.user_id,
                credential_source=CredentialSource.UNKNOWN,
                resolve_task_by_digest=False,
                _trial_candidates=[item.trial_candidate for item in second.trials],
                _record_harbor_job_id=False,
                _task_id_overrides={
                    item.source_trial_id: task.task_id
                    for item, task in zip(second.trials, tasks, strict=True)
                },
            )
            await session.commit()
            return summary

    second_import = (
        apply_and_commit(second, tmp_path / "second-store")
        if second_import_kind == "cli"
        else ingest_batch_and_commit()
    )
    first_report, second_result = await asyncio.wait_for(
        asyncio.gather(
            apply_and_commit(first, tmp_path / "first-store"),
            second_import,
        ),
        timeout=20,
    )

    assert (first_report.created_runs, first_report.created_analyses) == (3, 3)
    if second_import_kind == "cli":
        assert isinstance(second_result, CliRunImportReport)
        assert (second_result.created_runs, second_result.created_analyses) == (3, 3)
    else:
        assert second_result.n_trials == 3
        assert second_result.n_quarantined == 0
    async with factory() as reader:
        assert (
            await reader.scalar(
                sa.select(sa.func.count())
                .select_from(Agent)
                .where(Agent.name.in_((alpha, beta)))
            )
            == 2
        )
        assert (
            await reader.scalar(
                sa.select(sa.func.count())
                .select_from(Model)
                .where(Model.name.in_((f"model-{alpha}", f"model-{beta}")))
            )
            == 2
        )


async def test_quarantined_trial_does_not_leave_prelocked_identities(
    isolated_engine, tmp_path: Path
) -> None:
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    suffix = uuid4().hex[:12]
    agent_name = f"quarantined-agent-{suffix}"
    model_name = f"quarantined-model-{suffix}"
    artifact = _inventory(tmp_path / "quarantine").trials[0]
    candidate = (
        _with_runtime_identities(
            replace(
                _inventory(tmp_path / "candidate"),
                trials=(artifact,),
            ),
            (agent_name,),
        )
        .trials[0]
        .trial_candidate
    )
    payload = dict(candidate.result)
    credential_bearing_digest = _digest(f"credential-bearing-{suffix}")
    payload["_lock_task_digest"] = credential_bearing_digest
    candidate = replace(candidate, result=payload)
    job_id = uuid4()

    async with factory() as setup:
        setup.add(
            User(
                user_id=ADMIN.user_id,
                role=ADMIN.role,
                display_name="CLI quarantine admin",
            )
        )
        setup.add(
            cli_run_import._submission(
                job_id=job_id,
                kind=HARBOR_RUN_KIND,
                task_id=None,
                payload=artifact.job_payload,
                principal=ADMIN,
                status=RunStatus.SUCCEEDED,
            )
        )
        await setup.commit()

    def redact_digest(value: str) -> str:
        return "[redacted:credential]" if value == credential_bearing_digest else value

    async with factory() as session:
        summary = await results.ingest_job_result(
            session,
            job_id,
            artifact.job_payload,
            submitted_by=ADMIN.user_id,
            scrub=redact_digest,
            _trial_candidates=[candidate],
            _record_harbor_job_id=False,
        )
        await session.commit()

    assert summary.n_trials == 0
    assert summary.n_quarantined == 1
    async with factory() as reader:
        assert (
            await reader.scalar(
                sa.select(sa.func.count())
                .select_from(Agent)
                .where(Agent.name == agent_name)
            )
            == 0
        )
        assert (
            await reader.scalar(
                sa.select(sa.func.count())
                .select_from(Model)
                .where(Model.name == model_name)
            )
            == 0
        )


async def test_apply_projects_three_normal_runs_and_three_attached_analyses(
    session, users, tmp_path: Path
) -> None:
    dataset_id, tasks = await _publication(session)
    shared_dataset_id = await _publication_sharing_tasks(session, tasks)
    inventory = replace(_inventory(tmp_path), publication_dataset_id=dataset_id)

    report = await _apply(session, inventory, tmp_path)

    assert report.created_runs == 3
    assert report.created_analyses == 3
    assert report.artifact_snapshots_attached == 6
    assert report.conflicts == 0
    runs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(JobSubmission.kind == HARBOR_RUN_KIND)
            .order_by(JobSubmission.task_id)
        )
    )
    assert len(runs) == 3
    assert {run.task_id for run in runs} == {task.task_id for task in tasks}
    analysis_jobs = list(
        await session.scalars(
            sa.select(JobSubmission).where(JobSubmission.kind == TRIAL_ANALYZE_KIND)
        )
    )
    assert len(analysis_jobs) == 3
    assert {job.task_id for job in analysis_jobs} == {task.task_id for task in tasks}
    assert {job.orchestration for job in (*runs, *analysis_jobs)} == {"external"}
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(TrialAnalysis)) == 3
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(CliJobImport)) == 6
    )

    for artifact, task in zip(inventory.trials, tasks, strict=True):
        trial = await session.get(Trial, artifact.source_trial_id)
        assert trial is not None
        assert trial.task_id == task.task_id
        assert trial.task_digest == artifact.executed_task_digest
        analysis = await session.scalar(
            sa.select(TrialAnalysis).where(
                TrialAnalysis.source_trial_id == artifact.source_trial_id
            )
        )
        assert analysis is not None
        assert analysis.report == artifact.analysis.report
        analyzer_trial = await session.get(
            Trial, artifact.analysis.source_analysis_trial_id
        )
        assert analyzer_trial is not None
        assert analyzer_trial.task_id is None
        analysis_provenance = await session.get(CliJobImport, analysis.job_id)
        assert analysis_provenance is not None
        assert analysis_provenance.canonical_task_id == task.task_id
        assert analysis_provenance.canonical_task_digest == task.digest
        assert analysis_provenance.dataset_id == dataset_id

    assert all(
        row.harbor_job_id is None
        for row in await session.scalars(sa.select(Job).order_by(Job.job_id))
    )
    assert {
        row.projection_kind for row in await session.scalars(sa.select(CliJobImport))
    } == {CLI_TASK_RUN, CLI_TRIAL_ANALYSIS}
    assert report.observed_task_run_count == 3
    assert report.catalog_dataset_id == "example/benchmark"

    visible, total = await list_runs(
        session, ADMIN, RunFilters(dataset_id=dataset_id), limit=50, offset=0
    )
    assert total == 3
    assert {row.job.task_id for row in visible} == {task.task_id for task in tasks}
    assert all(len(row.trial_ids) == 1 for row in visible)
    shared_visible, shared_total = await list_runs(
        session, ADMIN, RunFilters(dataset_id=shared_dataset_id), limit=50, offset=0
    )
    assert shared_total == 3
    assert {row.job.job_id for row in shared_visible} == {
        row.job.job_id for row in visible
    }
    for task in tasks:
        task_rows, task_total = await list_runs(
            session, ADMIN, RunFilters(task_id=task.task_id), limit=50, offset=0
        )
        assert task_total == 1
        assert task_rows[0].job.task_id == task.task_id


async def test_imported_analyses_are_exact_and_disclose_no_local_paths(
    client, session, users, tmp_path: Path
) -> None:
    await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)

    for artifact in inventory.trials:
        imported_analysis = await session.scalar(
            sa.select(TrialAnalysis).where(
                TrialAnalysis.source_trial_id == artifact.source_trial_id
            )
        )
        assert imported_analysis is not None
        response = await client.get(
            f"/trials/{artifact.source_trial_id}/analysis",
            headers=as_user("dev-reviewer"),
        )

        assert response.status_code == 200, response.text
        body = response.json()
        recorded_at = imported_analysis.result_recorded_at.isoformat()
        assert body == {
            "job_id": str(imported_analysis.job_id),
            "source_trial_id": str(artifact.source_trial_id),
            "status": "succeeded",
            "agent": artifact.analysis.agent,
            "model": artifact.analysis.model,
            "report": artifact.analysis.report,
            "error": None,
            "created_at": imported_analysis.created_at.isoformat().replace(
                "+00:00", "Z"
            ),
            "result_recorded_at": recorded_at.replace("+00:00", "Z"),
            "report_available": True,
        }
        serialized = json.dumps(body)
        assert artifact.job_ref not in serialized
        assert artifact.trial_ref not in serialized
        assert artifact.analysis.job_ref not in serialized
        assert artifact.analysis.trial_ref not in serialized
        assert "trial_uri" not in serialized
        assert "harbor_job_config" not in serialized


async def test_plan_is_read_only_and_replay_is_idempotent(
    session, users, tmp_path: Path
) -> None:
    await _publication(session)
    inventory = _inventory(tmp_path)

    planned = await plan_cli_run_import(session, inventory, ADMIN)
    assert planned.dry_run is True
    assert planned.would_create_runs == 3
    assert planned.would_create_analyses == 3
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )

    first = await _apply(session, inventory, tmp_path)
    replay = await _apply(session, inventory, tmp_path)

    assert first.created_runs == 3
    assert replay.created_runs == 0
    assert replay.created_analyses == 0
    assert replay.artifact_snapshots_attached == 0
    assert replay.already_present == 6
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 6
    )


async def test_plan_forwards_the_pinned_publication_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication_dataset_id = uuid4()
    inventory = replace(
        _inventory(tmp_path), publication_dataset_id=publication_dataset_id
    )
    expected_publication_dataset_id = publication_dataset_id
    selected: list[UUID | None] = []

    async def resolve_publication(
        session, catalog_dataset_id, *, publication_dataset_id=None
    ):
        assert publication_dataset_id == expected_publication_dataset_id
        return type("Publication", (), {"dataset_id": publication_dataset_id})()

    async def resolve(
        session, artifact, *, publication_dataset_id=None, attach_by_name=True
    ):
        selected.append(publication_dataset_id)
        return cli_run_import.CanonicalTarget(
            publication=type(
                "Publication", (), {"dataset_id": publication_dataset_id}
            )(),
            membership=type("Membership", (), {"source_task_id": None})(),
            task=type(
                "CanonicalTask",
                (),
                {"task_id": uuid4(), "digest": artifact.executed_task_digest},
            )(),
        )

    class Session:
        async def scalar(self, statement):
            return None

        async def get(self, model, identity):
            return None

    monkeypatch.setattr(cli_run_import, "resolve_canonical_target", resolve)
    monkeypatch.setattr(
        cli_run_import, "_resolve_canonical_publication", resolve_publication
    )

    planned, already_present, resolved_publication_id, _ = await cli_run_import._plan(  # type: ignore[attr-defined]
        Session(),
        inventory,  # type: ignore[arg-type]
    )

    assert len(planned) == 3
    assert already_present == 0
    assert resolved_publication_id == publication_dataset_id
    assert selected == [publication_dataset_id] * 3


async def test_plan_resolves_one_publication_for_all_unpinned_trials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inventory = _inventory(tmp_path)
    resolved_publication_id = uuid4()
    publication_resolutions = 0
    selected: list[UUID | None] = []

    async def resolve_publication(
        session, catalog_dataset_id, *, publication_dataset_id=None
    ):
        nonlocal publication_resolutions
        publication_resolutions += 1
        assert publication_dataset_id is None
        return type("Publication", (), {"dataset_id": resolved_publication_id})()

    async def resolve(
        session, artifact, *, publication_dataset_id=None, attach_by_name=True
    ):
        selected.append(publication_dataset_id)
        return cli_run_import.CanonicalTarget(
            publication=type(
                "Publication", (), {"dataset_id": publication_dataset_id}
            )(),
            membership=type("Membership", (), {"source_task_id": None})(),
            task=type(
                "CanonicalTask",
                (),
                {"task_id": uuid4(), "digest": artifact.executed_task_digest},
            )(),
        )

    class Session:
        async def scalar(self, statement):
            return None

        async def get(self, model, identity):
            return None

    monkeypatch.setattr(
        cli_run_import, "_resolve_canonical_publication", resolve_publication
    )
    monkeypatch.setattr(cli_run_import, "resolve_canonical_target", resolve)

    planned, _, publication_dataset_id, _ = await cli_run_import._plan(  # type: ignore[attr-defined]
        Session(),
        inventory,  # type: ignore[arg-type]
    )

    assert len(planned) == 3
    assert publication_resolutions == 1
    assert publication_dataset_id == resolved_publication_id
    assert selected == [resolved_publication_id] * 3


async def test_empty_inventory_still_validates_the_pinned_publication(
    session, users, tmp_path: Path
) -> None:
    await _publication(session)
    inventory = replace(
        _inventory(tmp_path),
        publication_dataset_id=uuid4(),
        trials=(),
    )

    with pytest.raises(CliRunImportConflict, match="canonical publication is missing"):
        await plan_cli_run_import(session, inventory, ADMIN)


async def test_empty_inventory_counts_existing_runs_for_the_pinned_publication(
    session, users, tmp_path: Path
) -> None:
    dataset_id, _ = await _publication(session)
    inventory = replace(
        _inventory(tmp_path),
        publication_dataset_id=dataset_id,
    )
    await _apply(session, inventory, tmp_path)

    report = await plan_cli_run_import(
        session,
        replace(inventory, trials=()),
        ADMIN,
    )

    assert report.candidate_runs == 0
    assert report.observed_task_run_count == 3


async def test_observed_count_is_scoped_to_import_publication_provenance(
    session, users, tmp_path: Path
) -> None:
    first_dataset_id, tasks = await _publication(session)
    second_dataset_id = await _publication_sharing_tasks(session, tasks)
    first = replace(
        _inventory(tmp_path / "first"), publication_dataset_id=first_dataset_id
    )
    second = replace(
        _inventory(tmp_path / "second"), publication_dataset_id=second_dataset_id
    )
    await _apply(session, first, tmp_path / "first")
    await _apply(session, second, tmp_path / "second")

    first_report = await plan_cli_run_import(session, replace(first, trials=()), ADMIN)
    second_report = await plan_cli_run_import(
        session, replace(second, trials=()), ADMIN
    )

    assert first_report.observed_task_run_count == 3
    assert second_report.observed_task_run_count == 3


async def test_changed_bytes_under_same_source_identity_are_a_conflict(
    session, users, tmp_path: Path
) -> None:
    await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)
    changed = replace(
        inventory,
        trials=(
            replace(inventory.trials[0], trial_digest=_digest("changed")),
            *inventory.trials[1:],
        ),
    )

    with pytest.raises(CliRunImportConflict, match="source trial changed"):
        await _apply(session, changed, tmp_path)

    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 6
    )


async def test_changed_analysis_report_under_same_identity_is_a_conflict(
    session, users, tmp_path: Path
) -> None:
    await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)
    first = inventory.trials[0]
    changed = replace(
        inventory,
        trials=(
            replace(
                first,
                analysis=replace(
                    first.analysis, report_digest=_digest("changed-report")
                ),
            ),
            *inventory.trials[1:],
        ),
    )

    with pytest.raises(CliRunImportConflict, match="source analysis changed"):
        await _apply(session, changed, tmp_path)


async def test_unpublished_task_name_is_skipped_and_reported_per_task(
    session, users, tmp_path: Path
) -> None:
    """A task name the publication lacks is skipped; the other runs import."""
    await _publication(session)
    inventory = _inventory(tmp_path)
    broken = replace(
        inventory,
        trials=(
            *inventory.trials[:2],
            replace(
                inventory.trials[2],
                task_name="example/missing",
                source_task_id_hint="missing",
                executed_task_digest=_digest("unknown-task"),
            ),
        ),
    )

    report = await _apply(session, broken, tmp_path)

    assert report.created_runs == 2
    assert report.created_analyses == 2
    assert report.attached_by_name == 0
    [skipped] = report.skipped
    assert skipped.code == "task_not_published"
    assert "example/missing" in skipped.detail
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 4
    )


async def test_hint_naming_another_task_is_still_a_dataset_conflict(
    session, users, tmp_path: Path
) -> None:
    """A task id hint that disagrees with the named task never attaches or skips."""
    await _publication(session)
    inventory = _inventory(tmp_path)
    broken = replace(
        inventory,
        trials=(
            *inventory.trials[:2],
            replace(inventory.trials[2], source_task_id_hint="task-other"),
        ),
    )

    with pytest.raises(CliRunImportConflict, match="disagrees with canonical"):
        await _apply(session, broken, tmp_path)

    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 0


async def test_digest_mismatch_attaches_by_name_and_keeps_the_executed_digest(
    session, users, tmp_path: Path
) -> None:
    """A run on an older task revision attaches to the published task, flagged."""
    await _publication(session)
    inventory = _inventory(tmp_path)
    first = inventory.trials[0]
    older = _digest("older-task-revision")
    mismatched = replace(
        inventory,
        trials=(replace(first, executed_task_digest=older), *inventory.trials[1:]),
    )

    report = await _apply(session, mismatched, tmp_path)

    assert report.created_runs == 3
    assert report.attached_by_name == 1
    assert report.skipped == ()
    record = await session.scalar(
        sa.select(CliJobImport).where(
            CliJobImport.source_trial_id == first.source_trial_id,
            CliJobImport.projection_kind == "task_run",
        )
    )
    assert record is not None
    assert record.executed_task_digest == older
    assert record.canonical_task_digest != older


async def test_exact_digest_match_is_not_flagged_as_attached_by_name(
    session, users, tmp_path: Path
) -> None:
    """An exact digest match keeps the existing attribution and no flag."""
    await _publication(session)

    report = await _apply(session, _inventory(tmp_path), tmp_path)

    assert report.created_runs == 3
    assert report.attached_by_name == 0
    assert report.skipped == ()


async def test_mixed_dataset_imports_exact_by_name_and_skips_unknown(
    session, users, tmp_path: Path
) -> None:
    """One exact, one older-revision and one unknown task: two import, one skips."""
    await _publication(session)
    inventory = _inventory(tmp_path)
    mixed = replace(
        inventory,
        trials=(
            inventory.trials[0],
            replace(inventory.trials[1], executed_task_digest=_digest("older")),
            replace(
                inventory.trials[2],
                task_name="example/missing",
                source_task_id_hint="missing",
                executed_task_digest=_digest("unknown-task"),
            ),
        ),
    )

    report = await _apply(session, mixed, tmp_path)

    assert report.created_runs == 2
    assert report.attached_by_name == 1
    assert [issue.code for issue in report.skipped] == ["task_not_published"]
    replay = await _apply(session, mixed, tmp_path)
    assert replay.created_runs == 0
    assert replay.already_present == 4


async def test_source_task_hint_resolves_prefixed_canonical_harbor_name(
    session, users, tmp_path: Path
) -> None:
    publication_id, _ = await _publication(session)
    inventory = _inventory(tmp_path)
    source_named = replace(
        inventory,
        publication_dataset_id=publication_id,
        trials=tuple(
            replace(artifact, task_name=artifact.source_task_id_hint)
            for artifact in inventory.trials
        ),
    )

    planned = await plan_cli_run_import(session, source_named, ADMIN)

    assert planned.would_create_runs == 3
    assert planned.would_create_analyses == 3


async def test_source_task_hint_must_agree_when_harbor_name_matches(
    session, users, tmp_path: Path
) -> None:
    await _publication(session)
    inventory = _inventory(tmp_path)
    first = inventory.trials[0]
    conflicting = replace(
        inventory,
        trials=(
            replace(first, source_task_id_hint="different-source-task"),
            *inventory.trials[1:],
        ),
    )

    with pytest.raises(
        CliRunImportConflict,
        match="verification task id disagrees with canonical membership",
    ):
        await _apply(session, conflicting, tmp_path)

    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_source_task_hint_cannot_override_another_canonical_harbor_name(
    session, users, tmp_path: Path
) -> None:
    await _publication(session)
    inventory = _inventory(tmp_path)
    first, second, third = inventory.trials
    conflicting = replace(
        inventory,
        trials=(replace(first, task_name=second.task_name), second, third),
    )

    with pytest.raises(
        CliRunImportConflict,
        match="verification task id disagrees with canonical membership",
    ):
        await _apply(session, conflicting, tmp_path)

    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_cli_completed_grades_match_benchmark_counts_and_pagination(
    client, session, users, tmp_path
):
    dataset_id, tasks = await _publication(session)
    inventory = _inventory(tmp_path)
    inventory.trials[0].trial_candidate.result["verifier_result"]["rewards"][
        "reward"
    ] = 0.0
    await _apply(session, inventory, tmp_path)
    expected = {
        str(x)
        for x in await session.scalars(
            sa.select(CliJobImport.job_id).where(
                CliJobImport.projection_kind == CLI_TASK_RUN
            )
        )
    }
    headers = as_user("dev-reviewer")
    detail = (await client.get(f"/datasets/{dataset_id}", headers=headers)).json()
    assert detail["scored_run_count"] == 3
    catalog = (await client.get("/datasets", headers=headers)).json()
    assert (
        next(row for row in catalog["items"] if row["dataset_id"] == str(dataset_id))[
            "scored_run_count"
        ]
        == 3
    )
    members = (
        await client.get(f"/datasets/{dataset_id}/tasks", headers=headers)
    ).json()
    assert sum(row["run_count"] for row in members["items"]) == 3
    seen = set()
    scores = []
    for offset in range(3):
        page = (
            await client.get(
                f"/runs?dataset_id={dataset_id}&graded_only=true&limit=1&offset={offset}",
                headers=headers,
            )
        ).json()
        assert page["total"] == 3
        assert len(page["items"]) == 1
        seen.add(page["items"][0]["job_id"])
        scores.append(page["items"][0]["best_reward"])
    assert seen == expected
    assert sorted(scores) == [0.0, 1.0, 1.0]
    for artifact in inventory.trials:
        trial = await session.get(Trial, artifact.source_trial_id)
        assert trial.harbor_payload["_ge_evidence_authority"] == "legacy_unverified"
        analysis = (
            await client.get(f"/trials/{trial.trial_id}/analysis", headers=headers)
        ).json()
        assert analysis["status"] == "succeeded"


@pytest.mark.parametrize(
    "error", [None, "AgentTimeoutError", "AgentSafetyRefusalError"]
)
async def test_replay_repairs_zero_usage_projection_when_trajectory_proves_calls(
    session, users, tmp_path: Path, error
) -> None:
    """Replay recognizes retained model calls without changing snapshot bytes."""
    timeout = error is not None
    await _publication(session)
    inventory = _inventory(tmp_path)
    first = inventory.trials[0]
    typed_evidence = _typed_calls_evidence(first.source_trial_dir)
    failed_payload = {
        **first.trial_candidate.result,
        **({"exception_info": {"exception_type": error}} if error else {}),
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-08-25T22:03:16Z"},
    }
    from ge_api.services.cli_run_artifacts import _artifact_digest

    # Freeze real source documents before either import; replay changes only
    # interpretation of the retained proof, never the snapshot's input bytes.
    (first.source_trial_dir / "result.json").write_text(json.dumps(failed_payload))
    (first.source_trial_dir / "lock.json").write_text(
        json.dumps({"task": {"digest": first.executed_task_digest}})
    )
    first = replace(
        first,
        trial_digest=_artifact_digest(
            first.source_trial_dir / "result.json", first.source_trial_dir / "lock.json"
        ),
    )
    initially_misclassified = replace(
        inventory,
        trials=(
            replace(
                first,
                trial_candidate=replace(
                    first.trial_candidate,
                    result=failed_payload,
                    evidence=_TrialEvidence(agent_final_message="real answer"),
                ),
            ),
            *inventory.trials[1:],
        ),
    )
    await _apply(session, initially_misclassified, tmp_path)
    reward = await session.scalar(
        sa.select(TrialReward).where(
            TrialReward.trial_id == first.source_trial_id,
            TrialReward.dimension == "reward",
        )
    )
    assert reward is not None
    assert reward.status == "errored"
    job_id = cli_run_import.projected_job_id(
        CLI_TASK_RUN, first.source_harbor_job_id, first.source_trial_id
    )
    submission = await session.get(JobSubmission, job_id)
    if timeout:
        assert submission.status == RunStatus.FAILED
        assert error in submission.last_error
        submission.failure_stage = "agent"
        submission.failure_reason = "agent_timeout"
        submission.failure_retryable = False
        await session.flush()

    repaired_first = replace(
        initially_misclassified.trials[0],
        trial_candidate=replace(
            initially_misclassified.trials[0].trial_candidate,
            evidence=typed_evidence,
        ),
    )
    replay = await _apply(
        session,
        replace(
            initially_misclassified,
            trials=(repaired_first, *initially_misclassified.trials[1:]),
        ),
        tmp_path,
    )

    trial = await session.get(Trial, first.source_trial_id)
    reward = await session.scalar(
        sa.select(TrialReward).where(
            TrialReward.trial_id == first.source_trial_id,
            TrialReward.dimension == "reward",
        )
    )
    assert replay.created_runs == 0
    assert trial is not None and "_ge_attempt_outcome" not in trial.harbor_payload
    assert reward is not None and reward.status == "scored" and reward.value == 1.0
    job_id = cli_run_import.projected_job_id(
        CLI_TASK_RUN, first.source_harbor_job_id, first.source_trial_id
    )
    submission = await session.get(JobSubmission, job_id)
    assert submission.status == RunStatus.SUCCEEDED
    assert trial.exception_type is None
    if timeout:
        assert submission.terminal_status == RunStatus.SUCCEEDED
        assert submission.last_error is None
        assert submission.failure_stage is None
        assert submission.failure_reason is None
        assert submission.failure_retryable is None


async def test_replay_preserves_projection_owner_and_analysis_timestamp(
    session, users, tmp_path: Path
) -> None:
    """Replay preserves projection owner and analysis timestamp."""
    await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)
    first = inventory.trials[0]
    run_job_id = cli_run_import.projected_job_id(
        CLI_TASK_RUN, first.source_harbor_job_id, first.source_trial_id
    )
    analysis_job_id = cli_run_import.projected_job_id(
        CLI_TRIAL_ANALYSIS,
        first.analysis.source_harbor_job_id,
        first.analysis.source_analysis_trial_id,
    )
    analysis = await session.get(TrialAnalysis, analysis_job_id)
    assert analysis is not None and analysis.result_recorded_at is not None
    recorded_at = analysis.result_recorded_at

    replay_principal = Principal(user_id="dev-contributor", role=Role.ADMIN)
    await apply_cli_run_import(
        session,
        inventory,
        replay_principal,
        storage=LocalFileStorage(tmp_path / "objects"),
        snapshot_root=tmp_path / "artifact-cache",
    )

    run_submission = await session.get(JobSubmission, run_job_id)
    run_trial = await session.get(Trial, first.source_trial_id)
    analysis_submission = await session.get(JobSubmission, analysis_job_id)
    analysis_trial = await session.get(Trial, first.analysis.source_analysis_trial_id)
    analysis = await session.get(TrialAnalysis, analysis_job_id)
    assert run_submission is not None and run_trial is not None
    assert analysis_submission is not None and analysis_trial is not None
    assert analysis is not None
    assert run_submission.submitted_by == run_trial.submitted_by == ADMIN.user_id
    assert (
        analysis_submission.submitted_by == analysis_trial.submitted_by == ADMIN.user_id
    )
    assert analysis.result_recorded_at == recorded_at


@pytest.mark.parametrize(
    "case",
    [
        "no_answer",
        "failed",
        "missing",
        "partial",
        "invalid",
        "no-provenance",
        "wrong-trial",
        "wrong-task",
    ],
)
async def test_cli_grade_admission_preserves_grade_and_provenance_guards(
    session, users, tmp_path, case
):
    dataset_id, tasks = await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)
    trial = await session.get(Trial, inventory.trials[0].source_trial_id)
    record = await session.get(CliJobImport, trial.job_id)
    job = await session.get(JobSubmission, trial.job_id)
    if case == "no_answer":
        trial.harbor_payload = dict(trial.harbor_payload, _ge_score_reason="no_answer")
    elif case == "failed":
        job.status = RunStatus.FAILED
    elif case == "invalid":
        trial.harbor_payload = dict(
            trial.harbor_payload, _ge_evidence_authority="invalid"
        )
    elif case == "missing":
        await session.execute(
            sa.delete(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
    elif case == "partial":
        stats = await session.get(Job, trial.job_id)
        stats.n_total_trials = 2
    elif case == "no-provenance":
        await session.delete(record)
    elif case == "wrong-trial":
        record.source_trial_id = uuid4()
    elif case == "wrong-task":
        record.canonical_task_id = tasks[1].task_id
        record.canonical_task_digest = tasks[1].digest
    await session.flush()
    rows, total = await list_runs(
        session,
        ADMIN,
        RunFilters(dataset_id=dataset_id, graded_only=True),
        limit=50,
        offset=0,
    )
    # Attestation and import provenance no longer gate a complete grade
    # (principal, 2026-10-19); an incomplete grade or failed run still does.
    if case in {"invalid", "no-provenance", "wrong-trial", "wrong-task"}:
        assert total == 3
        assert trial.job_id in {row.job.job_id for row in rows}
    else:
        assert total == 2
        assert trial.job_id not in {row.job.job_id for row in rows}


@pytest.mark.parametrize("separate_storage", [False, True])
async def test_protected_import_retains_private_provenance_and_sanitizes_db(
    session, users, tmp_path, separate_storage
):
    """Protected import retains private provenance and sanitizes db."""
    from ge_api.services.cli_evidence_policy import PROJECTION_KEY
    from ge_api.services.cli_run_artifacts import _artifact_digest
    from ge_core.layer_manifest import digest_bytes

    publication, _ = await _publication(session)
    inventory = _inventory(tmp_path)
    frozen = []
    for trial in inventory.trials:
        analysis = trial.analysis
        report = {
            "summary": "REFERENCE_DIAGNOSTICS",
            "checks": {
                "reward_hacking": {
                    "outcome": "pass",
                    "explanation": "REFERENCE_DIAGNOSTICS",
                },
                "task_specification": {
                    "outcome": "fail",
                    "explanation": "REFERENCE_DIAGNOSTICS",
                },
            },
        }
        for artifact in (trial, analysis):
            root = artifact.source_trial_dir
            (root / "result.json").write_text(
                json.dumps(artifact.trial_candidate.result)
            )
            (root / "lock.json").write_text(
                json.dumps(
                    {
                        "task": {
                            "digest": artifact.trial_candidate.result[
                                "_lock_task_digest"
                            ]
                        }
                    }
                )
            )
            (artifact.source_job_dir / "result.json").write_text(
                json.dumps(artifact.job_payload)
            )
        (analysis.source_trial_dir / "analysis.json").write_text(json.dumps(report))
        frozen_analysis = replace(
            analysis,
            report=report,
            report_digest=digest_bytes(json.dumps(report).encode()),
            source_report_path=analysis.source_trial_dir / "analysis.json",
            job_digest=digest_bytes(
                (analysis.source_job_dir / "result.json").read_bytes()
            ),
            trial_digest=_artifact_digest(
                analysis.source_trial_dir / "result.json",
                analysis.source_trial_dir / "lock.json",
            ),
        )
        frozen.append(
            replace(
                trial,
                analysis=frozen_analysis,
                job_digest=digest_bytes(
                    (trial.source_job_dir / "result.json").read_bytes()
                ),
                trial_digest=_artifact_digest(
                    trial.source_trial_dir / "result.json",
                    trial.source_trial_dir / "lock.json",
                ),
            )
        )
    inventory = replace(
        inventory, trials=tuple(frozen), publication_dataset_id=publication
    )
    (tmp_path / "private-objects").mkdir(mode=0o700)
    kwargs = dict(
        storage=LocalFileStorage(tmp_path / "objects"),
        snapshot_root=tmp_path / "cache",
        evidence_policy="numeric-grading-v1",
    )
    if separate_storage:
        kwargs["private_storage"] = LocalFileStorage(tmp_path / "private-objects")
    first = await apply_cli_run_import(session, inventory, ADMIN, **kwargs)
    assert first.created_runs == first.created_analyses == 3
    analyses = list((await session.scalars(sa.select(TrialAnalysis))).all())
    assert len(analyses) == 3
    for analysis in analyses:
        assert analysis.report["checks"] == {
            "reward_hacking": {"outcome": "pass"},
            "task_specification": {"outcome": "fail"},
        }
        assert "REFERENCE_DIAGNOSTICS" not in json.dumps(analysis.report)
        job = await session.get(JobSubmission, analysis.job_id)
        metadata = job.harbor_job_config[PROJECTION_KEY]
        assert metadata["role"] == "analysis"
        assert metadata["private_snapshot_digest"] != metadata["public_snapshot_digest"]
        analysis_trial = next(
            a.analysis.trial_candidate.result["trial_name"]
            for a in inventory.trials
            if cli_run_import.projected_job_id(
                CLI_TRIAL_ANALYSIS,
                a.analysis.source_harbor_job_id,
                a.analysis.source_analysis_trial_id,
            )
            == analysis.job_id
        )
        public = decode_layer_manifest(
            await kwargs["storage"].get_prefix(
                metadata["public_snapshot_digest"], 32 * 1024 * 1024
            )
        )
        # The public projection of an analysis keeps no agent evidence at all.
        assert not any(
            entry.path.startswith(f"{analysis_trial}/agent/") for entry in public
        )
        assert (
            task_reference_digest(job.output_dir) == metadata["public_snapshot_digest"]
        )
    # Older projections did not bind the storage namespace. Replay must preserve
    # their provenance without imposing an isolated-store migration.
    for imported in (await session.scalars(sa.select(JobSubmission))).all():
        config = imported.harbor_job_config or {}
        if PROJECTION_KEY in config:
            metadata = dict(config[PROJECTION_KEY])
            metadata.pop("private_storage_scope", None)
            imported.harbor_job_config = {**config, PROJECTION_KEY: metadata}
    await session.flush()
    again = await apply_cli_run_import(session, inventory, ADMIN, **kwargs)
    assert again.created_runs == again.created_analyses == 0
    for imported in (await session.scalars(sa.select(JobSubmission))).all():
        metadata = (imported.harbor_job_config or {}).get(PROJECTION_KEY)
        if metadata is not None:
            assert "private_storage_scope" not in metadata

    class NoWriteStorage(LocalFileStorage):
        writes = 0

        async def put_dir_layered(self, source):
            self.writes += 1
            raise AssertionError("replay drift must fail before CAS")

    no_write = NoWriteStorage(tmp_path / "objects")
    rich = inventory.trials[0].source_trial_dir / "rich-diagnostics.txt"
    rich.write_text("CHANGED_REFERENCE_DIAGNOSTICS")
    with pytest.raises(CliRunArtifactError, match="provenance changed before upload"):
        await apply_cli_run_import(
            session, inventory, ADMIN, **{**kwargs, "storage": no_write}
        )
    assert no_write.writes == 0
    rich.unlink()
    for key in ("private_snapshot_digest", "public_snapshot_digest"):
        first_job_id = cli_run_import.projected_job_id(
            CLI_TASK_RUN,
            inventory.trials[0].source_harbor_job_id,
            inventory.trials[0].source_trial_id,
        )
        imported = await session.get(JobSubmission, first_job_id)
        original_config = dict(imported.harbor_job_config)
        imported.harbor_job_config = {
            **original_config,
            PROJECTION_KEY: {
                **original_config[PROJECTION_KEY],
                key: "sha256:" + "a" * 64,
            },
        }
        await session.flush()
        with pytest.raises(
            CliRunArtifactError, match="provenance changed before upload"
        ):
            await apply_cli_run_import(
                session, inventory, ADMIN, **{**kwargs, "storage": no_write}
            )
        assert no_write.writes == 0
        imported = await session.get(JobSubmission, first_job_id)
        imported.harbor_job_config = original_config
        await session.flush()
    with pytest.raises(CliRunImportConflict, match="policy changed"):
        await plan_cli_run_import(session, inventory, ADMIN)
    assert all(
        record.source_report_digest
        == next(
            a.analysis.report_digest
            for a in inventory.trials
            if a.analysis.source_analysis_trial_id == record.source_trial_id
        )
        for record in (
            await session.scalars(
                sa.select(CliJobImport).where(
                    CliJobImport.projection_kind == CLI_TRIAL_ANALYSIS
                )
            )
        ).all()
    )
    if not separate_storage:
        from ge_api.services.trial_artifacts import (
            read_artifact,
            resolve_trial_artifacts,
        )

        resolved = await resolve_trial_artifacts(
            session,
            ADMIN,
            inventory.trials[0].analysis.source_analysis_trial_id,
            storage=kwargs["storage"],
            secrets=None,
        )
        assert resolved is not None
        try:
            # The retained original is read from its stored tree, file by file.
            assert resolved.tree is not None
            report = await asyncio.to_thread(read_artifact, resolved, "analysis.json")
            assert report is not None and "REFERENCE_DIAGNOSTICS" in report.text
        finally:
            await resolved.aclose()


@pytest.mark.parametrize("policy", ["full", "numeric-grading-v1"])
@pytest.mark.parametrize("timeout", [False, True, "rewardless"])
@pytest.mark.parametrize("historical_status", [RunStatus.FAILED, RunStatus.CANCELLED])
@pytest.mark.parametrize("role", [CLI_TASK_RUN, CLI_TRIAL_ANALYSIS])
async def test_admin_analysis_typed_calls_survive_zero_usage_projection(
    session, users, tmp_path, policy, timeout, historical_status, role
):
    """Typed-call replay retains real-agent and analyzer cancellation counters; a
    timeout the verifier left without a reward replays as a finished 0."""
    from ge_api.services.cli_run_artifacts import _artifact_digest
    from ge_core.layer_manifest import digest_bytes

    publication, _ = await _publication(session)
    inventory = _inventory(tmp_path)
    frozen = []
    for trial in inventory.trials:
        analysis = trial.analysis
        projected_artifact = trial if role == CLI_TASK_RUN else analysis
        payload = {
            **projected_artifact.trial_candidate.result,
            **(
                {"exception_info": {"exception_type": "AgentTimeoutError"}}
                if timeout
                else {}
            ),
            "agent_result": {
                "n_input_tokens": 0,
                "n_cache_tokens": 0,
                "n_output_tokens": 0,
            },
            "agent_execution": {"finished_at": "2026-08-25T22:03:16Z"},
            **(
                {
                    "verifier_result": None,
                    "verifier": {
                        "started_at": "2026-08-25T22:03:17Z",
                        "finished_at": "2026-08-25T22:03:26Z",
                    },
                }
                if timeout == "rewardless"
                else {}
            ),
        }
        projected_artifact = replace(
            projected_artifact,
            trial_candidate=replace(
                projected_artifact.trial_candidate,
                result=payload,
                evidence=_typed_calls_evidence(projected_artifact.source_trial_dir),
            ),
        )
        if role == CLI_TASK_RUN:
            trial = projected_artifact
        else:
            analysis = projected_artifact
        for artifact in (trial, analysis):
            root = artifact.source_trial_dir
            (root / "result.json").write_text(
                json.dumps(artifact.trial_candidate.result)
            )
            (root / "lock.json").write_text(
                json.dumps(
                    {
                        "task": {
                            "digest": artifact.trial_candidate.result[
                                "_lock_task_digest"
                            ]
                        }
                    }
                )
            )
            (artifact.source_job_dir / "result.json").write_text(
                json.dumps(artifact.job_payload)
            )
        report_path = analysis.source_trial_dir / "analysis.json"
        report_path.write_text(json.dumps(analysis.report))
        analysis = replace(
            analysis,
            source_report_path=report_path,
            report_digest=digest_bytes(report_path.read_bytes()),
            job_digest=digest_bytes(
                (analysis.source_job_dir / "result.json").read_bytes()
            ),
            trial_digest=_artifact_digest(
                analysis.source_trial_dir / "result.json",
                analysis.source_trial_dir / "lock.json",
            ),
        )
        frozen.append(
            replace(
                trial,
                analysis=analysis,
                job_digest=digest_bytes(
                    (trial.source_job_dir / "result.json").read_bytes()
                ),
                trial_digest=_artifact_digest(
                    trial.source_trial_dir / "result.json",
                    trial.source_trial_dir / "lock.json",
                ),
            )
        )
    inventory = replace(
        inventory, trials=tuple(frozen), publication_dataset_id=publication
    )
    if timeout == "rewardless" and policy != "full":
        # The public numeric derivative discloses only the grader's own numbers.
        with pytest.raises(CliRunImportConflict, match="grading is invalid"):
            await apply_cli_run_import(
                session,
                inventory,
                ADMIN,
                evidence_policy=policy,
                storage=LocalFileStorage(tmp_path / "objects"),
                snapshot_root=tmp_path / "cache",
            )
        return
    await apply_cli_run_import(
        session,
        inventory,
        ADMIN,
        evidence_policy=policy,
        storage=LocalFileStorage(tmp_path / "objects"),
        snapshot_root=tmp_path / "cache",
    )
    if timeout:
        for artifact in inventory.trials:
            job_id = cli_run_import.projected_job_id(
                role,
                artifact.source_harbor_job_id
                if role == CLI_TASK_RUN
                else artifact.analysis.source_harbor_job_id,
                artifact.source_trial_id
                if role == CLI_TASK_RUN
                else artifact.analysis.source_analysis_trial_id,
            )
            submission = await session.get(JobSubmission, job_id)
            submission.status = historical_status
            submission.terminal_status = historical_status
            submission.last_error = "AgentTimeoutError"
            submission.failure_stage = "agent"
            submission.failure_reason = "agent_timeout"
            submission.failure_retryable = False
        await session.flush()
        await apply_cli_run_import(
            session,
            inventory,
            ADMIN,
            evidence_policy=policy,
            storage=LocalFileStorage(tmp_path / "objects"),
            snapshot_root=tmp_path / "cache",
        )
        for artifact in inventory.trials:
            job_id = cli_run_import.projected_job_id(
                role,
                artifact.source_harbor_job_id
                if role == CLI_TASK_RUN
                else artifact.analysis.source_harbor_job_id,
                artifact.source_trial_id
                if role == CLI_TASK_RUN
                else artifact.analysis.source_analysis_trial_id,
            )
            submission = await session.get(JobSubmission, job_id)
            job = await session.get(Job, job_id)
            assert job.n_total_trials == 1
            assert job.n_completed_trials == int(historical_status is RunStatus.FAILED)
            assert job.n_errored_trials == 0
            assert job.n_cancelled_trials == int(
                historical_status is RunStatus.CANCELLED
            )
            if historical_status is RunStatus.FAILED:
                assert submission.status == RunStatus.SUCCEEDED
                assert submission.terminal_status == RunStatus.SUCCEEDED
                assert submission.last_error is None
                assert submission.failure_stage is None
                assert submission.failure_reason is None
                assert submission.failure_retryable is None
            else:
                assert submission.status == RunStatus.CANCELLED
                assert submission.terminal_status == RunStatus.CANCELLED
                assert submission.last_error == "AgentTimeoutError"
                assert submission.failure_stage == "agent"
                assert submission.failure_reason == "agent_timeout"
                assert submission.failure_retryable is False
    for artifact in inventory.trials:
        trial_id = (
            artifact.source_trial_id
            if role == CLI_TASK_RUN
            else artifact.analysis.source_analysis_trial_id
        )
        analysis_trial = await session.get(Trial, trial_id)
        reward = await session.scalar(
            sa.select(TrialReward).where(
                TrialReward.trial_id == trial_id,
                TrialReward.dimension == "reward",
            )
        )
        assert analysis_trial is not None
        assert "_ge_attempt_outcome" not in analysis_trial.harbor_payload
        assert analysis_trial.harbor_payload["agent_result"]["n_input_tokens"] == 0
        assert (
            analysis_trial.harbor_payload["_ge_evidence_authority"]
            == "legacy_unverified"
        )
        assert reward is not None and reward.status == "scored"
        assert reward.value == (0.0 if timeout == "rewardless" else 1.0)


@pytest.mark.parametrize("mutation", ["remove", "change", "symlink"])
@pytest.mark.parametrize("timeout", [False, True])
async def test_typed_call_drift_refuses_before_any_storage_write(
    session, users, tmp_path, mutation, timeout
):
    """Typed call drift refuses before any storage write."""
    from ge_api.services.cli_run_import import _validate_typed_call_source

    await _publication(session)
    inventory = _inventory(tmp_path)
    first = inventory.trials[0]
    # The ATIF is mandatory only when it rescues a completed zero-usage phase.
    payload = dict(first.trial_candidate.result)
    if timeout:
        payload["exception_info"] = {"exception_type": "AgentTimeoutError"}
    payload["agent_result"] = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
    }
    payload["agent_execution"] = {"finished_at": payload["finished_at"]}
    first = replace(
        first,
        trial_candidate=replace(
            first.trial_candidate,
            result=payload,
            evidence=_typed_calls_evidence(first.source_trial_dir),
        ),
    )
    assert (
        _validate_typed_call_source(first)
        == first.trial_candidate.evidence.agent_model_calls_digest
    )
    path = first.source_trial_dir / "agent/trajectory.json"
    if mutation == "change":
        path.write_text('{"steps": []}')
    else:
        path.unlink()
        if mutation == "symlink":
            target = tmp_path / "alternate-trajectory.json"
            target.write_text('{"steps": []}')
            path.symlink_to(target)
    storage = LocalFileStorage(tmp_path / "objects")
    writes = []

    async def unexpected_write(*args, **kwargs):
        writes.append(args)
        raise AssertionError("storage must not be written")

    storage.put_dir_layered = unexpected_write
    with pytest.raises(CliRunImportConflict, match="typed model-call evidence changed"):
        await apply_cli_run_import(
            session,
            replace(inventory, trials=(first, *inventory.trials[1:])),
            ADMIN,
            storage=storage,
            snapshot_root=tmp_path / "cache",
        )
    assert writes == []


@pytest.mark.parametrize(
    ("role", "expected"),
    (
        ("analysis", None),
        (
            "real_agent",
            {"agent": {"name": "claude-code", "kwargs": {"version": "2.1.280"}}},
        ),
    ),
)
def test_a_numeric_projection_keeps_only_a_real_agents_admitted_pin(
    role: str, expected: dict | None
) -> None:
    """Code review 64bb60d71: without the pin the verdict read as unpinned."""
    candidate = _TrialCandidate(
        result={
            "id": str(uuid4()),
            "agent_info": {"name": "claude-code"},
            # Harbor's result.json config.agent, with a kwarg the projection must drop.
            "config": {
                "agent": {
                    "name": "claude-code",
                    "model_name": "anthropic/claude-sonnet-4-6",
                    "kwargs": {"version": "2.1.280", "api_key": "sk-ant-secret"},
                }
            },
            "verifier_result": {"rewards": {"reward": 1.0}},
        },
        evidence=_TrialEvidence(reported_agent_version="2.1.280"),
    )

    projected = cli_run_import._projection_candidate(
        candidate,
        "numeric-grading-v1",
        role,  # type: ignore[arg-type]
    )

    assert projected.result.get("config") == expected


def test_a_numeric_projection_reads_a_nameless_config_agent_as_the_trials_own() -> None:
    """Codex, PR 499: ingest reads a config.agent with no name as the trial's CLI."""

    def projected(config_name: str | None) -> object:
        agent: dict[str, object] = {"kwargs": {"version": "2.1.280"}}
        if config_name is not None:
            agent["name"] = config_name
        candidate = _TrialCandidate(
            result={
                "id": str(uuid4()),
                "agent_info": {"name": "claude-code"},
                "config": {"agent": agent},
                "verifier_result": {"rewards": {"reward": 1.0}},
            },
            evidence=_TrialEvidence(),
        )
        return cli_run_import._projection_candidate(
            candidate, "numeric-grading-v1", "real_agent"
        ).result.get("config")

    assert projected(None) == {
        "agent": {"name": "claude-code", "kwargs": {"version": "2.1.280"}}
    }
    assert projected("codex") is None


@pytest.mark.parametrize(
    ("role", "expected"), (("analysis", None), ("real_agent", "2.1.280"))
)
def test_a_numeric_projection_withholds_an_analysis_trials_version_report(
    role: str, expected: str | None
) -> None:
    candidate = _TrialCandidate(
        result={
            "id": str(uuid4()),
            "agent_info": {"name": "claude-code"},
            "verifier_result": {"rewards": {"reward": 1.0}},
        },
        evidence=_TrialEvidence(reported_agent_version="2.1.280"),
    )

    projected = cli_run_import._projection_candidate(
        candidate,
        "numeric-grading-v1",
        role,  # type: ignore[arg-type]
    )

    assert projected.evidence.reported_agent_version == expected


async def test_shared_task_digest_in_a_newer_publication_is_skipped_not_a_conflict(
    session, users, tmp_path: Path
) -> None:
    """A run whose digest also matches the newer publication is skipped, not fatal."""
    _, tasks = await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)
    second = await _publication_sharing_tasks(session, tasks)

    report = await _apply(
        session, replace(inventory, publication_dataset_id=second), tmp_path
    )

    assert report.created_runs == 0
    assert {issue.code for issue in report.skipped} == {"attached_to_other_publication"}


async def test_imported_trial_whose_task_name_changed_is_a_conflict_not_a_skip(
    session, users, tmp_path: Path
) -> None:
    """A replayed trial that now names an unpublished task is changed evidence."""
    await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)
    changed = replace(
        inventory,
        trials=(
            replace(
                inventory.trials[0],
                task_name="example/renamed",
                source_task_id_hint=None,
                executed_task_digest=_digest("unknown-task"),
            ),
            *inventory.trials[1:],
        ),
    )

    with pytest.raises(CliRunImportConflict, match="changed or attribution differs"):
        await _apply(session, changed, tmp_path)


async def test_run_imported_for_a_different_dataset_is_a_conflict(
    session, users, tmp_path: Path
) -> None:
    """Reusing a source trial from another catalog dataset never reads as a replay."""
    await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)
    other = Dataset(
        name="example/other",
        org="example",
        version="1.0.0",
        content_hash=_digest("other-dataset"),
        task_count=0,
    )
    session.add(other)
    await session.flush()
    publication = CanonicalDatasetPublication(
        dataset_id=other.dataset_id,
        name=other.name,
        version=other.version,
        source_revision_kind="git_commit",
        source_revision_value=_commit("other"),
        manifest_digest=_digest("other-manifest"),
        manifest_format="ge.harbor-dataset-manifest/v1",
        converter_name="harbor-convert",
        converter_version="1",
        converter_source_commit=_commit("other-converter"),
        converter_mapping_digest=_digest("other-mapping"),
        harbor_version="1",
        source_upstream="https://example.invalid/other",
        source_digest=_digest("other-source"),
        license_expression="Apache-2.0",
        license_source="https://example.invalid/LICENSE",
        notices=[],
        created_by=ADMIN.user_id,
    )
    session.add(publication)
    await session.flush()

    with pytest.raises(CliRunImportConflict, match="already occupied"):
        await cli_run_import._refuse_run_imported_elsewhere(  # type: ignore[attr-defined]
            session, publication, inventory.trials[0]
        )


async def test_existing_publication_evidence_still_requires_the_exact_digest(
    session, users, tmp_path: Path
) -> None:
    """Evidence repairs keep the documented exact-digest rule; no name fallback."""
    publication_id, _ = await _publication(session)
    inventory = _inventory(tmp_path)
    first = inventory.trials[0]
    mismatched = replace(
        inventory,
        publication_dataset_id=publication_id,
        existing_publication_evidence=True,
        trials=(
            replace(first, executed_task_digest=_digest("older")),
            *inventory.trials[1:],
        ),
    )

    with pytest.raises(
        CliRunImportConflict, match="canonical task attribution is missing"
    ):
        await _apply(session, mismatched, tmp_path)


async def test_changed_run_already_imported_elsewhere_is_a_conflict_not_a_skip(
    session, users, tmp_path: Path
) -> None:
    """A source trial changed since its import elsewhere is never skipped."""
    _, tasks = await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)
    second = await _publication_sharing_tasks(session, tasks)
    changed = replace(
        inventory,
        publication_dataset_id=second,
        trials=(
            replace(inventory.trials[0], trial_digest=_digest("changed")),
            *inventory.trials[1:],
        ),
    )

    with pytest.raises(CliRunImportConflict, match="changed or attribution differs"):
        await _apply(session, changed, tmp_path)


async def test_unpublished_name_with_a_hint_naming_another_task_is_a_conflict(
    session, users, tmp_path: Path
) -> None:
    """A missing name whose source id is a published task is never skippable."""
    await _publication(session)
    inventory = _inventory(tmp_path)
    broken = replace(
        inventory,
        trials=(
            replace(
                inventory.trials[0],
                task_name="example/renamed",
                executed_task_digest=_digest("older"),
            ),
            *inventory.trials[1:],
        ),
    )

    with pytest.raises(CliRunImportConflict, match="disagrees with canonical"):
        await _apply(session, broken, tmp_path)


async def test_changed_source_hint_for_a_run_imported_elsewhere_is_a_conflict(
    session, users, tmp_path: Path
) -> None:
    """A run already imported elsewhere whose source id now names another task fails."""
    _, tasks = await _publication(session)
    inventory = _inventory(tmp_path)
    await _apply(session, inventory, tmp_path)
    second = await _publication_sharing_tasks(session, tasks)
    changed = replace(
        inventory,
        publication_dataset_id=second,
        trials=(
            replace(inventory.trials[0], source_task_id_hint="task-b"),
            *inventory.trials[1:],
        ),
    )

    with pytest.raises(CliRunImportConflict, match="disagrees with canonical"):
        await _apply(session, changed, tmp_path)


async def test_name_fallback_refuses_a_digest_that_belongs_to_another_task(
    session, users, tmp_path: Path
) -> None:
    """Task A's name with task B's executed digest is never attached to A."""
    await _publication(session)
    inventory = _inventory(tmp_path)
    mismatched = replace(
        inventory,
        trials=(
            replace(
                inventory.trials[0],
                source_task_id_hint=None,
                executed_task_digest=inventory.trials[1].executed_task_digest,
            ),
            *inventory.trials[1:],
        ),
    )

    with pytest.raises(CliRunImportConflict, match="belongs to another published task"):
        await _apply(session, mismatched, tmp_path)


@pytest.mark.parametrize("score", [0.0, 0.5])
def test_import_status_accepts_successfully_graded_agent_timeout(score):
    """A CLI import keeps the grader's score after an agent time limit."""
    payload = {
        "finished_at": "2026-10-07T13:00:00Z",
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": score}},
    }
    assert cli_run_import._status(payload) == RunStatus.SUCCEEDED
    # No reward at all: the agent ran out of time, so the import is a finished 0.
    payload["verifier_result"] = None
    payload["verifier"] = {
        "started_at": "2026-10-08T13:29:57Z",
        "finished_at": "2026-10-08T13:30:06Z",
    }
    assert cli_run_import._status(payload) == RunStatus.SUCCEEDED
    payload["agent_result"] = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
    }
    payload["agent_execution"] = {"finished_at": "2026-10-07T12:59:00Z"}
    assert cli_run_import._status(payload) == RunStatus.FAILED


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("AgentSafetyRefusalError", "succeeded"),
        ("NonZeroAgentExitCodeError", "failed"),
    ],
)
def test_import_status_follows_harbor_for_an_agent_error(error, status):
    """As ingestion does: an imported refusal keeps its grade and a non-zero exit after
    model calls does not, as Harbor's table counts their rewards (issue 1863)."""
    payload = {
        "finished_at": "2026-10-07T13:00:00Z",
        "exception_info": {"exception_type": error},
        "verifier_result": {"rewards": {"reward": 0.5}},
        "agent_result": {
            "n_input_tokens": 120,
            "n_cache_tokens": 0,
            "n_output_tokens": 40,
        },
        "agent_execution": {
            "started_at": "2026-10-07T12:50:00Z",
            "finished_at": "2026-10-07T12:59:00Z",
        },
    }
    evidence = _TrialEvidence(authority="host_attested")
    assert cli_run_import._status(payload, evidence=evidence) == RunStatus(status)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("AgentSafetyRefusalError", "succeeded"),
        ("NonZeroAgentExitCodeError", "failed"),
        ("CancelledError", "cancelled"),
    ],
)
def test_import_status_reads_a_split_runs_agent_error(error, status):
    """Review (PR 1895): a split run's grader holds no agent error, so status reads the
    agent record's as trial ingestion does; a refusal keeps its grade, an exit fails."""
    agent_record = {
        "finished_at": "2026-10-07T12:59:00Z",
        "exception_info": {"exception_type": error, "exception_message": "x"},
        "agent_result": {
            "n_input_tokens": 12,
            "n_cache_tokens": 0,
            "n_output_tokens": 4,
        },
        "agent_execution": {
            "started_at": "2026-10-07T12:50:00Z",
            "finished_at": "2026-10-07T12:59:00Z",
        },
    }
    grader = {
        "finished_at": "2026-10-07T13:00:00Z",
        "exception_info": None,
        "verifier": {
            "started_at": "2026-10-07T12:59:30Z",
            "finished_at": "2026-10-07T13:00:00Z",
        },
        "verifier_result": {"rewards": {"reward": 0.5}},
    }
    evidence = _TrialEvidence(agent_record=agent_record, authority="batch_attested")

    assert cli_run_import._status(grader, evidence=evidence) == RunStatus(status)


def test_import_status_fails_a_rewardless_refusal_step():
    """Review (PR 1895): a refusal recorded only on a step, with no reward anywhere, is
    a failed import, not a success."""
    payload = {
        "finished_at": "2026-10-14T03:00:02Z",
        "exception_info": None,
        "verifier_result": None,
        "step_results": [
            {
                "step_name": "solve",
                "exception_info": {
                    "exception_type": "AgentSafetyRefusalError",
                    "exception_message": "refused",
                },
                "agent_execution": {"finished_at": "2026-10-14T03:00:00Z"},
                "agent_result": {"n_input_tokens": 10, "n_output_tokens": 5},
                "verifier_result": None,
            }
        ],
    }

    assert cli_run_import._status(payload) == RunStatus.FAILED


@pytest.mark.parametrize(
    ("error", "counter", "bound"),
    [
        ("AgentSafetyRefusalError", 0, True),
        ("AgentSafetyRefusalError", None, False),
        ("NonZeroAgentExitCodeError", 0, False),
        ("NonZeroAgentExitCodeError", None, False),
    ],
)
def test_typed_calls_are_bound_only_when_they_rescue_a_zero_counter_run(
    error, counter, bound
):
    """Calls that keep a zero-counter refusal from failing get the digest and source
    checks; a non-zero exit never counts, so its calls rescue nothing."""
    result = {
        "finished_at": "2026-10-07T13:00:00Z",
        "exception_info": {"exception_type": error},
        "verifier_result": {"rewards": {"reward": 0.5}},
        "agent_result": {
            "n_input_tokens": counter,
            "n_cache_tokens": counter,
            "n_output_tokens": counter,
        },
        "agent_execution": {
            "started_at": "2026-10-07T12:50:00Z",
            "finished_at": "2026-10-07T12:59:00Z",
        },
    }
    candidate = SimpleNamespace(
        result=result, evidence=_TrialEvidence(agent_model_calls=3)
    )
    assert cli_run_import._typed_calls_rescue_usage(candidate) is bound


def test_import_status_does_not_hide_timeout_with_errored_grading():
    """A retained aggregate cannot hide an errored grading dimension on import."""
    payload = {
        "finished_at": "2026-10-07T13:00:00Z",
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": 0.0}},
    }
    evidence = _TrialEvidence(reward_errors={"criterion": {"status": "errored"}})
    assert cli_run_import._status(payload, evidence=evidence) == RunStatus.FAILED


@pytest.mark.parametrize(
    "authority, usage, reason",
    [
        ("absent", 412, "trial_cancelled"),
        ("host_attested", 0, None),
        ("invalid", 412, "artifact_hmac_mismatch"),
    ],
)
def test_import_status_preserves_incomplete_timeout_evidence(authority, usage, reason):
    """A cancelled or model-free agent timeout remains a failed imported run; an
    attestation refusal alone no longer fails it (principal, 2026-10-19)."""
    payload = {
        "finished_at": "2026-10-07T13:00:00Z",
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": 0.0}},
        "agent_result": {
            "n_input_tokens": usage,
            "n_cache_tokens": 0,
            "n_output_tokens": usage,
        },
        "agent_execution": {"finished_at": "2026-10-07T12:59:59Z"},
    }
    assert cli_run_import._status(
        payload, evidence=_TrialEvidence(authority=authority, reason=reason)
    ) == (RunStatus.SUCCEEDED if authority == "invalid" else RunStatus.FAILED)


def test_import_status_preserves_incomplete_batch_grader():
    """An incomplete Batch grader cannot complete an imported timeout trial."""
    payload = {
        "finished_at": "2026-10-07T13:00:00Z",
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": 0.0}},
    }
    evidence = _TrialEvidence(authority="invalid", reason="batch_grader_incomplete")
    assert cli_run_import._status(payload, evidence=evidence) == RunStatus.FAILED


def _crashed_grader_details() -> dict[str, object]:
    """Converted `grade_details.json` of a crashed apex grader run (1545)."""
    from ge_core.harbor.verifier_details import VERIFIER_DETAIL_FORMATS

    message = "LLM grading failed: [Errno 7] Argument list too long: 'claude'"
    document = {
        "grading_run_status": "error",
        "verifier_results": [
            {
                "verifier_id": "ver_8cb0309ee21b4516be3c014b94b8dfc8",
                "score": 0.0,
                "verifier_result_values": {"verifier_crashed": True},
                "status": "error",
                "message": message,
            }
        ],
        "scoring_results": {"final_score": 0.0},
    }
    row = next(r for r in VERIFIER_DETAIL_FORMATS if r.filename == "grade_details.json")
    return row.convert(document, None)


@pytest.mark.parametrize(
    "exception_info", [{"exception_type": "AgentTimeoutError"}, None]
)
def test_a_crashed_grader_fails_import_and_admission_as_ingest_does(exception_info):
    """1545: import status and admin grade admission refuse a crashed grader's 0.0 as
    ingest does, agent error or not. Red before: SUCCEEDED and None."""
    from types import SimpleNamespace

    from ge_api.services.cli_run_artifacts import _completed_grade_attempt_failure

    payload = {
        "finished_at": "2026-10-26T13:00:00Z",
        "exception_info": exception_info,
        "verifier_result": {"rewards": {"reward": 0.0}},
        "agent_result": {
            "n_input_tokens": 412,
            "n_cache_tokens": 0,
            "n_output_tokens": 412,
        },
        "agent_execution": {"finished_at": "2026-10-26T12:59:59Z"},
    }
    evidence = _TrialEvidence(
        authority="host_attested", reward_details=_crashed_grader_details()
    )

    assert cli_run_import._status(payload, evidence=evidence) == RunStatus.FAILED
    candidate = SimpleNamespace(result=payload, evidence=evidence)
    failure = _completed_grade_attempt_failure(
        candidate, graded_error=exception_info is not None
    )
    assert failure is not None and failure.code == "verifier_not_scored"


async def test_apply_import_prices_retained_usage_with_shared_catalog_cache(
    session, users, tmp_path
):
    """Each imported run receives catalog prices from one shared provider read."""
    from datetime import UTC, datetime
    from decimal import Decimal
    from types import SimpleNamespace

    from ge_core.harbor.trajectory_metrics import summarize_trajectories
    from ge_core.ports.model_gateway import ModelPrice

    await _publication(session)
    inventory = _inventory(tmp_path)
    summary = summarize_trajectories(
        [{"agent": {"name": "codex", "model_name": "openai/gpt-5.5"}}],
        [{"total_prompt_tokens": 100, "total_completion_tokens": 10}],
    )
    summary["trajectories"] = [
        {
            "model_name": "openai/gpt-5.5",
            "model_provider": "openai",
            "metrics": {
                "total_prompt_tokens": 100,
                "total_cached_tokens": 0,
                "total_completion_tokens": 10,
            },
        }
    ]
    inventory = replace(
        inventory,
        trials=tuple(
            replace(
                artifact,
                trial_candidate=replace(
                    artifact.trial_candidate,
                    evidence=replace(
                        artifact.trial_candidate.evidence, retained_metrics=summary
                    ),
                ),
            )
            for artifact in inventory.trials
        ),
    )
    reads = []

    class Catalogs:
        """One current OpenAI catalog, counted across all imported task runs."""

        providers = {
            "openai": SimpleNamespace(id="openai", harbor_model_prefix="openai")
        }

        async def catalog(self, provider, *, freshness):
            """Record provider I/O and supply an exact advertised model price."""
            reads.append(provider)
            return SimpleNamespace(
                models=[
                    SimpleNamespace(
                        harbor_model_name="openai/gpt-5.5",
                        price=ModelPrice(
                            input_usd_per_token=Decimal("0.001"),
                            output_usd_per_token=Decimal("0.003"),
                            observed_at=datetime(2026, 10, 13, tzinfo=UTC),
                        ),
                    )
                ],
                endpoint="https://catalog.example/api",
                freshness=freshness,
            )

    await apply_cli_run_import(
        session,
        inventory,
        ADMIN,
        storage=LocalFileStorage(tmp_path / "objects"),
        snapshot_root=tmp_path / "artifact-cache",
        model_catalogs=Catalogs(),
    )
    assert reads == ["openai"]
    for artifact in inventory.trials:
        trial = await session.get(Trial, artifact.source_trial_id)
        assert trial is not None
        assert trial.harbor_payload["_ge_retained_metrics"][
            "estimated_cost_usd"
        ] == pytest.approx(0.13)
        job = await session.get(Job, trial.job_id)
        assert job is not None
        assert job.harbor_payload["_ge_retained_metrics"][
            "estimated_cost_usd"
        ] == pytest.approx(0.13)


def _crashed_step_payload() -> dict:
    """Trial 3c1d5ae3's shape: a scored step, then a step that crashed in setup."""
    return {
        "finished_at": "2026-10-14T03:00:00Z",
        "exception_info": None,
        "verifier_result": {"rewards": {"reward": 0.0}},
        "step_results": [
            {"step_name": "security", "exception_info": None},
            {
                "step_name": "tests",
                "exception_info": {
                    "exception_type": "NonZeroAgentExitCodeError",
                    "exception_message": "hooks.json: Permission denied",
                },
            },
        ],
    }


def test_import_status_fails_a_multi_step_run_whose_step_crashed():
    """An imported run whose step raised is failed, as at live ingest (2026-10-14)."""
    assert cli_run_import._status(_crashed_step_payload()) == RunStatus.FAILED


def test_grade_admission_refuses_a_multi_step_run_whose_step_crashed():
    """Admin grade admission names the failed step instead of admitting a 0."""
    from types import SimpleNamespace

    from ge_api.services.cli_run_artifacts import _completed_grade_attempt_failure

    candidate = SimpleNamespace(
        result=_crashed_step_payload(), evidence=_TrialEvidence()
    )
    failure = _completed_grade_attempt_failure(candidate, graded_error=False)

    assert failure is not None and failure.message.startswith("step tests:")


def test_import_status_keeps_a_cancelled_step_cancelled():
    """A run Harbor cancelled mid-step imports as cancelled, not failed."""
    payload = _crashed_step_payload()
    payload["exception_info"] = {"exception_type": "CancelledError"}
    payload["step_results"][1]["exception_info"] = {"exception_type": "CancelledError"}

    assert cli_run_import._status(payload) == RunStatus.CANCELLED


def test_a_split_runs_failed_agent_step_fails_import_and_admission():
    """A split run's grader result has no steps; status and admission read the agent
    record's, so a failed agent step is never imported or admitted as a score."""
    from types import SimpleNamespace

    from ge_api.services.cli_run_artifacts import _completed_grade_attempt_failure

    agent_record = _crashed_step_payload()
    grader = {
        key: value for key, value in agent_record.items() if key != "step_results"
    }
    evidence = _TrialEvidence(agent_record=agent_record)

    assert cli_run_import._status(grader, evidence=evidence) == RunStatus.FAILED
    candidate = SimpleNamespace(result=grader, evidence=evidence)
    failure = _completed_grade_attempt_failure(candidate, graded_error=False)
    assert failure is not None and failure.message.startswith("step tests:")


def test_a_refused_step_beside_an_errored_judge_fails_import_and_admission():
    """Review (PR 1895): import status, grade admission and analysis selection spare a
    refused step only beside the grade live ingest accepts, so a judge error fails."""
    from types import SimpleNamespace

    from ge_api.services.cli_run_artifacts import (
        _completed_grade_attempt_failure,
        _newest_non_errored_candidate,
    )

    payload = _crashed_step_payload()
    payload["step_results"][1]["exception_info"] = {
        "exception_type": "AgentSafetyRefusalError",
        "exception_message": "no",
    }
    errors = {"criterion": {"status": "errored", "error": "down", "kind": "judge"}}
    evidence = _TrialEvidence(authority="host_attested", reward_errors=errors)

    assert cli_run_import._status(payload, evidence=evidence) == RunStatus.FAILED
    candidate = SimpleNamespace(result=payload, evidence=evidence)
    failure = _completed_grade_attempt_failure(candidate, graded_error=False)
    assert failure is not None and failure.message.startswith("step tests:")
    with pytest.raises(ValueError, match="no non-errored attempt"):
        _newest_non_errored_candidate((("core", "trial", candidate),))
