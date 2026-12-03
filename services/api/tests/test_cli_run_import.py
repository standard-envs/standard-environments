"""Project one multi-task CLI job into ordinary task runs plus analyses."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CliJobImport,
    Dataset,
    JobSubmission,
    Task,
    Trial,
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
    apply_cli_run_import,
)
from ge_api.services.results import _TrialCandidate, _TrialEvidence
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

ADMIN = Principal(user_id="dev-admin", role=Role.ADMIN)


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


def _candidate(payload: dict[str, object]) -> _TrialCandidate:
    return _TrialCandidate(result=payload, evidence=_TrialEvidence())


def _canonical_attribution_rows() -> tuple[
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
    CanonicalDatasetTask,
    Task,
]:
    """Build a publication with two complete canonical task memberships."""
    dataset_id = uuid4()
    publication = CanonicalDatasetPublication(
        dataset_id=dataset_id,
        name="example/benchmark",
        version="1.0.0",
        source_revision_kind="git_commit",
        source_revision_value=_commit("source"),
        manifest_digest=_digest("manifest"),
        manifest_format="ge.harbor-dataset-manifest/v1",
        converter_name="harbor-convert",
        converter_version="1",
        converter_mapping_digest=_digest("mapping"),
        harbor_version="1",
        source_upstream="https://example.invalid/benchmark",
        source_digest=_digest("source"),
        license_expression="Apache-2.0",
        license_source="https://example.invalid/LICENSE",
        notices=[],
        created_by=ADMIN.user_id,
        created_at=datetime(2026, 8, 25, tzinfo=UTC),
        signed_in_scored_run_count=0,
        public_scored_run_count=0,
        is_current=True,
    )
    tasks: list[Task] = []
    memberships: list[CanonicalDatasetTask] = []
    for ordinal, marker in enumerate(("a", "b")):
        task = Task(
            task_id=uuid4(),
            org="example",
            name=f"task-{marker}",
            version=1,
            digest=_digest(f"canonical-{marker}"),
            archive_digest=_digest(f"archive-{marker}"),
            contributor_id=ADMIN.user_id,
            title=f"Task {marker}",
            domain="science",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
        membership = CanonicalDatasetTask(
            dataset_id=dataset_id,
            ordinal=ordinal,
            source_task_id=f"task-{marker}",
            harbor_name=f"example/task-{marker}",
            bundle_path=f"tasks/task-{marker}",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=task.archive_digest,
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=1,
            dimensions=["reward"],
            app_identities=[],
        )
        tasks.append(task)
        memberships.append(membership)
    return publication, memberships[0], tasks[0], memberships[1], tasks[1]


def _canonical_artifact(executed_task_digest: str) -> CliTrialArtifact:
    """Build a typed retained run whose task name identifies task-a."""
    source_job_id = uuid4()
    source_trial_id = uuid4()
    trial_name = "task-a__trial"
    source_job_dir = Path("/retained/jobs/source")
    source_trial_dir = source_job_dir / trial_name
    analysis_job_id = uuid4()
    analysis_trial_id = uuid4()
    analysis = CliAnalysisArtifact(
        source_harbor_job_id=analysis_job_id,
        source_analysis_trial_id=analysis_trial_id,
        target_trial_name=trial_name,
        job_ref="jobs/example/analyze",
        trial_ref="jobs/example/analyze/analysis-task-a",
        job_digest=_digest("analysis-job"),
        trial_digest=_digest("analysis-trial"),
        report_digest=_digest("analysis-report"),
        report={
            "checks": {
                "reward_hacking": {"outcome": "pass", "explanation": "clear"},
                "task_specification": {"outcome": "pass", "explanation": "clear"},
            }
        },
        agent="codex",
        model="openai/gpt-5.5",
        job_payload={"id": str(analysis_job_id), "n_total_trials": 1},
        trial_candidate=_candidate(
            {"id": str(analysis_trial_id), "trial_name": "analysis-task-a"}
        ),
        source_job_dir=Path("/retained/jobs/analyze"),
        source_trial_dir=Path("/retained/jobs/analyze/analysis-task-a"),
    )
    return CliTrialArtifact(
        catalog_dataset_id="example/benchmark",
        verification_run_id="accepted-run",
        source_harbor_job_id=source_job_id,
        source_trial_id=source_trial_id,
        trial_name=trial_name,
        task_name="example/task-a",
        source_task_id_hint="task-a",
        executed_task_digest=executed_task_digest,
        job_ref="jobs/example/source/run",
        trial_ref=f"jobs/example/source/run/{trial_name}",
        job_digest=_digest("source-job"),
        trial_digest=_digest("source-trial"),
        job_payload={"id": str(source_job_id), "n_total_trials": 1},
        trial_candidate=_candidate(
            {
                "id": str(source_trial_id),
                "trial_name": trial_name,
                "task_name": "example/task-a",
                "_lock_task_digest": executed_task_digest,
            }
        ),
        source_job_dir=source_job_dir,
        source_trial_dir=source_trial_dir,
        analysis=analysis,
    )


def _cli_run_import_record(
    artifact: CliTrialArtifact, task: Task, dataset_id: UUID
) -> CliJobImport:
    """Build complete run-projection provenance for a retained source trial."""
    return CliJobImport(
        job_id=uuid4(),
        projection_kind=cli_run_import.CLI_TASK_RUN,
        source_harbor_job_id=artifact.source_harbor_job_id,
        source_trial_id=artifact.source_trial_id,
        source_job_digest=artifact.job_digest,
        source_trial_digest=artifact.trial_digest,
        source_report_digest=None,
        executed_task_digest=artifact.executed_task_digest,
        canonical_task_id=task.task_id,
        canonical_task_digest=task.digest,
        dataset_id=dataset_id,
        artifact_ref=artifact.trial_ref,
        importer_version=cli_run_import.IMPORTER_VERSION,
    )


def _projection_fixture():
    """Return independent expected values and durable rows for one run projection."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _canonical_artifact(task.digest)
    projected_id = uuid4()
    expected = {
        "projection_kind": cli_run_import.CLI_TASK_RUN,
        "source_harbor_job_id": artifact.source_harbor_job_id,
        "source_trial_id": artifact.source_trial_id,
        "source_job_digest": artifact.job_digest,
        "source_trial_digest": artifact.trial_digest,
        "source_report_digest": None,
        "executed_task_digest": artifact.executed_task_digest,
        "canonical_task_id": task.task_id,
        "canonical_task_digest": task.digest,
        "dataset_id": publication.dataset_id,
        "artifact_ref": artifact.trial_ref,
        "importer_version": cli_run_import.IMPORTER_VERSION,
    }
    record = _cli_run_import_record(artifact, task, publication.dataset_id)
    record.job_id = projected_id
    submission = JobSubmission(
        job_id=projected_id,
        kind="harbor_run",
        submitted_by=ADMIN.user_id,
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        harbor_job_config={
            "agents": [{"name": "codex", "model_name": "openai/gpt-5.5"}],
            "tasks": [{"name": artifact.task_name}],
        },
        attempts=0,
        max_attempts=3,
        orchestration="external",
        deployment="local",
    )
    trial = Trial(
        trial_id=artifact.source_trial_id,
        job_id=projected_id,
        trial_name=artifact.trial_name,
        task_name=artifact.task_name,
        agent_name="codex",
        credential_source=CredentialSource.UNKNOWN,
    )
    return artifact, projected_id, expected, record, submission, trial


