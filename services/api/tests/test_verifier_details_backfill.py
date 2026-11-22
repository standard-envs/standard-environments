"""451: trials ingested before grade_details.json was read get their criteria."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Task,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services import verifier_details_backfill as backfill_module
from ge_api.services.run_outputs import JobOutputReference, StoredTree
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    RunCredentialsUnmaskable,
)
from ge_api.services.verifier_details_backfill import backfill_verifier_details
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import Scrubber

VERIFIER = "ver_76649e1997c84be4859591a617c9627d"
BUNDLE = "sha256-" + "c" * 64
#: A provider key with no prefix that any credential shape pattern matches.
OPAQUE_KEY = "opaque-provider-key-0123456789abcdef"


def _write_tree(root: Path, job_id: UUID) -> Path:
    """The grader tree of job 55380b97 (apex-agents-v1.1-grader:0.1.0)."""
    trial_dir = root / "jobs" / str(job_id) / "widget__abc1234"
    (trial_dir / "verifier").mkdir(parents=True)
    (trial_dir / "config.json").write_text(
        json.dumps({"task": {"path": f"/work/bundles/{BUNDLE}"}})
    )
    (trial_dir / "verifier" / "grade_details.json").write_text(
        json.dumps(
            {
                "grading_run_status": "completed",
                "verifier_results": [
                    {
                        "verifier_id": VERIFIER,
                        "verifier_version": 1,
                        "score": 0.0,
                        "verifier_result_values": {
                            "judge_grade": "fail",
                            "grade_rationale": "## Evidence\nA different figure.",
                        },
                        "status": "ok",
                        "message": "",
                    }
                ],
                "scoring_results": {"final_score": 0.0},
            }
        )
    )
    tests = root / "bundles" / BUNDLE / "tests"
    tests.mkdir(parents=True)
    (tests / "grading_config.json").write_text(
        json.dumps(
            {
                "verifiers": [
                    {
                        "verifier_id": VERIFIER,
                        "verifier_values": {"criteria": "States the impact is $7.1M"},
                    }
                ]
            }
        )
    )
    return trial_dir


async def _stored_trial(
    session,
    *,
    authority: str | None = "batch_attested",
    reason: str | None = None,
    config: dict | None = None,
) -> Trial:
    """A stored trial; *reason* and *config* shape it as a regrade's ingest wrote it."""
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            harbor_job_config=config or {},
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="widget__abc1234",
        task_name="apex-agents-v1.1/world-134-nancy-task-02-3f38c565",
        agent_name="claude-code",
        submitted_by="dev-admin",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={
            "verifier_result": {"rewards": {"reward": 0.0, VERIFIER: 0.0}},
            **({"_ge_evidence_authority": authority} if authority else {}),
            **({"_ge_evidence_reason": reason} if reason else {}),
        },
    )
    session.add(trial)
    await session.flush()
    session.add_all(
        TrialReward(trial_id=trial.trial_id, dimension=name, value=0.0)
        for name in ("reward", VERIFIER)
    )
    await session.flush()
    return trial


def _resolver(tmp_path: Path, trial: Trial, *, stored: bool = False):
    """The trial's grader tree on this host, or (*stored*) shipped to a bucket and
    read from its manifest, as the API reads a lane's phase tree."""
    trial_dir = _write_tree(tmp_path, trial.job_id)

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """The trial's artifacts, stored or on this host."""
        assert trial_id == trial.trial_id
        if not stored:
            return ResolvedTrialArtifacts(
                trial_id=trial_id,
                trial_dir=trial_dir,
                job_dir=tmp_path,
                agent_name="claude-code",
            )
        bucket = LocalFileStorage(tmp_path.parent / f"{tmp_path.name}-bucket")
        shipped = await bucket.put_dir_layered(tmp_path / "jobs")
        entries = decode_layer_manifest(
            await read_layer_manifest(bucket, shipped.digest)
        )
        return ResolvedTrialArtifacts(
            trial_id=trial_id,
            trial_dir=PurePosixPath(
                trial_dir.relative_to(tmp_path / "jobs").as_posix()
            ),
            job_dir=PurePosixPath("."),
            agent_name="claude-code",
            tree=StoredTree(bucket, {entry.path: entry for entry in entries}),
            reference=JobOutputReference(None, bucket, shipped.digest),
        )

    return resolve


async def _criteria(session, trial: Trial) -> list[TrialCriterionResult]:
    return list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )


@pytest.fixture
def attested(monkeypatch) -> dict[str, bool]:
    """Re-attesting a tree on this host has its own suite; here it is a switch the
    test controls. A stored tree keeps the real rule (bound by its digest)."""
    state = {"ok": True}
    real = backfill_module.retained_evidence_validator
    monkeypatch.setattr(
        backfill_module,
        "retained_evidence_validator",
        lambda trial, job, resolved, **kwargs: (
            real(trial, job, resolved, **kwargs)
            if resolved.tree is not None
            else lambda: state["ok"]
        ),
    )
    return state


