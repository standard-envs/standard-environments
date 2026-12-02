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