class _Rows:
    """Provide row access for session execute results."""

    def __init__(self, rows: Sequence[tuple[object, ...]]) -> None:
        """Hold rows returned by a fake session read."""
        self._rows = list(rows)

    def all(self) -> list[tuple[object, ...]]:
        """Return every configured row."""
        return self._rows

    def first(self) -> tuple[object, ...] | None:
        """Return the first configured row, if any."""
        return self._rows[0] if self._rows else None


class _Values:
    """Provide access to a scalar query result."""

    def __init__(self, values: list[object]) -> None:
        """Hold scalar values returned by a fake session read."""
        self._values = values

    def all(self) -> list[object]:
        """Return every configured scalar value."""
        return self._values


class _CanonicalSession:
    """Answer canonical reads from transient publication and task rows."""

    def __init__(
        self,
        publication: CanonicalDatasetPublication,
        memberships: list[CanonicalDatasetTask],
        tasks: list[Task],
        artifact: CliTrialArtifact,
        imported_elsewhere: list[tuple[CliJobImport, str]] | None = None,
    ) -> None:
        """Keep domain rows for keyed responses at the session boundary."""
        self.publication = publication
        self.memberships = memberships
        self.tasks = tasks
        self.artifact = artifact
        self.imported_elsewhere = imported_elsewhere or []

    async def scalar(self, statement):
        """Return a publication or matching membership field by its key."""
        description = statement.column_descriptions[0]
        values = tuple(statement.compile().params.values())
        if description["entity"] is CanonicalDatasetPublication:
            pinned = next((value for value in values if isinstance(value, UUID)), None)
            if pinned is not None and pinned != self.publication.dataset_id:
                return None
            return self.publication
        name = description["name"]
        if name == "harbor_name":
            return next(
                (
                    membership.harbor_name
                    for membership in self.memberships
                    if membership.dataset_id == self.publication.dataset_id
                    and membership.task_digest == self.artifact.executed_task_digest
                ),
                None,
            )
        if name == "source_task_id":
            return next(
                (
                    membership.source_task_id
                    for membership in self.memberships
                    if membership.dataset_id in values
                    and (
                        membership.task_id in values
                        or membership.source_task_id in values
                    )
                ),
                None,
            )
        return None

    async def scalars(self, statement):
        """Return source ids for the artifact's named canonical membership."""
        values = tuple(statement.compile().params.values())
        if self.artifact.task_name not in values:
            return _Values([])
        return _Values(
            [
                membership.source_task_id
                for membership in self.memberships
                if membership.dataset_id == self.publication.dataset_id
                and membership.harbor_name == self.artifact.task_name
            ]
        )

    async def execute(self, statement):
        """Return external imports or rows matching the artifact's canonical key."""
        entities = tuple(
            description["entity"] for description in statement.column_descriptions
        )
        values = tuple(statement.compile().params.values())
        if entities[0] is CliJobImport:
            return _Rows(
                [
                    (record, name)
                    for record, name in self.imported_elsewhere
                    if record.source_trial_id == self.artifact.source_trial_id
                    and record.dataset_id != self.publication.dataset_id
                ]
            )
        if entities == (CanonicalDatasetTask, Task):
            exact_digest = self.artifact.executed_task_digest in values
            rows = []
            for membership in self.memberships:
                identity_matches = (
                    membership.harbor_name == self.artifact.task_name
                    or self.artifact.source_task_id_hint in values
                    and membership.source_task_id == self.artifact.source_task_id_hint
                )
                if (
                    membership.dataset_id != self.publication.dataset_id
                    or not identity_matches
                    or exact_digest
                    and membership.task_digest != self.artifact.executed_task_digest
                ):
                    continue
                task = next(
                    (
                        task
                        for task in self.tasks
                        if task.task_id == membership.task_id
                        and task.digest == membership.task_digest
                    ),
                    None,
                )
                if task is not None:
                    rows.append((membership, task))
            return _Rows(rows)
        return _Rows([])