async def test_a_stored_trial_gets_the_criteria_its_retained_files_hold(
    session, users, tmp_path, attested
) -> None:
    trial = await _stored_trial(session)

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    [row] = await _criteria(session, trial)
    assert (row.dimension, row.criterion_id) == ("reward", VERIFIER)
    assert row.description == "States the impact is $7.1M"
    assert row.reasoning == "## Evidence\nA different figure."
    # A second pass finds nothing left to do.
    again = await backfill_verifier_details(
        session,
        _resolver(tmp_path / "again", trial),
        task_bundle_root=None,
        job_id=trial.job_id,
    )
    assert again.considered == 0


async def test_a_rescored_agent_exit_gets_back_the_criteria_ingest_deleted(
    session, users, tmp_path, attested
) -> None:
    """Ingest failed this apex attempt on the agent's non-zero exit and deleted its
    criteria; once rescored, the listed trial reads them back and a sibling is left."""
    from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes
    from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY

    trial = await _stored_trial(session)
    trial.finished_at = datetime(2026, 11, 2, 14, 35, tzinfo=UTC)
    trial.harbor_payload = {
        **trial.harbor_payload,
        "finished_at": trial.finished_at.isoformat(),
        "exception_info": None,
        "verifier": {"started_at": "2026-11-02T14:30:00Z"},
        "agent_execution": {"started_at": "2026-11-02T14:05:00Z"},
        "agent_result": {"n_input_tokens": 52_000, "n_output_tokens": 1291},
        ATTEMPT_OUTCOME_KEY: "failed",
        ATTEMPT_FAILURE_KEY: {
            "code": "agent_environment_error",
            "phase": "agent",
            "message": "AgentSafetyRefusalError: Agent command failed (exit 1)",
        },
    }
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(
            value=None,
            status="errored",
            error="agent_environment_error",
            kind="agent_failed",
        )
    )
    sibling = Trial(
        trial_id=uuid4(),
        job_id=trial.job_id,
        trial_name="widget__def5678",
        task_name=trial.task_name,
        agent_name="claude-code",
        submitted_by="dev-admin",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={
            "verifier_result": {"rewards": {"reward": 0.0, VERIFIER: 0.0}},
            "_ge_evidence_authority": "batch_attested",
        },
    )
    session.add(sibling)
    await session.flush()

    rescored = await backfill_attempt_outcomes(
        session, job_id=trial.job_id, include_graded_timeouts=True
    )
    assert rescored.rescored_agent_exit_trial_ids == [trial.trial_id]
    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=tmp_path / "bundles",
        trial_ids=rescored.rescored_agent_exit_trial_ids,
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    [row] = await _criteria(session, trial)
    assert (row.dimension, row.criterion_id) == ("reward", VERIFIER)
    assert await _criteria(session, sibling) == []


async def test_files_that_no_longer_attest_are_not_read_into_the_record(
    session, users, tmp_path, attested
) -> None:
    trial = await _stored_trial(session)
    attested["ok"] = False

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
    )

    assert report.skipped_trial_ids == [trial.trial_id]
    assert await _criteria(session, trial) == []


async def test_a_dry_run_names_the_trial_and_writes_nothing(
    session, users, tmp_path, attested
) -> None:
    trial = await _stored_trial(session)

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=None,
        job_id=trial.job_id,
        dry_run=True,
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    assert await _criteria(session, trial) == []


async def test_an_unattested_trial_is_never_considered(
    session, users, tmp_path, attested
) -> None:
    trial = await _stored_trial(session, authority=None)

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=None,
        job_id=trial.job_id,
    )

    assert report.considered == 0


#: A regrade-only job's config as `_submit_grading_only` admits it (job 6337fb22).
_REGRADE_CONFIG = {
    "source_jobs": [
        {"action": "regrade", "type": "cas", "path": "cas:sha256:ab:job", "trial": "t"}
    ]
}


async def test_a_scored_regrade_gets_the_criteria_its_stored_tree_holds(
    session, users, tmp_path, attested
) -> None:
    """Past regrades were stamped `batch_phase_not_succeeded` with no criteria."""
    trial = await _stored_trial(
        session,
        authority="invalid",
        reason="batch_phase_not_succeeded",
        config=_REGRADE_CONFIG,
    )

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial, stored=True),
        task_bundle_root=None,
        job_id=trial.job_id,
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    assert await _criteria(session, trial)


async def test_a_regrade_with_an_empty_result_is_not_backfilled(
    session, users, tmp_path, attested
) -> None:
    """Review, PR 1299: the backfill kept its own truthy check of a scored result."""
    trial = await _stored_trial(
        session,
        authority="invalid",
        reason="batch_phase_not_succeeded",
        config=_REGRADE_CONFIG,
    )
    trial.harbor_payload = {**trial.harbor_payload, "verifier_result": {"rewards": {}}}
    await session.flush()

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial, stored=True),
        task_bundle_root=None,
        job_id=trial.job_id,
    )

    assert report.backfilled_trial_ids == []
    assert not await _criteria(session, trial)


