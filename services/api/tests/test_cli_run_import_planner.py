"""Read-only CLI run import planner coverage."""

from __future__ import annotations

from dataclasses import replace
from typing import cast
from uuid import UUID, uuid4

import pytest
from cli_run_import_planner_support import (
    _planner_analysis_projection,
    _planner_run_projection,
    _PlannerSession,
    _with_completed_grades,
)
from cli_run_import_test_support import (
    ADMIN,
    _candidate,
    _canonical_artifact,
    _canonical_attribution_rows,
    _digest,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import cli_run_import
from ge_api.services.cli_run_artifacts import CliTrialArtifact, DatasetRunInventory
from ge_api.services.cli_run_import import CliRunImportConflict


def _with_source_ids(
    artifact: CliTrialArtifact,
    *,
    source_trial_id: UUID | None = None,
    source_analysis_trial_id: UUID | None = None,
) -> CliTrialArtifact:
    """Copy an artifact while keeping its run and analyzer payload IDs aligned."""
    run_id = source_trial_id or artifact.source_trial_id
    analysis_id = source_analysis_trial_id or artifact.analysis.source_analysis_trial_id
    run_payload = cast(dict[str, object], artifact.trial_candidate.result)
    analysis_payload = cast(dict[str, object], artifact.analysis.trial_candidate.result)
    return replace(
        artifact,
        source_trial_id=run_id,
        trial_candidate=_candidate({**run_payload, "id": str(run_id)}),
        analysis=replace(
            artifact.analysis,
            source_analysis_trial_id=analysis_id,
            trial_candidate=_candidate({**analysis_payload, "id": str(analysis_id)}),
        ),
    )


def _with_trial_name(artifact: CliTrialArtifact, trial_name: str) -> CliTrialArtifact:
    """Copy an artifact with distinct source paths and a paired analyzer target."""
    analysis_trial_name = f"analysis-{trial_name}"
    run_payload = cast(dict[str, object], artifact.trial_candidate.result)
    analysis_payload = cast(dict[str, object], artifact.analysis.trial_candidate.result)
    source_job_dir = artifact.source_job_dir
    analysis_job_dir = artifact.analysis.source_job_dir
    return replace(
        artifact,
        trial_name=trial_name,
        trial_ref=f"{artifact.job_ref}/{trial_name}",
        trial_candidate=_candidate({**run_payload, "trial_name": trial_name}),
        source_trial_dir=source_job_dir / trial_name,
        analysis=replace(
            artifact.analysis,
            target_trial_name=trial_name,
            trial_ref=f"{artifact.analysis.job_ref}/{analysis_trial_name}",
            trial_candidate=_candidate(
                {**analysis_payload, "trial_name": analysis_trial_name}
            ),
            source_trial_dir=analysis_job_dir / analysis_trial_name,
        ),
    )


async def test_plan_refuses_overlapping_run_and_analyzer_trial_ids() -> None:
    """Reject a paired analyzer that reuses its source run's trial identity."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    shared_trial_id = uuid4()
    artifact = _with_source_ids(
        _canonical_artifact(task.digest),
        source_trial_id=shared_trial_id,
        source_analysis_trial_id=shared_trial_id,
    )
    inventory = DatasetRunInventory("example/benchmark", "accepted-run", (artifact,))
    session = _PlannerSession(publication, [membership], [task])

    with pytest.raises(
        CliRunImportConflict,
        match="run and analyzer source identities overlap",
    ):
        await cli_run_import.plan_cli_run_import(
            cast(AsyncSession, session), inventory, ADMIN
        )


@pytest.mark.parametrize(
    "duplicate_role",
    [pytest.param("run", id="run"), pytest.param("analysis", id="analysis")],
)
async def test_plan_refuses_duplicate_ids_within_each_trial_role(
    duplicate_role: str,
) -> None:
    """Reject repeated run or analyzer IDs before resolving canonical rows."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    first = _canonical_artifact(task.digest)
    second = _with_trial_name(_canonical_artifact(task.digest), "task-a__trial-2")
    if duplicate_role == "run":
        second = _with_source_ids(second, source_trial_id=first.source_trial_id)
    else:
        second = _with_source_ids(
            second,
            source_analysis_trial_id=first.analysis.source_analysis_trial_id,
        )
    inventory = DatasetRunInventory(
        "example/benchmark", "accepted-run", (first, second)
    )

    with pytest.raises(
        CliRunImportConflict, match="inventory contains duplicate source identities"
    ):
        await cli_run_import.plan_cli_run_import(
            cast(
                AsyncSession,
                _PlannerSession(publication, [membership], [task]),
            ),
            inventory,
            ADMIN,
        )


async def test_plan_reports_unpublished_trial_while_planning_published_run() -> None:
    """Keep a published run in the dry run and report its unpublished sibling."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    published = _canonical_artifact(task.digest)
    unpublished_digest = _digest("unpublished-task")
    unpublished = _with_trial_name(
        _canonical_artifact(unpublished_digest), "task-c__trial"
    )
    unpublished_payload = cast(dict[str, object], unpublished.trial_candidate.result)
    unpublished = replace(
        unpublished,
        task_name="example/task-c",
        source_task_id_hint="task-c",
        trial_candidate=_candidate(
            {
                **unpublished_payload,
                "task_name": "example/task-c",
                "_lock_task_digest": unpublished_digest,
            }
        ),
    )
    inventory = DatasetRunInventory(
        "example/benchmark", "accepted-run", (published, unpublished)
    )

    report = await cli_run_import.plan_cli_run_import(
        cast(
            AsyncSession,
            _PlannerSession(
                publication,
                [membership],
                [task],
                observed_task_run_count=9,
            ),
        ),
        inventory,
        ADMIN,
    )

    assert report.dry_run is True
    assert report.candidate_runs == report.candidate_analyses == 1
    assert report.would_create_runs == report.would_create_analyses == 1
    assert report.observed_task_run_count == 9
    assert len(report.skipped) == 1
    assert report.skipped[0].code == "task_not_published"
    assert report.skipped[0].artifact_ref == unpublished.trial_ref


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        pytest.param(
            "run_not_object", "selected trial payload is not an object", id="run-object"
        ),
        pytest.param(
            "run_id_mismatch",
            "source trial identity disagrees with payload",
            id="run-identity",
        ),
        pytest.param(
            "analysis_not_object",
            "selected trial payload is not an object",
            id="analysis-object",
        ),
        pytest.param(
            "analysis_id_mismatch",
            "analysis trial identity disagrees with payload",
            id="analysis-identity",
        ),
        pytest.param(
            "analysis_id_invalid",
            "analysis trial identity disagrees with payload",
            id="analysis-id-invalid",
        ),
        pytest.param(
            "analysis_target_mismatch", "analyzer target mismatch", id="analysis-target"
        ),
    ],
)
async def test_plan_refuses_malformed_or_inconsistent_run_and_analyzer_inputs(
    problem: str, message: str
) -> None:
    """Reject malformed run and analyzer identities before reporting a plan."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _canonical_artifact(task.digest)
    if problem == "run_not_object":
        artifact = replace(
            artifact,
            trial_candidate=replace(artifact.trial_candidate, result=None),
        )
    elif problem == "run_id_mismatch":
        run_payload = cast(dict[str, object], artifact.trial_candidate.result)
        artifact = replace(
            artifact,
            trial_candidate=_candidate({**run_payload, "id": str(uuid4())}),
        )
    elif problem == "analysis_not_object":
        artifact = replace(
            artifact,
            analysis=replace(
                artifact.analysis,
                trial_candidate=replace(artifact.analysis.trial_candidate, result=None),
            ),
        )
    elif problem in {"analysis_id_mismatch", "analysis_id_invalid"}:
        analysis_payload = cast(
            dict[str, object], artifact.analysis.trial_candidate.result
        )
        payload_id = "not-a-uuid" if problem == "analysis_id_invalid" else str(uuid4())
        artifact = replace(
            artifact,
            analysis=replace(
                artifact.analysis,
                trial_candidate=_candidate({**analysis_payload, "id": payload_id}),
            ),
        )
    else:
        artifact = replace(
            artifact,
            analysis=replace(
                artifact.analysis,
                target_trial_name="another-run__trial",
            ),
        )
    inventory = DatasetRunInventory("example/benchmark", "accepted-run", (artifact,))

    with pytest.raises(CliRunImportConflict, match=message):
        await cli_run_import.plan_cli_run_import(
            cast(
                AsyncSession,
                _PlannerSession(publication, [membership], [task]),
            ),
            inventory,
            ADMIN,
        )


async def test_plan_reports_pinned_empty_inventory_and_observed_count() -> None:
    """Keep an empty selected inventory tied to its pinned publication count."""
    publication, _, _, _, _ = _canonical_attribution_rows()
    inventory = DatasetRunInventory(
        "example/benchmark",
        "accepted-run",
        (),
        publication_dataset_id=publication.dataset_id,
    )

    report = await cli_run_import.plan_cli_run_import(
        cast(
            AsyncSession,
            _PlannerSession(
                publication,
                [],
                [],
                observed_task_run_count=6,
            ),
        ),
        inventory,
        ADMIN,
    )

    assert report.dry_run is True
    assert report.candidate_runs == report.candidate_analyses == 0
    assert report.would_create_runs == report.would_create_analyses == 0
    assert report.already_present == 0
    assert report.observed_task_run_count == 6
    assert report.skipped == ()


async def test_plan_reports_matching_reused_run_and_analysis_projections() -> None:
    """Report both paired projections as present when their rows match."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _canonical_artifact(task.digest)
    run_record, run_job = _planner_run_projection(artifact, task, publication)
    analysis_record, analysis_job = _planner_analysis_projection(
        artifact, task, publication
    )
    session = _PlannerSession(
        publication,
        [membership],
        [task],
        imports={
            artifact.source_trial_id: run_record,
            artifact.analysis.source_analysis_trial_id: analysis_record,
        },
        jobs={run_job.job_id: run_job, analysis_job.job_id: analysis_job},
        observed_task_run_count=12,
    )

    report = await cli_run_import.plan_cli_run_import(
        cast(AsyncSession, session),
        DatasetRunInventory("example/benchmark", "accepted-run", (artifact,)),
        ADMIN,
        evidence_policy="full",
    )

    assert report.candidate_runs == report.candidate_analyses == 1
    assert report.would_create_runs == report.would_create_analyses == 0
    assert report.already_present == 2
    assert report.observed_task_run_count == 12


async def test_plan_refuses_unknown_evidence_policy() -> None:
    """Reject evidence policy values the planner does not support."""
    with pytest.raises(CliRunImportConflict, match="unknown evidence policy"):
        await cli_run_import.plan_cli_run_import(
            cast(AsyncSession, object()),
            DatasetRunInventory("example/benchmark", "accepted-run", ()),
            ADMIN,
            evidence_policy=cast(cli_run_import.EvidencePolicy, "numeric-grading-v2"),
        )


async def test_plan_requires_a_pinned_publication_for_existing_evidence() -> None:
    """Refuse an evidence repair without an immutable publication selector."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _with_completed_grades(_canonical_artifact(task.digest))
    session = _PlannerSession(publication, [membership], [task])
    inventory = DatasetRunInventory(
        "example/benchmark",
        "accepted-run",
        (artifact,),
        existing_publication_evidence=True,
    )

    with pytest.raises(
        CliRunImportConflict,
        match="existing-publication evidence requires a pinned publication",
    ):
        await cli_run_import.plan_cli_run_import(
            cast(AsyncSession, session), inventory, ADMIN
        )


async def test_plan_refuses_name_fallback_for_existing_publication_evidence() -> None:
    """Keep evidence repair bound to the executed digest of a published member."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _with_completed_grades(_canonical_artifact(_digest("unpublished")))
    inventory = DatasetRunInventory(
        "example/benchmark",
        "accepted-run",
        (artifact,),
        publication_dataset_id=publication.dataset_id,
        existing_publication_evidence=True,
    )

    with pytest.raises(
        CliRunImportConflict, match="canonical task attribution is missing"
    ):
        await cli_run_import.plan_cli_run_import(
            cast(AsyncSession, _PlannerSession(publication, [membership], [task])),
            inventory,
            ADMIN,
        )


@pytest.mark.parametrize(
    ("policy", "metadata", "message"),
    [
        pytest.param(
            "full",
            {
                "policy": "numeric-grading-v1",
                "role": "real_agent",
                "private_snapshot_digest": _digest("private"),
                "public_snapshot_digest": _digest("public"),
            },
            "historical evidence projection policy changed",
            id="requested-policy-changed",
        ),
        pytest.param(
            "numeric-grading-v1",
            {
                "policy": "numeric-grading-v1",
                "role": "analysis",
                "private_snapshot_digest": _digest("private"),
                "public_snapshot_digest": _digest("public"),
            },
            "historical evidence projection policy changed",
            id="projection-role-changed",
        ),
        pytest.param(
            "numeric-grading-v1",
            {
                "policy": "numeric-grading-v1",
                "role": "real_agent",
                "private_storage_scope": 17,
                "private_snapshot_digest": _digest("private"),
                "public_snapshot_digest": _digest("public"),
            },
            "historical evidence storage identity is invalid",
            id="invalid-private-storage-identity",
        ),
        pytest.param(
            "numeric-grading-v1",
            {
                "policy": "numeric-grading-v1",
                "role": "real_agent",
                "public_snapshot_digest": _digest("public"),
            },
            "historical evidence projection provenance missing",
            id="missing-private-snapshot-digest",
        ),
        pytest.param(
            "numeric-grading-v1",
            {
                "policy": "numeric-grading-v1",
                "role": "real_agent",
                "private_snapshot_digest": _digest("private"),
            },
            "historical evidence projection provenance missing",
            id="missing-public-snapshot-digest",
        ),
    ],
)
async def test_plan_refuses_incompatible_existing_evidence_projection_policy(
    policy: str, metadata: dict[str, object], message: str
) -> None:
    """Reject changed policy, role, or storage provenance for an existing run."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _with_completed_grades(_canonical_artifact(task.digest))
    record, submission = _planner_run_projection(
        artifact,
        task,
        publication,
        job_config={cli_run_import.PROJECTION_KEY: metadata},
    )
    session = _PlannerSession(
        publication,
        [membership],
        [task],
        imports={artifact.source_trial_id: record},
        jobs={submission.job_id: submission},
    )

    with pytest.raises(CliRunImportConflict, match=message):
        await cli_run_import.plan_cli_run_import(
            cast(AsyncSession, session),
            DatasetRunInventory("example/benchmark", "accepted-run", (artifact,)),
            ADMIN,
            evidence_policy=cast(cli_run_import.EvidencePolicy, policy),
        )


@pytest.mark.parametrize(
    ("defect", "evidence_error"),
    [
        ("run-incomplete", "trial has no valid completion timestamp"),
        ("analysis-incomplete", "trial lacks the primary reward dimension"),
        ("analysis-outcomes", "protected analysis lacks required supported outcomes"),
    ],
    ids=["unfinished-run", "analysis-without-primary-reward", "incomplete-report"],
)
async def test_plan_refuses_invalid_protected_grading(
    defect: str, evidence_error: str
) -> None:
    """Refuse repair when either grade or the required analyzer outcomes are absent."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _with_completed_grades(_canonical_artifact(task.digest))
    if defect == "run-incomplete":
        payload = cast(dict[str, object], artifact.trial_candidate.result)
        candidate = _candidate({**payload, "finished_at": None})
        artifact = replace(artifact, trial_candidate=candidate)
    elif defect == "analysis-incomplete":
        payload = cast(dict[str, object], artifact.analysis.trial_candidate.result)
        candidate = _candidate(
            {**payload, "verifier_result": {"rewards": {"consistency": 1.0}}}
        )
        artifact = replace(
            artifact, analysis=replace(artifact.analysis, trial_candidate=candidate)
        )
    else:
        artifact = replace(
            artifact,
            analysis=replace(
                artifact.analysis,
                report={"checks": {"reward_hacking": {"outcome": "pass"}}},
            ),
        )

    inventory = DatasetRunInventory(
        "example/benchmark",
        "accepted-run",
        (artifact,),
        publication_dataset_id=publication.dataset_id,
        existing_publication_evidence=True,
    )

    with pytest.raises(
        CliRunImportConflict, match="protected evidence grading is invalid"
    ) as refused:
        await cli_run_import.plan_cli_run_import(
            cast(AsyncSession, _PlannerSession(publication, [membership], [task])),
            inventory,
            ADMIN,
        )

    assert isinstance(refused.value.__cause__, ValueError)
    assert str(refused.value.__cause__) == evidence_error


@pytest.mark.parametrize("role", ["run", "analysis"])
async def test_plan_refuses_rewardless_timeout_for_numeric_projection(
    role: str,
) -> None:
    """Require original grader numbers even when ordinary grading supplies a zero."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _with_completed_grades(_canonical_artifact(task.digest))
    candidate = (
        artifact.trial_candidate if role == "run" else artifact.analysis.trial_candidate
    )
    payload = cast(dict[str, object], candidate.result)
    timeout = _candidate(
        {
            **payload,
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": None,
            "verifier": {
                "started_at": "2026-08-25T22:00:00Z",
                "finished_at": "2026-08-25T22:01:00Z",
            },
        }
    )
    if role == "run":
        artifact = replace(artifact, trial_candidate=timeout)
    else:
        artifact = replace(
            artifact, analysis=replace(artifact.analysis, trial_candidate=timeout)
        )
    inventory = DatasetRunInventory("example/benchmark", "accepted-run", (artifact,))

    with pytest.raises(
        CliRunImportConflict, match="protected evidence grading is invalid"
    ) as refused:
        await cli_run_import.plan_cli_run_import(
            cast(AsyncSession, _PlannerSession(publication, [membership], [task])),
            inventory,
            ADMIN,
            evidence_policy="numeric-grading-v1",
        )

    assert isinstance(refused.value.__cause__, ValueError)
    assert str(refused.value.__cause__) == "protected evidence has no numeric grading"


async def test_plan_accepts_matching_numeric_projection_with_completed_evidence() -> (
    None
):
    """Report a numeric projection when its role and completed evidence agree."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _with_completed_grades(_canonical_artifact(task.digest))
    metadata = {
        "policy": "numeric-grading-v1",
        "role": "real_agent",
        "private_snapshot_digest": _digest("private"),
        "public_snapshot_digest": _digest("public"),
    }
    record, submission = _planner_run_projection(
        artifact,
        task,
        publication,
        job_config={cli_run_import.PROJECTION_KEY: metadata},
    )

    report = await cli_run_import.plan_cli_run_import(
        cast(
            AsyncSession,
            _PlannerSession(
                publication,
                [membership],
                [task],
                imports={artifact.source_trial_id: record},
                jobs={submission.job_id: submission},
                observed_task_run_count=4,
            ),
        ),
        DatasetRunInventory("example/benchmark", "accepted-run", (artifact,)),
        ADMIN,
        evidence_policy="numeric-grading-v1",
    )

    assert report.already_present == 1
    assert report.would_create_runs == 0
    assert report.would_create_analyses == 1
    assert report.observed_task_run_count == 4