class _ProjectionSession:
    """Answer provenance, job and trial reads with complete ORM values."""

    def __init__(self, record, jobs=None, trials=None) -> None:
        """Store read-boundary responses for a projection decision."""
        self.record = record
        self.jobs = jobs or {}
        self.trials = trials or {}

    async def scalar(self, statement):
        """Return the configured import provenance row."""
        return self.record

    async def get(self, model, identity):
        """Return the configured durable job or retained source trial."""
        if model is JobSubmission:
            return self.jobs.get(identity)
        if model is Trial:
            return self.trials.get(identity)
        return None


async def test_name_fallback_refuses_digest_owned_by_another_published_task() -> None:
    """Do not attach a name fallback when its digest belongs to task-b."""
    publication, named_membership, named_task, digest_membership, digest_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(digest_task.digest)
    session = _CanonicalSession(
        publication,
        [named_membership, digest_membership],
        [named_task, digest_task],
        artifact,
    )

    with pytest.raises(
        CliRunImportConflict,
        match="executed task digest belongs to another published task",
    ):
        await cli_run_import.resolve_canonical_target(
            cast(AsyncSession, session),
            artifact,
        )


async def test_canonical_target_uses_matching_task_digest() -> None:
    """Resolve a run to the published membership with its executed digest."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(named_task.digest)
    target = await cli_run_import.resolve_canonical_target(
        cast(
            AsyncSession,
            _CanonicalSession(
                publication,
                [named_membership, other_membership],
                [named_task, other_task],
                artifact,
            ),
        ),
        artifact,
    )

    assert target.task.task_id == named_task.task_id
    assert target.matched_by_name is False


async def test_canonical_target_uses_same_name_for_unpublished_digest() -> None:
    """Attach by name when the publication has no owner for the digest."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(_digest("old-unpublished-task"))
    target = await cli_run_import.resolve_canonical_target(
        cast(
            AsyncSession,
            _CanonicalSession(
                publication,
                [named_membership, other_membership],
                [named_task, other_task],
                artifact,
            ),
        ),
        artifact,
    )

    assert target.task.task_id == named_task.task_id
    assert target.matched_by_name is True