async def test_a_failed_phase_outside_a_regrade_is_never_read(
    session, users, tmp_path, attested
) -> None:
    """The same stamp on an ordinary job means a phase failed: its files stay out."""
    trial = await _stored_trial(
        session, authority="invalid", reason="batch_phase_not_succeeded"
    )

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial, stored=True),
        task_bundle_root=None,
        job_id=trial.job_id,
    )

    assert report.backfilled_trial_ids == []
    assert await _criteria(session, trial) == []


async def test_a_bucket_slice_is_trusted_by_its_digest_not_by_the_worker_layout(
    session, users, tmp_path, attested
) -> None:
    """Production: the API holds one phase tree, with no batch handle to inspect."""
    trial = await _stored_trial(session)
    attested["ok"] = False

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial, stored=True),
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    assert len(await _criteria(session, trial)) == 1


async def test_a_host_attested_stored_tree_is_trusted_by_its_digest(
    session, users, tmp_path, attested
) -> None:
    """A finished host-attested run whose stored files match the digest ingest
    recorded is the run that was attested, so its criteria are backfilled."""
    trial = await _stored_trial(session, authority="host_attested")
    attested["ok"] = False

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial, stored=True),
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    assert len(await _criteria(session, trial)) == 1


async def test_a_protected_projection_never_backfills_from_its_private_original(
    session, users, tmp_path, attested
) -> None:
    """Review (#654): a numeric-grading-v1 import resolves to its private original,
    so its judge reasoning must never reach the public criterion rows."""
    from ge_api.services.cli_evidence_policy import PROJECTION_KEY

    trial = await _stored_trial(session, authority="host_attested")
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    job.harbor_job_config = {
        PROJECTION_KEY: {
            "policy": "numeric-grading-v1",
            "role": "real_agent",
            "private_snapshot_digest": "sha256:" + "a" * 64,
            "private_storage_scope": "local:private",
            "public_snapshot_digest": "sha256:" + "b" * 64,
        }
    }
    await session.flush()

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial, stored=True),
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
    )

    assert report.skipped_trial_ids == [trial.trial_id]
    assert await _criteria(session, trial) == []


def _resolve_each(
    tmp_path: Path, trials: list[Trial], *, broken: set[UUID] = frozenset()
):
    """One grader tree per trial; a *broken* trial raises while being resolved."""
    dirs = {
        trial.trial_id: _write_tree(tmp_path / str(index), trial.job_id)
        for index, trial in enumerate(trials)
    }

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        if trial_id in broken:
            raise OSError("bucket read failed")
        return ResolvedTrialArtifacts(
            trial_id=trial_id,
            trial_dir=dirs[trial_id],
            job_dir=tmp_path,
            agent_name="claude-code",
        )

    return resolve


async def test_a_dry_run_counts_only_what_a_real_run_would_store(
    session, users, tmp_path, attested
) -> None:
    """ce-code-review #2 / PR 445 T11: details that bind to no stored reward."""
    trial = await _stored_trial(session)
    await session.execute(
        sa.delete(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )

    for dry_run in (True, False):
        report = await backfill_verifier_details(
            session,
            _resolver(tmp_path / str(dry_run), trial),
            task_bundle_root=None,
            job_id=trial.job_id,
            dry_run=dry_run,
        )
        assert report.backfilled_trial_ids == [], dry_run
        assert report.skipped_trial_ids == [trial.trial_id], dry_run


async def test_one_failing_trial_neither_stops_the_run_nor_undoes_the_others(
    session, users, tmp_path, attested
) -> None:
    """ce-code-review #10 and #11."""
    trials = sorted(
        [await _stored_trial(session) for _ in range(3)], key=lambda t: t.trial_id
    )
    ids = [trial.trial_id for trial in trials]

    report = await backfill_verifier_details(
        session,
        _resolve_each(tmp_path, trials, broken={ids[1]}),
        task_bundle_root=None,
    )

    assert report.failed_trial_ids == [ids[1]]
    assert set(report.backfilled_trial_ids) >= {ids[0], ids[2]}
    for trial_id in (ids[0], ids[2]):
        stored = await session.scalar(
            sa.select(sa.func.count()).where(TrialCriterionResult.trial_id == trial_id)
        )
        assert stored == 1


async def test_a_limited_page_names_where_the_next_one_starts(
    session, users, tmp_path, attested
) -> None:
    """PR 445 T4/T9: skipped trials must not pin every later page to the same rows."""
    trials = sorted(
        [await _stored_trial(session) for _ in range(3)], key=lambda t: t.trial_id
    )
    attested["ok"] = False  # every trial is skipped, so none leaves the candidate set
    resolve = _resolve_each(tmp_path, trials)
    job_ids = {trial.job_id for trial in trials}

    seen: list[UUID] = []
    after = None
    for _ in range(4):
        report = await backfill_verifier_details(
            session, resolve, task_bundle_root=None, limit=1, after=after
        )
        mine = [
            t for t in report.skipped_trial_ids if t in {x.trial_id for x in trials}
        ]
        seen.extend(mine)
        after = report.last_trial_id
        if report.page_exhausted:
            break
    assert job_ids and sorted(seen) == [trial.trial_id for trial in trials]


async def test_a_rollback_that_itself_fails_stops_the_run_where_it_can_resume(
    session, users, tmp_path, attested, monkeypatch
) -> None:
    """Headless review #8, PR 445 N4: a dead session must not fail every later trial."""
    trials = sorted(
        [await _stored_trial(session) for _ in range(2)], key=lambda t: t.trial_id
    )
    trial_id, later = trials[0].trial_id, trials[1].trial_id

    async def broken_rollback() -> None:
        raise ConnectionError("connection is closed")

    monkeypatch.setattr(session, "rollback", broken_rollback)

    report = await backfill_verifier_details(
        session,
        _resolve_each(tmp_path, trials, broken={trial_id}),
        task_bundle_root=None,
        after=None,
    )

    assert trial_id in report.failed_trial_ids
    assert later not in report.failed_trial_ids + report.backfilled_trial_ids
    assert report.last_trial_id == trial_id and report.page_exhausted is False


@pytest.mark.parametrize("migrated", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_backfill_hydrates_immutable_rubric_and_repairs_missing_text(
    session, users, tmp_path, attested, migrated, stored
):
    """Companion text comes from CAS even after the local task directory is gone."""
    import shutil

    trial = await _stored_trial(session)
    resolve = _resolver(tmp_path, trial, stored=stored)
    storage = LocalFileStorage(tmp_path / "cas")
    bundle = await storage.put_dir_layered(tmp_path / "bundles" / BUNDLE)
    task = Task(
        org="acme",
        name="immutable-rubric",
        version=1,
        digest=bundle.digest,
        archive_digest=bundle.digest,
        contributor_id="dev-admin",
        title="Immutable rubric",
        domain="office",
        difficulty="medium",
    )
    session.add(task)
    await session.flush()
    trial.task_id = task.task_id
    submission = await session.get(JobSubmission, trial.job_id)
    recorded_digest = "sha256:" + "d" * 64 if migrated else bundle.digest
    submission.harbor_job_config = {"tasks": [{"path": f"cas:{recorded_digest}"}]}
    trial_dir = tmp_path / "jobs" / str(trial.job_id) / "widget__abc1234"
    (trial_dir / "config.json").write_text(
        json.dumps({"task": {"path": f"cas:{recorded_digest}"}})
    )
    shutil.rmtree(tmp_path / "bundles")
    await session.flush()
    report = await backfill_verifier_details(
        session,
        resolve,
        task_bundle_root=None,
        task_storage=storage,
        job_id=trial.job_id,
    )
    assert report.backfilled_trial_ids == [trial.trial_id]
    (row,) = await _criteria(session, trial)
    assert row.description == "States the impact is $7.1M"
    assert row.reasoning == "## Evidence\nA different figure."
    row.description = None
    await session.commit()
    repaired = await backfill_verifier_details(
        session,
        resolve,
        task_bundle_root=None,
        task_storage=storage,
        job_id=trial.job_id,
    )
    assert repaired.backfilled_trial_ids == [trial.trial_id]
    (row,) = await _criteria(session, trial)
    assert row.description == "States the impact is $7.1M"
    assert row.score == 0.0
    again = await backfill_verifier_details(
        session,
        resolve,
        task_bundle_root=None,
        task_storage=storage,
        job_id=trial.job_id,
    )
    assert again.backfilled_trial_ids == []


async def test_programmatic_null_reasoning_does_not_reopen_recovery(
    session, users, tmp_path, attested
):
    """Programmatic checks with complete wording require no judge explanation."""
    trial = await _stored_trial(session)
    resolve = _resolver(tmp_path, trial)
    await backfill_verifier_details(
        session, resolve, task_bundle_root=tmp_path / "bundles"
    )
    (row,) = await _criteria(session, trial)
    row.kind, row.reasoning = "programmatic", None
    await session.commit()

    async def forbidden(trial_id):
        """A complete programmatic row must not trigger artifact I/O."""
        raise AssertionError("unnecessary retained read")

    report = await backfill_verifier_details(
        session, forbidden, task_bundle_root=None, job_id=trial.job_id
    )
    assert report.considered == 0


@pytest.mark.parametrize("dry_run,mismatch", [(True, False), (False, True)])
async def test_partial_repair_preserves_dry_run_and_mismatched_scores(
    session, users, tmp_path, attested, dry_run, mismatch
):
    """Text repair cannot mutate a dry run or overwrite a different indexed score."""
    trial = await _stored_trial(session)
    resolve = _resolver(tmp_path, trial)
    await backfill_verifier_details(
        session, resolve, task_bundle_root=tmp_path / "bundles"
    )
    (row,) = await _criteria(session, trial)
    row.description = None
    if mismatch:
        row.score = 0.5
    await session.commit()
    await backfill_verifier_details(
        session,
        resolve,
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
        dry_run=dry_run,
    )
    await session.refresh(row)
    assert row.description is None
    assert row.score == (0.5 if mismatch else 0.0)


_ARG_LIMIT = "LLM grading failed: [Errno 7] Argument list too long: 'claude'"


def _crash_retained_grade(
    tmp_path: Path, trial: Trial, message: str = _ARG_LIMIT
) -> None:
    """Rewrite the retained grade as trial 0018d0bb's crashed grader left it (1545)."""
    path = (
        tmp_path / "jobs" / str(trial.job_id) / "widget__abc1234" / "verifier"
    ) / "grade_details.json"
    document = json.loads(path.read_text())
    [result] = document["verifier_results"]
    result.update(
        verifier_result_values={"verifier_crashed": True},
        status="error",
        message=message,
    )
    document["grading_run_status"] = "error"
    path.write_text(json.dumps(document))


async def _stored_crash_row(session, trial: Trial) -> None:
    """The errored criterion row ingest stored for a crashed check under a 0.0."""
    session.add(
        TrialCriterionResult(
            trial_id=trial.trial_id,
            dimension="reward",
            criterion_id=VERIFIER,
            status="errored",
            error=_ARG_LIMIT,
        )
    )
    await session.flush()


@pytest.mark.parametrize("stored", [False, True])
async def test_a_stored_crashed_grade_becomes_a_failed_attempt(
    session, users, tmp_path, attested, stored
) -> None:
    """1545: 84 stored trials hold a crashed grader's 0.0 as a score. Red before: no
    such pass; the retained files, not the row, decide, so a dry run changes nothing."""
    from ge_api.services.verifier_details_backfill import backfill_grader_refusals
    from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY

    trial = await _stored_trial(session)
    await _stored_crash_row(session, trial)
    resolve = _resolver(tmp_path, trial, stored=stored)
    _crash_retained_grade(tmp_path, trial)

    preview = await backfill_grader_refusals(
        session, resolve, task_bundle_root=None, job_id=trial.job_id, dry_run=True
    )
    assert list(preview.refused) == [trial.trial_id]
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload

    applied = await backfill_grader_refusals(
        session, resolve, task_bundle_root=None, job_id=trial.job_id
    )

    assert list(applied.refused) == [trial.trial_id]
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY] == {
        "phase": "verifier",
        "code": "verifier_not_scored",
        "message": f"1 of 1 checks errored: {_ARG_LIMIT}",
        "retryable": True,
    }
    rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
    )
    assert {(row.status, row.value, row.kind) for row in rewards} == {
        ("errored", None, "agent_failed")
    }
    assert await _criteria(session, trial) == []
    again = await backfill_grader_refusals(
        session, resolve, task_bundle_root=None, job_id=trial.job_id
    )
    assert again.refused == {}