async def test_existing_publication_refuses_name_fallback() -> None:
    """Require exact digest membership when repairing an existing publication."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(_digest("old-unpublished-task"))

    with pytest.raises(
        CliRunImportConflict, match="canonical task attribution is missing"
    ):
        await cli_run_import.resolve_canonical_target(
            cast(
                AsyncSession,
                _CanonicalSession(
                    publication,
                    [named_membership, other_membership],
                    [named_task, other_task],
                    artifact,
                ),
            ),
            artifact,
            attach_by_name=False,
        )


async def test_canonical_target_refuses_mismatched_verification_task_id() -> None:
    """Reject a published name paired with a distinct hinted task identity."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = replace(
        _canonical_artifact(other_task.digest), source_task_id_hint="task-b"
    )

    with pytest.raises(
        CliRunImportConflict,
        match="verification task id disagrees with canonical membership",
    ):
        await cli_run_import.resolve_canonical_target(
            cast(
                AsyncSession,
                _CanonicalSession(
                    publication,
                    [named_membership, other_membership],
                    [named_task, other_task],
                    artifact,
                ),
            ),
            artifact,
        )


async def test_canonical_target_reports_unpublished_task() -> None:
    """Report a not-published issue when neither digest nor name is a member."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = replace(
        _canonical_artifact(_digest("unpublished")),
        task_name="example/not-published",
        source_task_id_hint=None,
    )

    with pytest.raises(
        cli_run_import.CliRunTaskNotPublished,
        match="task example/not-published is not published in this dataset",
    ):
        await cli_run_import.resolve_canonical_target(
            cast(
                AsyncSession,
                _CanonicalSession(
                    publication,
                    [named_membership, other_membership],
                    [named_task, other_task],
                    artifact,
                ),
            ),
            artifact,
        )


async def test_unpublished_name_with_published_hint_is_conflict() -> None:
    """Reject an unpublished name when its verification hint names another task."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = replace(
        _canonical_artifact(_digest("unpublished")),
        task_name="example/not-published",
        source_task_id_hint="task-b",
    )

    with pytest.raises(
        CliRunImportConflict,
        match="verification task id disagrees with canonical membership",
    ):
        await cli_run_import.resolve_canonical_target(
            cast(
                AsyncSession,
                _CanonicalSession(
                    publication,
                    [named_membership, other_membership],
                    [named_task, other_task],
                    artifact,
                ),
            ),
            artifact,
        )


async def test_canonical_publication_missing_is_conflict() -> None:
    """Refuse an import whose catalog dataset has no canonical publication."""

    class MissingPublicationSession:
        """Return no row for the canonical publication read."""

        async def scalar(self, statement):
            """Model an absent canonical publication."""
            return None

    with pytest.raises(CliRunImportConflict, match="canonical publication is missing"):
        await cli_run_import._resolve_canonical_publication(
            cast(AsyncSession, MissingPublicationSession()), "example/benchmark"
        )