async def test_an_errored_row_whose_retained_grade_completed_keeps_its_score(
    session, users, tmp_path, attested
) -> None:
    """An errored criterion only picks the candidate: a grader whose own run completed
    keeps its score, as RewardKit's timed-out judge does at ingest."""
    from ge_api.services.verifier_details_backfill import backfill_grader_refusals
    from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY

    trial = await _stored_trial(session)
    await _stored_crash_row(session, trial)

    report = await backfill_grader_refusals(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=None,
        job_id=trial.job_id,
    )

    assert report.refused == {}
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert len(await _criteria(session, trial)) == 1


async def test_a_backfilled_refusal_stores_the_message_scrubbed(
    session, users, tmp_path, attested
) -> None:
    """Review (1545): ingest scrubs a failure message, and the backfill reads raw
    grader files. Red before: the key was stored in the failure message verbatim."""
    from ge_api.services.verifier_details_backfill import backfill_grader_refusals
    from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY

    key = "sk-ant-api03-" + "A" * 90
    trial = await _stored_trial(session)
    await _stored_crash_row(session, trial)
    resolve = _resolver(tmp_path, trial)
    _crash_retained_grade(tmp_path, trial, f"judge refused: Bearer {key} rejected")

    await backfill_grader_refusals(
        session, resolve, task_bundle_root=None, job_id=trial.job_id
    )

    message = trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"]
    assert key not in message
    assert message == (
        "1 of 1 checks errored: judge refused: Bearer "
        "[redacted:anthropic-api-key] rejected"
    )


async def test_an_outcome_set_during_the_tree_read_is_kept(
    session, users, tmp_path, attested, monkeypatch
) -> None:
    """Review (1545): the trial is re-read under a lock before the write. Red before:
    an outcome stored while the grader files were read was overwritten."""
    from ge_api.services import verifier_details_backfill as backfill
    from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY

    trial = await _stored_trial(session)
    await _stored_crash_row(session, trial)
    resolve = _resolver(tmp_path, trial)
    _crash_retained_grade(tmp_path, trial)
    concurrent = {"phase": "agent", "code": "agent_error", "message": None}
    read = backfill._attested_details

    async def read_then_ingest(*args, **kwargs):
        """Another writer fails the attempt while this pass reads its files."""
        details = await read(*args, **kwargs)
        await session.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial.trial_id)
            .values(
                harbor_payload={
                    **trial.harbor_payload,
                    ATTEMPT_OUTCOME_KEY: "failed",
                    ATTEMPT_FAILURE_KEY: concurrent,
                }
            )
            .execution_options(synchronize_session=False)
        )
        return details

    monkeypatch.setattr(backfill, "_attested_details", read_then_ingest)

    report = await backfill.backfill_grader_refusals(
        session, resolve, task_bundle_root=None, job_id=trial.job_id
    )

    assert report.refused == {}
    await session.refresh(trial)
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY] == concurrent