async def test_run_imported_against_same_dataset_name_is_attached_elsewhere() -> None:
    """Keep an identical prior run attached to its earlier publication."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(named_task.digest)
    other_dataset_id = uuid4()
    old_membership = CanonicalDatasetTask(
        dataset_id=other_dataset_id,
        ordinal=named_membership.ordinal,
        source_task_id=named_membership.source_task_id,
        harbor_name=named_membership.harbor_name,
        bundle_path=named_membership.bundle_path,
        task_id=named_membership.task_id,
        task_digest=named_membership.task_digest,
        bundle_manifest_digest=named_membership.bundle_manifest_digest,
        step_count=named_membership.step_count,
        verifier_environment_mode=named_membership.verifier_environment_mode,
        environment_type=named_membership.environment_type,
        criterion_count=named_membership.criterion_count,
        dimensions=named_membership.dimensions,
        app_identities=named_membership.app_identities,
    )
    record = _cli_run_import_record(artifact, named_task, other_dataset_id)
    session = _CanonicalSession(
        publication,
        [named_membership, other_membership, old_membership],
        [named_task, other_task],
        artifact,
        [(record, publication.name)],
    )

    with pytest.raises(
        cli_run_import.CliRunAttachedElsewhere,
        match="already imported against another publication of this dataset",
    ):
        await cli_run_import._refuse_run_imported_elsewhere(
            cast(AsyncSession, session),
            publication,
            artifact,
        )


async def test_run_imported_under_different_dataset_name_is_conflict() -> None:
    """Refuse a source trial already owned by an unrelated dataset import."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(named_task.digest)
    record = _cli_run_import_record(artifact, named_task, uuid4())
    session = _CanonicalSession(
        publication,
        [named_membership, other_membership],
        [named_task, other_task],
        artifact,
        [(record, "example/another-dataset")],
    )

    with pytest.raises(
        CliRunImportConflict, match="source trial identity is already occupied"
    ):
        await cli_run_import._refuse_run_imported_elsewhere(
            cast(AsyncSession, session),
            publication,
            artifact,
        )


async def test_run_imported_elsewhere_refuses_changed_source() -> None:
    """Refuse prior provenance when its source trial digest has changed."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(named_task.digest)
    record = _cli_run_import_record(artifact, named_task, uuid4())
    record.source_trial_digest = _digest("changed-source-trial")
    session = _CanonicalSession(
        publication,
        [named_membership, other_membership],
        [named_task, other_task],
        artifact,
        [(record, publication.name)],
    )

    with pytest.raises(
        CliRunImportConflict, match="source trial changed or attribution differs"
    ):
        await cli_run_import._refuse_run_imported_elsewhere(
            cast(AsyncSession, session),
            publication,
            artifact,
        )


async def test_run_imported_elsewhere_refuses_mismatched_task_hint() -> None:
    """Refuse an otherwise matching prior import with a different task hint."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = replace(
        _canonical_artifact(named_task.digest), source_task_id_hint="task-b"
    )
    other_dataset_id = uuid4()
    old_membership = CanonicalDatasetTask(
        dataset_id=other_dataset_id,
        ordinal=named_membership.ordinal,
        source_task_id=named_membership.source_task_id,
        harbor_name=named_membership.harbor_name,
        bundle_path=named_membership.bundle_path,
        task_id=named_membership.task_id,
        task_digest=named_membership.task_digest,
        bundle_manifest_digest=named_membership.bundle_manifest_digest,
        step_count=named_membership.step_count,
        verifier_environment_mode=named_membership.verifier_environment_mode,
        environment_type=named_membership.environment_type,
        criterion_count=named_membership.criterion_count,
        dimensions=named_membership.dimensions,
        app_identities=named_membership.app_identities,
    )
    record = _cli_run_import_record(artifact, named_task, other_dataset_id)
    session = _CanonicalSession(
        publication,
        [named_membership, other_membership, old_membership],
        [named_task, other_task],
        artifact,
        [(record, publication.name)],
    )

    with pytest.raises(
        CliRunImportConflict,
        match="verification task id disagrees with canonical membership",
    ):
        await cli_run_import._refuse_run_imported_elsewhere(
            cast(AsyncSession, session),
            publication,
            artifact,
        )


async def test_unrecorded_projection_is_new_when_ids_are_free() -> None:
    """Treat an import as new when neither projected identity is occupied."""
    artifact, projected_id, expected, _, _, _ = _projection_fixture()

    exists = await cli_run_import._existing_projection(
        cast(AsyncSession, _ProjectionSession(None)),
        source_trial_id=artifact.source_trial_id,
        projected_id=projected_id,
        expected=expected,
        changed_message="source trial changed or attribution differs",
    )

    assert exists is False