async def _committed_refusals(isolated_engine, tmp_path: Path, count: int):
    """*count* crashed grades committed in their own database, in trial id order, each
    with its own retained tree; real commits, so a second transaction sees them."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.session import SESSION_AUTOFLUSH
    from ge_api.db.tables import User
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    async with factory() as seed:
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await seed.flush()
        trials = sorted(
            [await _stored_trial(seed) for _ in range(count)],
            key=lambda trial: trial.trial_id,
        )
        for trial in trials:
            await _stored_crash_row(seed, trial)
        await seed.commit()
    readers = {}
    for index, trial in enumerate(trials):
        readers[trial.trial_id] = _resolver(tmp_path / str(index), trial)
        _crash_retained_grade(tmp_path / str(index), trial)
    return factory, trials, readers


@pytest.mark.parametrize("dry_run", [False, True])
async def test_each_refusal_commits_before_the_next_tree_read(
    isolated_engine, tmp_path, attested, dry_run
) -> None:
    """Review (PR 1846): each candidate commits alone, so its lock is free during the
    next tree read and a later error does not undo it. Red before: one transaction."""
    from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY

    factory, (first, second), readers = await _committed_refusals(
        isolated_engine, tmp_path, 2
    )
    probes: list[str] = []

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """Read the first tree; at the second, take the first row, then fail."""
        if trial_id == first.trial_id:
            return await readers[trial_id](trial_id)
        async with factory() as other, other.begin():
            await other.execute(
                sa.select(Trial.trial_id)
                .where(Trial.trial_id == first.trial_id)
                .with_for_update(key_share=True, nowait=True)
            )
        probes.append("free")
        raise OSError("bucket unreachable")

    async with factory() as session:
        report = await backfill_module.backfill_grader_refusals(
            session, resolve, task_bundle_root=None, dry_run=dry_run
        )

    assert probes == ["free"]
    assert list(report.refused) == [first.trial_id]
    assert report.failed_trial_ids == [second.trial_id]
    async with factory() as check:
        payload = await check.scalar(
            sa.select(Trial.harbor_payload).where(Trial.trial_id == first.trial_id)
        )
    assert (ATTEMPT_OUTCOME_KEY in payload) is not dry_run


async def test_a_writer_after_the_locked_reread_waits_for_the_refusal(
    isolated_engine, tmp_path, attested, monkeypatch
) -> None:
    """Review (PR 1846): a second transaction cannot write the trial between the locked
    re-read and its commit. Red without `with_for_update`: its update was lost."""
    from sqlalchemy.exc import DBAPIError

    from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY

    factory, [trial], readers = await _committed_refusals(isolated_engine, tmp_path, 1)
    real = backfill_module.fail_stored_attempt
    raced: list[str] = []

    async def racing(session, locked, failure, **collectors):
        """Ingest tries to fail the attempt once the refusal pass has re-read it."""
        async with factory() as other:
            try:
                await other.execute(
                    sa.select(Trial.trial_id)
                    .where(Trial.trial_id == trial.trial_id)
                    .with_for_update(key_share=True, nowait=True)
                )
            except DBAPIError:
                raced.append("waited")
            else:
                await other.execute(
                    sa.update(Trial)
                    .where(Trial.trial_id == trial.trial_id)
                    .values(
                        harbor_payload=Trial.harbor_payload.op("||")(
                            {ATTEMPT_OUTCOME_KEY: "failed"}
                        )
                    )
                )
                await other.commit()
                raced.append("wrote")
        return await real(session, locked, failure, **collectors)

    monkeypatch.setattr(backfill_module, "fail_stored_attempt", racing)

    async with factory() as session:
        report = await backfill_module.backfill_grader_refusals(
            session, readers[trial.trial_id], task_bundle_root=None
        )

    assert raced == ["waited"]
    assert list(report.refused) == [trial.trial_id]
    async with factory() as check:
        payload = await check.scalar(
            sa.select(Trial.harbor_payload).where(Trial.trial_id == trial.trial_id)
        )
    assert payload[ATTEMPT_FAILURE_KEY]["code"] == "verifier_not_scored"


async def test_a_refusal_whose_write_fails_is_counted_only_as_failed(
    session, users, tmp_path, attested, monkeypatch
) -> None:
    """Review (PR 1846): a refusal rolled back by an error is not reported as made.
    Red before: the trial was in both `refused` and `failed_trial_ids`."""
    trial = await _stored_trial(session)
    await _stored_crash_row(session, trial)
    resolve = _resolver(tmp_path, trial)
    _crash_retained_grade(tmp_path, trial)

    async def broken(*args, **kwargs):
        """The write fails after the locked re-read."""
        raise RuntimeError("connection lost")

    monkeypatch.setattr(backfill_module, "fail_stored_attempt", broken)

    report = await backfill_module.backfill_grader_refusals(
        session, resolve, task_bundle_root=None, job_id=trial.job_id
    )

    assert report.refused == {}
    assert report.failed_trial_ids == [trial.trial_id]


async def test_a_candidate_whose_grader_files_are_gone_is_named_as_failed(
    session, users, tmp_path, attested
) -> None:
    """Review (PR 1846): unread files may hide a refusal, so the CLI must stop. Red
    before: the trial was neither refused nor failed, and the next passes ran."""
    trial = await _stored_trial(session)
    await _stored_crash_row(session, trial)

    async def gone(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """No retained tree is left for the trial."""
        return None

    report = await backfill_module.backfill_grader_refusals(
        session, gone, task_bundle_root=None, job_id=trial.job_id
    )

    assert report.refused == {}
    assert report.failed_trial_ids == [trial.trial_id]


async def test_an_unattested_candidate_is_skipped_not_named_as_failed(
    session, users, tmp_path, attested
) -> None:
    """Review (PR 1846): an unattested trial's files are never read, so a rerun cannot
    clear it. Red before: it was named as failed on every run, blocking later passes."""
    trial = await _stored_trial(session, authority="legacy_unverified")
    await _stored_crash_row(session, trial)
    resolve = _resolver(tmp_path, trial)
    _crash_retained_grade(tmp_path, trial)

    report = await backfill_module.backfill_grader_refusals(
        session, resolve, task_bundle_root=None, job_id=trial.job_id
    )

    assert report.refused == {}
    assert report.failed_trial_ids == []


async def test_the_preview_locks_a_refused_trials_job_before_the_trial(
    isolated_engine, tmp_path
) -> None:
    """Review (PR 1846): ingest locks a job, then its trial, so the preview takes them
    in that order. Red before: the job was free while the preview held the trial."""
    from sqlalchemy.exc import DBAPIError

    from ge_core.harbor.attempt_outcome import AttemptFailure

    factory, [trial], _ = await _committed_refusals(isolated_engine, tmp_path, 1)
    failure = AttemptFailure("verifier", "verifier_not_scored", "crashed", True)
    probes: list[str] = []

    async with (
        factory() as session,
        backfill_module.preview_grader_refusals(session, {trial.trial_id: failure}),
        factory() as ingest,
    ):
        try:
            await ingest.execute(
                sa.select(JobSubmission.job_id)
                .where(JobSubmission.job_id == trial.job_id)
                .with_for_update(key_share=True, nowait=True)
            )
        except DBAPIError:
            probes.append("held")
        else:
            probes.append("free")

    assert probes == ["held"]


async def test_a_dry_run_prints_what_the_applied_run_then_does(
    session, users, tmp_path, attested, monkeypatch, capsys
) -> None:
    """Review (PR 1846): a refused graded timeout leaves its job failed in both runs.
    Red before: the dry run, with no refusal written, printed repaired_jobs=1."""
    import contextlib
    from argparse import Namespace
    from types import SimpleNamespace

    from test_attempt_outcome_backfill import _trial

    from ge_api import cli
    from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY

    job_id = uuid4()
    finished = datetime(2026, 10, 7, tzinfo=UTC)
    session.add(
        JobSubmission(
            job_id=job_id,
            kind="harbor_run",
            status="failed",
            terminal_status="failed",
            submitted_by="dev-admin",
            harbor_job_config={},
            finished_at=finished,
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1, n_errored_trials=1))
    await session.flush()
    trial = _trial(
        412,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "batch_attested",
        },
    )
    trial.job_id, trial.finished_at = job_id, finished
    trial.exception_type = "AgentTimeoutError"
    session.add(trial)
    await session.flush()
    session.add(TrialReward(trial_id=trial.trial_id, dimension="reward", value=0.0))
    await session.flush()
    await _stored_crash_row(session, trial)
    resolve = _resolver(tmp_path, trial)
    _crash_retained_grade(tmp_path, trial)
    trial_id = trial.trial_id  # the preview's rollback expires the loaded row

    @contextlib.asynccontextmanager
    async def session_scope():
        """The test's own session; each commit is a savepoint inside it."""
        yield session

    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "_admin_trial_resolver", lambda _name, **_kw: resolve)
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: None)
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: None)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))
    printed = []
    for dry_run in (True, False):
        args = Namespace(
            limit=None,
            job_id=job_id,
            dry_run=dry_run,
            after=None,
            include_score_reasons=False,
            include_graded_timeouts=True,
            include_grader_refusals=True,
            include_soft_refusals=False,
            include_stored_failures=False,
        )
        assert await cli._run_attempt_outcome_backfill(args) == 0
        printed.append(capsys.readouterr().out)
        payload = await session.scalar(
            sa.select(Trial.harbor_payload).where(Trial.trial_id == trial_id)
        )
        assert (ATTEMPT_OUTCOME_KEY in payload) is not dry_run

    preview, applied = printed
    assert preview.replace("would reclassify", "reclassified") == applied
    assert "repaired_jobs=0" in applied
    status = await session.scalar(
        sa.select(JobSubmission.status).where(JobSubmission.job_id == job_id)
    )
    assert status == RunStatus.FAILED