async def test_projection_refuses_occupied_projected_job_id() -> None:
    """Do not reuse a deterministic job id that has no import provenance."""
    artifact, projected_id, expected, _, submission, _ = _projection_fixture()

    with pytest.raises(
        CliRunImportConflict, match="projected job identity is already occupied"
    ):
        await cli_run_import._existing_projection(
            cast(AsyncSession, _ProjectionSession(None, {projected_id: submission})),
            source_trial_id=artifact.source_trial_id,
            projected_id=projected_id,
            expected=expected,
            changed_message="source trial changed or attribution differs",
        )


async def test_projection_refuses_occupied_source_trial_id() -> None:
    """Do not adopt a retained trial id without its import provenance."""
    artifact, projected_id, expected, _, _, trial = _projection_fixture()

    with pytest.raises(
        CliRunImportConflict, match="source trial identity is already occupied"
    ):
        await cli_run_import._existing_projection(
            cast(
                AsyncSession,
                _ProjectionSession(None, trials={artifact.source_trial_id: trial}),
            ),
            source_trial_id=artifact.source_trial_id,
            projected_id=projected_id,
            expected=expected,
            changed_message="source trial changed or attribution differs",
        )


async def test_projection_reuses_matching_provenance_and_durable_job() -> None:
    """Recognize a replay when its provenance and durable job both match."""
    artifact, projected_id, expected, record, submission, _ = _projection_fixture()

    exists = await cli_run_import._existing_projection(
        cast(AsyncSession, _ProjectionSession(record, {projected_id: submission})),
        source_trial_id=artifact.source_trial_id,
        projected_id=projected_id,
        expected=expected,
        changed_message="source trial changed or attribution differs",
    )

    assert exists is True


async def test_projection_refuses_historic_job_id_after_projection_repin() -> None:
    """Reject a valid historic import id that differs from the current projection id."""
    artifact, projected_id, expected, record, submission, _ = _projection_fixture()
    historic_job_id = uuid4()
    record.job_id = historic_job_id
    submission.job_id = historic_job_id

    with pytest.raises(
        CliRunImportConflict, match="source trial changed or attribution differs"
    ):
        await cli_run_import._existing_projection(
            cast(
                AsyncSession,
                _ProjectionSession(record, {historic_job_id: submission}),
            ),
            source_trial_id=artifact.source_trial_id,
            projected_id=projected_id,
            expected=expected,
            changed_message="source trial changed or attribution differs",
        )


async def test_projection_refuses_changed_attribution() -> None:
    """Reject changed source evidence when provenance still pins the older digest."""
    artifact, projected_id, expected, record, submission, _ = _projection_fixture()
    changed_artifact = replace(artifact, trial_digest=_digest("changed-source"))
    changed_expected = {
        **expected,
        "source_trial_digest": changed_artifact.trial_digest,
    }

    with pytest.raises(
        CliRunImportConflict, match="source trial changed or attribution differs"
    ):
        await cli_run_import._existing_projection(
            cast(AsyncSession, _ProjectionSession(record, {projected_id: submission})),
            source_trial_id=changed_artifact.source_trial_id,
            projected_id=projected_id,
            expected=changed_expected,
            changed_message="source trial changed or attribution differs",
        )