def _opaque_rationale(tmp_path: Path, trial: Trial) -> None:
    """Make the judge's written rationale quote a key no credential shape matches."""
    details = (
        tmp_path / "jobs" / str(trial.job_id) / "widget__abc1234" / "verifier"
    ) / "grade_details.json"
    document = json.loads(details.read_text())
    values = document["verifier_results"][0]["verifier_result_values"]
    values["grade_rationale"] = f"The answer repeats {OPAQUE_KEY} from the log."
    details.write_text(json.dumps(document))


@pytest.mark.parametrize("stored", [False, True])
async def test_the_runs_exact_scrubber_masks_the_text_the_backfill_stores(
    session, users, tmp_path, attested, stored
) -> None:
    """A key with no known shape was stored as written, because the
    backfill masked by shape only; the resolved run's own scrubber now masks it."""
    trial = await _stored_trial(session)
    resolve = _resolver(tmp_path, trial, stored=stored)
    _opaque_rationale(tmp_path, trial)

    async def exact(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """The resolve a secret store gives: the run's exact credential scrubber."""
        resolved = await resolve(trial_id)
        assert resolved is not None
        return dataclasses.replace(resolved, scrubber=Scrubber([OPAQUE_KEY]))

    report = await backfill_verifier_details(
        session, exact, task_bundle_root=tmp_path / "bundles", job_id=trial.job_id
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    [row] = await _criteria(session, trial)
    assert row.reasoning is not None
    assert OPAQUE_KEY not in row.reasoning
    assert "[redacted:" in row.reasoning


async def test_the_runs_exact_scrubber_masks_a_stored_refusal_reason(
    session, users, tmp_path, attested
) -> None:
    """A crashed grader's message quoting a key no shape matches is stored masked: the
    refusal pass masks the reason with the resolved run's own scrubber."""
    from ge_api.services.verifier_details_backfill import backfill_grader_refusals
    from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY

    trial = await _stored_trial(session)
    await _stored_crash_row(session, trial)
    resolve = _resolver(tmp_path, trial, stored=False)
    _crash_retained_grade(tmp_path, trial, f"LLM grading failed: key {OPAQUE_KEY}")

    async def exact(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """The resolve a secret store gives: the run's exact credential scrubber."""
        resolved = await resolve(trial_id)
        assert resolved is not None
        return dataclasses.replace(resolved, scrubber=Scrubber([OPAQUE_KEY]))

    report = await backfill_grader_refusals(
        session, exact, task_bundle_root=None, job_id=trial.job_id
    )

    assert list(report.refused) == [trial.trial_id]
    assert OPAQUE_KEY not in report.refused[trial.trial_id].message
    message = trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"]
    assert OPAQUE_KEY not in message
    assert "[redacted:" in message


async def test_a_run_whose_credentials_cannot_be_masked_stores_nothing(
    session, users, tmp_path, attested
) -> None:
    """Fail closed: the resolve that cannot build the exact scrubber raises, and the
    trial is reported failed with no criteria stored, as any unreadable trial is."""
    trial = await _stored_trial(session)

    async def unmaskable(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """What `resolve_trial_artifacts` does when a run's keys cannot be masked."""
        raise RunCredentialsUnmaskable("files withheld: credentials cannot be masked")

    report = await backfill_verifier_details(
        session,
        unmaskable,
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
    )

    assert report.failed_trial_ids == [trial.trial_id]
    assert report.backfilled_trial_ids == [] and report.skipped_trial_ids == []
    assert await _criteria(session, trial) == []


async def test_a_backfilled_refusal_names_its_job_so_the_run_is_demoted(
    session, users, tmp_path, attested
) -> None:
    """A refusal that fails a succeeded run's only trial is reported by job id, and the
    demotion the CLI runs then fails that run. Red before: the report named no job."""
    from ge_api.services.job_demotion import demote_failed_jobs
    from ge_api.services.verifier_details_backfill import backfill_grader_refusals

    trial = await _stored_trial(session)
    await _stored_crash_row(session, trial)
    resolve = _resolver(tmp_path, trial)
    _crash_retained_grade(tmp_path, trial)
    before = (await session.get(JobSubmission, trial.job_id)).status

    report = await backfill_grader_refusals(
        session, resolve, task_bundle_root=None, job_id=trial.job_id
    )
    demoted = await demote_failed_jobs(session, report.failed_job_ids)

    assert before == RunStatus.SUCCEEDED
    assert report.failed_job_ids == [trial.job_id] == demoted
    assert (await session.get(JobSubmission, trial.job_id)).status == RunStatus.FAILED