async def test_projection_detects_job_deleted_after_provenance_read() -> None:
    """Detect a concurrent job deletion between provenance and job reads."""
    artifact, projected_id, expected, record, _, _ = _projection_fixture()

    with pytest.raises(
        CliRunImportConflict, match="projection provenance has no durable job"
    ):
        await cli_run_import._existing_projection(
            cast(AsyncSession, _ProjectionSession(record)),
            source_trial_id=artifact.source_trial_id,
            projected_id=projected_id,
            expected=expected,
            changed_message="source trial changed or attribution differs",
        )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(17, None, id="non-string"),
        pytest.param("not-a-timestamp", None, id="invalid"),
        pytest.param(
            "2026-08-25T22:03:16Z",
            datetime(2026, 8, 25, 22, 3, 16, tzinfo=UTC),
            id="zulu",
        ),
        pytest.param(
            "2026-08-25T22:03:16",
            datetime(2026, 8, 25, 22, 3, 16, tzinfo=UTC),
            id="naive-utc",
        ),
        pytest.param(
            "2026-08-25T22:03:16+02:00",
            datetime(2026, 8, 25, 22, 3, 16, tzinfo=timezone(timedelta(hours=2))),
            id="offset-aware",
        ),
    ],
)
def test_import_timestamp_normalizes_supported_values(value, expected) -> None:
    """Normalize retained timestamp strings and ignore invalid values."""
    assert cli_run_import._timestamp(value) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        pytest.param(
            RunStatus.SUCCEEDED,
            {
                "n_completed_trials": 1,
                "n_errored_trials": 0,
                "n_running_trials": 0,
                "n_pending_trials": 0,
                "n_cancelled_trials": 0,
                "n_retries": 0,
            },
            id="succeeded",
        ),
        pytest.param(
            RunStatus.FAILED,
            {
                "n_completed_trials": 0,
                "n_errored_trials": 1,
                "n_running_trials": 0,
                "n_pending_trials": 0,
                "n_cancelled_trials": 0,
                "n_retries": 0,
            },
            id="failed",
        ),
        pytest.param(
            RunStatus.CANCELLED,
            {
                "n_completed_trials": 0,
                "n_errored_trials": 0,
                "n_running_trials": 0,
                "n_pending_trials": 0,
                "n_cancelled_trials": 1,
                "n_retries": 0,
            },
            id="cancelled",
        ),
    ],
)
def test_trial_projection_payload_counts_terminal_status(status, expected) -> None:
    """Project one terminal trial with only its matching Harbor count."""
    payload = cli_run_import._one_trial_job_payload(
        {
            "id": "source-job",
            "stats": {"n_completed_trials": 8},
            "trial_results": ["not copied"],
            "n_total_trials": 8,
            "started_at": "2026-08-25T22:02:16Z",
            "task_name": "example/task-a",
        },
        status=status,
    )

    assert payload["n_total_trials"] == 1
    assert payload["stats"] == expected
    assert "id" not in payload
    assert "trial_results" not in payload


async def test_reported_task_run_count_defaults_to_zero() -> None:
    """Treat a missing observed task-run count as zero."""

    class EmptyCountSession:
        """Return no count row at the session boundary."""

        async def scalar(self, statement):
            """Model no matching imported runs."""
            return None

    assert (
        await cli_run_import._observed_count(
            cast(AsyncSession, EmptyCountSession()), uuid4()
        )
        == 0
    )


def test_import_report_counts_runs_analyses_and_name_attachments() -> None:
    """Count new run and analysis projections plus name-based attribution."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    fallback_artifact = _canonical_artifact(_digest("old-unpublished-task"))
    exact_artifact_one = _canonical_artifact(task.digest)
    exact_artifact_two = _canonical_artifact(task.digest)
    target_by_name = cli_run_import.CanonicalTarget(publication, membership, task, True)
    target_by_digest = cli_run_import.CanonicalTarget(
        publication, membership, task, False
    )
    planned = [
        cli_run_import._PlannedTrial(
            fallback_artifact,
            target_by_name,
            uuid4(),
            uuid4(),
            run_exists=True,
            analysis_exists=False,
        ),
        cli_run_import._PlannedTrial(
            exact_artifact_one,
            target_by_digest,
            uuid4(),
            uuid4(),
            run_exists=True,
            analysis_exists=True,
        ),
        cli_run_import._PlannedTrial(
            exact_artifact_two,
            target_by_digest,
            uuid4(),
            uuid4(),
            run_exists=False,
            analysis_exists=True,
        ),
    ]
    inventory = DatasetRunInventory(
        "example/benchmark",
        "accepted-run",
        (fallback_artifact, exact_artifact_one, exact_artifact_two),
    )

    report = cli_run_import._report(
        inventory,
        dry_run=True,
        planned=planned,
        already_present=4,
        created_runs=0,
        created_analyses=0,
        artifact_snapshots_attached=0,
        observed_task_run_count=5,
    )

    assert report.would_create_runs == 1
    assert report.would_create_analyses == 1
    assert report.attached_by_name == 1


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
