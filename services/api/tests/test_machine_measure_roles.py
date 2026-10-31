"""Captured machine roles agree across scores, raw evidence and Analyze."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from test_custom_benchmark_leaderboard import _launch, _read
from test_custom_benchmark_rounds_api import (
    OWNER,
    _benchmark,
    _digest,
    _replaced_slot,
    _slot_revision,
    _trial,
)
from test_dataset_reads_api import _member, _publication
from test_human_reviews import DESCRIPTOR

from ge_api.db.tables import RunGroupTask, Trial, TrialOutcome
from ge_api.schemas import BenchmarkLeaderboardPage
from ge_api.services import analyze_queries, analyze_stats
from ge_api.services.custom_benchmark_run_scores import (
    custom_benchmark_rounds,
    private_group_scope,
)
from ge_api.services.dataset_leaderboard import dataset_leaderboard
from ge_api.services.machine_measure_roles import (
    MACHINE_MEASURE_CONFIG_KEY,
    machine_measure_projection,
    trial_machine_contexts,
    trial_machine_role_expression,
)
from ge_api.services.metric_registry import GRADER_PREFIXES, STORED_METRICS
from ge_api.services.observability import indexed_snapshot, trial_set
from ge_api.services.run_groups import _run_group_reads
from ge_api.services.run_totals import _configuration_totals
from ge_api.testing import as_user, drain_score_queue
from ge_core.harbor.reward_errors import JUDGE_KINDS
from ge_core.models.trial import PREFERRED_REWARD_DIMENSION
from ge_core.ports.identity import Principal, Role


def test_integrity_is_raw_evidence_and_pending_is_not_zero():
    """A technical one retains its value without becoming numeric quality."""
    measure = machine_measure_projection(
        reward=1.0, solved=True, role="execution_integrity"
    )
    assert measure["value"] == 1.0
    assert measure["solved"] is True
    assert measure["quality_value"] is None
    assert measure["label"] == "Execution integrity"
    pending = machine_measure_projection(reward=None, status="unscored")
    assert pending["value"] is None and pending["quality_value"] is None
    assert machine_measure_projection(reward=0.4)["quality_value"] == 0.4


async def _bind(session, group, task, *, digest=None):
    """Capture the production launch snapshot shape on the exact group slot."""
    member = await session.scalar(
        sa.select(RunGroupTask).where(
            RunGroupTask.group_id == group.group_id,
            RunGroupTask.task_id == task.task_id,
        )
    )
    member.review_snapshot = {
        "contract": {
            "renderer": "html_revision",
            "descriptor": DESCRIPTOR,
            "machine_result_role": "execution_integrity",
            "origin": "repository",
            "machine_result_role_origin": "repository",
        },
        "digest": _digest("contract"),
        "executed_task_digest": digest or task.digest,
        "source_commit": "a" * 40,
    }
    member.machine_result_role = "execution_integrity"
    await session.flush()


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("matching_bytes", [False, True])
async def test_group_roles_include_selected_tasks_without_executions(
    session, users, draft, matching_bytes
):
    """Selected tasks retain frozen roles before launch without adding children."""
    benchmark, tasks = await _benchmark(session, 3)
    group = await _launch(session, benchmark, tasks, tasks)
    digest = (
        await _slot_revision(session, group, tasks[0]) if draft else tasks[0].digest
    )
    await _bind(
        session,
        group,
        tasks[0],
        digest=digest if matching_bytes else _digest("unbound-output"),
    )
    await session.execute(
        sa.update(RunGroupTask)
        .where(
            RunGroupTask.group_id == group.group_id,
            RunGroupTask.task_id == tasks[1].task_id,
        )
        .values(machine_result_role="execution_integrity")
    )
    await _replaced_slot(session, group, tasks[1])

    [row] = await _run_group_reads(session, (group,))

    assert row.machine_measure_coverage == {
        "execution_integrity": 1 + int(matching_bytes),
        "task_score": 2 - int(matching_bytes),
    }
    assert [child.task_id for child in row.children] == [tasks[1].task_id]
    assert row.children[0].draft_revision_sequence is None
    assert row.children[0].status.value == "succeeded"


async def test_mixed_roles_keep_raw_evidence_and_exclude_integrity_quality(
    client, session, users
):
    """Quality readers exclude integrity while execution stays completed."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    await _bind(session, group, tasks[0])
    _, integrity = await _trial(session, group, tasks[0], reward=1.0)
    _, numeric = await _trial(session, group, tasks[1], reward=0.4)
    _, failed = await _trial(session, group, tasks[0], reward=None, failed=True)
    await drain_score_queue(session)
    page = (await _read(client, benchmark)).json()
    assert page["items"] == []
    [row] = page["incomplete"]
    assert row["mean_score"] is None and row["pass_at_k"] == {}
    assert row["completed_rounds"] == 1
    assert row["machine_measure_coverage"] == {
        "execution_integrity": 1,
        "task_score": 1,
    }
    assert {(e["score"], e["machine_result_role"]) for e in row["evidence"]} == {
        (1.0, "execution_integrity"),
        (0.4, "task_score"),
    }
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    projected = BenchmarkLeaderboardPage.model_validate(page)
    chosen = analyze_stats._selection(projected.items, projected.incomplete)
    failures = await analyze_stats._failed_attempts(
        session,
        SimpleNamespace(
            scope=private_group_scope(
                benchmark.benchmark_id, benchmark.owner_id, principal
            ),
            runs=True,
        ),
        chosen,
    )
    assert any(
        trial == str(failed.trial_id) and role == "execution_integrity"
        for _, trial, _, role in failures
    )
    [round_row] = (
        await custom_benchmark_rounds(session, benchmark, principal, limit=50, offset=0)
    ).rows
    assert round_row.complete and round_row.score is None
    assert round_row.full_marks_tasks == 0
    totals = await _configuration_totals(
        session, principal, [t.task_id for t in tasks], [(t.org, t.name) for t in tasks]
    )
    assert sum(t.trial_count for t in totals.values()) == 2
    assert sum(t.graded_count for t in totals.values()) == 1
    assert sum(t.success_count for t in totals.values()) == 0
    detail = (
        await client.get(f"/trials/{integrity.trial_id}", headers=as_user(OWNER))
    ).json()
    assert (
        detail["reward"] == 1.0 and detail["machine_measure"]["quality_value"] is None
    )
    snapshot = await indexed_snapshot(
        session, principal, "trials", trial_set([integrity.trial_id, numeric.trial_id])
    )
    assert (
        snapshot["trials"][str(integrity.trial_id)]["machine_measure"]["role"]
        == "execution_integrity"
    )
    params = {
        "configs": ["c", "c"],
        "trials": [str(integrity.trial_id), str(numeric.trial_id)],
        "fclasses": [None, None],
        "roles": ["execution_integrity", "task_score"],
        "run_keys": [m.key for m in STORED_METRICS if not m.graded],
        "primary": PREFERRED_REWARD_DIMENSION,
        "judge_kinds": sorted(JUDGE_KINDS),
        "graders": list(GRADER_PREFIXES),
    }
    cells = (
        (await session.execute(sa.text(analyze_queries.CELLS), params)).mappings().all()
    )
    assert [c["mean"] for c in cells if c["key"] == "reward"] == [pytest.approx(0.4)]
    raw = (
        (await session.execute(sa.text(analyze_queries.MACHINE_MEASURES), params))
        .mappings()
        .all()
    )
    assert {(r["role"], r["value"]) for r in raw} == {
        ("execution_integrity", 1.0),
        ("task_score", 0.4),
    }


@pytest.mark.parametrize("with_quality", [False, True])
async def test_configuration_best_grade_excludes_integrity(
    session, users, with_quality
):
    """Only quality can supply a best grade; integrity still counts as execution."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    integrity_group = await _launch(session, benchmark, tasks, tasks)
    await _bind(session, integrity_group, task)
    _, integrity = await _trial(session, integrity_group, task, reward=1.0)
    quality = None
    if with_quality:
        quality_group = await _launch(session, benchmark, tasks, tasks)
        _, quality = await _trial(session, quality_group, task, reward=0.4)
    await drain_score_queue(session)

    totals = await _configuration_totals(
        session,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        [task.task_id],
        [(task.org, task.name)],
    )

    [total] = totals.values()
    assert total.best_reward == (0.4 if with_quality else None)
    assert total.best_trial_id == (quality.trial_id if quality else None)
    assert total.trial_count == (2 if with_quality else 1)
    assert total.graded_count == int(with_quality)
    assert total.success_count == 0
    assert total.pass_at_k == ({"1": 0.0} if with_quality else {})
    outcome = await session.get(TrialOutcome, integrity.trial_id)
    assert outcome.display_reward == 1.0 and outcome.score_reward == 1.0
    assert outcome.solved is True


async def test_role_requires_exact_captured_bytes_and_follows_root_job(session, users):
    """Unbound history and changed bytes retain legacy machine semantics."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    job, trial = await _trial(session, group, tasks[0], reward=1.0)
    await drain_score_queue(session)
    assert await trial_machine_contexts(session, [trial.trial_id]) == {}
    tasks[0].review_metadata = {
        "metadata": {
            "human_review": DESCRIPTOR,
            "ge": {"machine_result_role": "execution_integrity"},
        }
    }
    await session.flush()
    assert await trial_machine_contexts(session, [trial.trial_id]) == {}
    await _bind(session, group, tasks[0], digest=_digest("other-bytes"))
    assert await trial_machine_contexts(session, [trial.trial_id]) == {}
    await _bind(session, group, tasks[0])
    contexts = await trial_machine_contexts(session, [trial.trial_id])
    assert {trial_id: context["role"] for trial_id, context in contexts.items()} == {
        trial.trial_id: "execution_integrity"
    }
    role = await session.scalar(
        sa.select(
            trial_machine_role_expression(
                TrialOutcome.root_agent_job_id, Trial.task_id, Trial.task_digest
            )
        )
        .select_from(Trial)
        .join(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
        .where(Trial.trial_id == trial.trial_id)
    )
    assert role == "execution_integrity"
    assert (await session.get(TrialOutcome, trial.trial_id)).score_reward == 1.0


async def test_public_community_round_uses_captured_role(session, users):
    """The public community scorer excludes captured integrity from numeric quality."""
    dataset_id = await _publication(
        session, name="role-pool", seed="role", task_count=1
    )
    task = await _member(session, dataset_id, ordinal=0, seed="role")
    benchmark, _ = await _benchmark(session, 1)
    group = await _launch(session, benchmark, [task], [task])
    await _bind(session, group, task)
    await _trial(session, group, task, reward=1.0)
    await drain_score_queue(session)
    page = await dataset_leaderboard(
        session,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        dataset_id,
        limit=10,
        offset=0,
        incomplete_offset=0,
        missing_limit=10,
        missing_offset=0,
        section="completed",
    )
    [row] = page.rows
    assert row.score is None
    assert row.machine_measure_coverage == {"execution_integrity": 1, "task_score": 0}


async def test_changed_grading_bytes_keep_the_original_output_role(session, users):
    """A changed verifier cannot convert a frozen output into numeric quality."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _bind(session, group, tasks[0])
    _, original = await _trial(session, group, tasks[0], reward=1.0)
    regrade, graded = await _trial(
        session,
        group,
        tasks[0],
        reward=1.0,
        member=False,
        digest=_digest("changed-grading-bytes"),
    )
    regrade.retry_of_trial_id = original.trial_id
    await session.flush()
    await drain_score_queue(session)
    contexts = await trial_machine_contexts(session, [graded.trial_id])
    assert {trial_id: context["role"] for trial_id, context in contexts.items()} == {
        graded.trial_id: "execution_integrity"
    }
    outcome = await session.get(TrialOutcome, graded.trial_id)
    assert outcome.root_trial_id == original.trial_id
    role = await session.scalar(
        sa.select(
            trial_machine_role_expression(
                TrialOutcome.root_agent_job_id,
                Trial.task_id,
                Trial.task_digest,
                root_trial_id=TrialOutcome.root_trial_id,
            )
        )
        .select_from(Trial)
        .join(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
        .where(Trial.trial_id == graded.trial_id)
    )
    assert role == "execution_integrity"


def test_raw_harbor_aggregates_keep_machine_source_and_roles():
    """Retained Harbor pass data is technical evidence, separate from quality totals."""
    from uuid import uuid4

    from ge_api.services.run_groups import RetainedJobProjection, _harbor_aggregates

    task_id = uuid4()
    retained = RetainedJobProjection(
        group_id=uuid4(),
        task_id=task_id,
        job_id=uuid4(),
        cost_usd=None,
        started_at=None,
        finished_at=None,
        harbor_evals={
            "verifier": {"metrics": [{"reward": 1.0}], "pass_at_k": {"1": 1.0}}
        },
    )
    [raw] = _harbor_aggregates([retained], task_roles={task_id: "execution_integrity"})
    assert raw.source == "machine" and raw.machine_result_role == "execution_integrity"
    assert raw.pass_at_k == {"1": 1.0}
    assert raw.metrics == [{"reward": 1.0}]


@pytest.mark.parametrize("draft", [False, True])
async def test_role_only_opt_out_matches_the_frozen_output(session, users, draft):
    """Role-only captures preserve exact bytes without enabling human review."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    group = await _launch(session, benchmark, tasks, tasks)
    member = await session.scalar(
        sa.select(RunGroupTask).where(RunGroupTask.group_id == group.group_id)
    )
    member.machine_result_role = "execution_integrity"
    assert member.review_snapshot is None
    digest = await _slot_revision(session, group, task) if draft else task.digest
    _, trial = await _trial(session, group, task, reward=1.0, digest=digest)
    await drain_score_queue(session)
    contexts = await trial_machine_contexts(session, [trial.trial_id])
    assert {trial_id: context["role"] for trial_id, context in contexts.items()} == {
        trial.trial_id: "execution_integrity"
    }
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    [row] = (
        await custom_benchmark_rounds(session, benchmark, principal, limit=10, offset=0)
    ).rows
    assert (
        row.score is None and row.machine_measure_coverage["execution_integrity"] == 1
    )


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("matching_bytes", [False, True])
async def test_standalone_roles_follow_exact_root_output_across_all_readers(
    client, session, users, draft, matching_bytes
):
    """Standalone captures govern root outputs, public quality and raw projections."""
    dataset_id = await _publication(
        session, name="standalone-pool", seed="standalone", task_count=1
    )
    task = await _member(session, dataset_id, ordinal=0, seed="standalone")
    benchmark, _ = await _benchmark(session, 1)
    group = await _launch(session, benchmark, [task], [task])
    job, original = await _trial(session, group, task, reward=1.0, member=False)
    origin = "captured_draft" if draft else "captured_task"
    job.harbor_job_config = {
        MACHINE_MEASURE_CONFIG_KEY: {
            "executed_task_digest": task.digest
            if matching_bytes
            else _digest("wrong-output"),
            "role": "execution_integrity",
            "context_origin": origin,
        }
    }
    task.review_metadata = {"metadata": {"ge": {"machine_result_role": "task_score"}}}
    await session.flush()
    await drain_score_queue(session)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    page = await dataset_leaderboard(
        session,
        principal,
        dataset_id,
        limit=10,
        offset=0,
        incomplete_offset=0,
        missing_limit=10,
        missing_offset=0,
        section="completed",
    )
    [row] = page.rows
    assert row.score == (None if matching_bytes else 1.0)
    assert row.machine_measure_coverage == {
        "execution_integrity": int(matching_bytes),
        "task_score": int(not matching_bytes),
    }
    regrade, graded = await _trial(
        session, group, task, reward=1.0, member=False, digest=_digest("new-verifier")
    )
    regrade.retry_of_trial_id = original.trial_id
    regrade.harbor_job_config = {
        MACHINE_MEASURE_CONFIG_KEY: {
            "executed_task_digest": graded.task_digest,
            "role": "task_score",
            "context_origin": "captured_task",
        }
    }
    await session.flush()
    await drain_score_queue(session)
    expected = "execution_integrity" if matching_bytes else "task_score"
    expected_origin = origin if matching_bytes else "legacy"
    ids = [original.trial_id, graded.trial_id]
    contexts = await trial_machine_contexts(session, ids)
    assert contexts == (
        {key: {"role": expected, "context_origin": origin} for key in ids}
        if matching_bytes
        else {}
    )
    for trial_id in ids:
        detail = (
            await client.get(f"/trials/{trial_id}", headers=as_user(OWNER))
        ).json()
        assert detail["machine_measure"]["role"] == expected
        assert detail["machine_measure"]["context_origin"] == expected_origin
        assert detail["machine_measure"]["value"] == 1.0
        assert detail["machine_measure"]["quality_value"] == (
            None if matching_bytes else 1.0
        )
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    snapshot = await indexed_snapshot(session, principal, "trials", trial_set(ids))
    assert {
        item["machine_measure"]["role"] for item in snapshot["trials"].values()
    } == {expected}
    assert {
        item["machine_measure"]["context_origin"]
        for item in snapshot["trials"].values()
    } == {expected_origin}
    listed = await client.get(
        "/trials", params={"task_id": str(task.task_id)}, headers=as_user(OWNER)
    )
    assert listed.status_code == 200, listed.text
    listed_measures = {
        row["trial_id"]: row["machine_measure"] for row in listed.json()["items"]
    }
    runs = await client.get(
        "/runs", params={"task_id": str(task.task_id)}, headers=as_user(OWNER)
    )
    assert runs.status_code == 200, runs.text
    run_measures = {
        trial_id: measure
        for row in runs.json()["items"]
        for trial_id, measure in row["trial_machine_measures"].items()
    }
    assert set(listed_measures) == {str(trial_id) for trial_id in ids}
    assert set(run_measures) == {str(graded.trial_id)}
    for projected in (listed_measures, run_measures):
        for measure in projected.values():
            assert measure["role"] == expected
            assert measure["context_origin"] == expected_origin
    totals = await _configuration_totals(
        session, principal, [task.task_id], [(task.org, task.name)]
    )
    [total] = totals.values()
    assert total.best_reward == (None if matching_bytes else 1.0)
    assert total.graded_count == (0 if matching_bytes else 1)
    assert total.success_count == (0 if matching_bytes else 1)
    assert total.pass_at_k == ({} if matching_bytes else {"1": 1.0})


@pytest.mark.parametrize("role", ["execution_integrity", "task_score"])
@pytest.mark.parametrize("with_snapshot", [False, True])
@pytest.mark.parametrize("matching_bytes", [False, True])
async def test_captured_group_role_precedes_standalone_task_declaration(
    session, users, role, with_snapshot, matching_bytes
):
    """Group context blocks standalone fallback, including legacy or changed bytes."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    group = await _launch(session, benchmark, tasks, tasks)
    await _bind(session, group, task)
    member = await session.scalar(
        sa.select(RunGroupTask).where(RunGroupTask.group_id == group.group_id)
    )
    member.machine_result_role = role
    member.review_snapshot = deepcopy(member.review_snapshot) if with_snapshot else None
    if member.review_snapshot is not None:
        member.review_snapshot["contract"]["machine_result_role"] = role
    output_digest = task.digest if matching_bytes else _digest("uncaptured-output")
    job, trial = await _trial(session, group, task, reward=1.0, digest=output_digest)
    job.harbor_job_config = {
        MACHINE_MEASURE_CONFIG_KEY: {
            "executed_task_digest": output_digest,
            "role": "execution_integrity",
            "context_origin": "captured_task",
        }
    }
    await session.flush()
    await drain_score_queue(session)
    expected = role if matching_bytes else "task_score"
    captured = matching_bytes and (with_snapshot or role == "execution_integrity")
    assert await trial_machine_contexts(session, [trial.trial_id]) == (
        {trial.trial_id: {"role": expected, "context_origin": "captured_group"}}
        if captured
        else {}
    )
    resolved = await session.scalar(
        sa.select(
            trial_machine_role_expression(
                TrialOutcome.root_agent_job_id,
                Trial.task_id,
                Trial.task_digest,
                root_trial_id=TrialOutcome.root_trial_id,
            )
        )
        .select_from(Trial)
        .join(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
        .where(Trial.trial_id == trial.trial_id)
    )
    assert resolved == expected


@pytest.mark.parametrize("origin", ["captured_task", "captured_draft"])
async def test_external_submission_cannot_claim_a_captured_machine_role(
    client, session, users, origin
):
    """Historical external configs retain legacy semantics even with forged captures."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    group = await _launch(session, benchmark, tasks, tasks)
    job, trial = await _trial(session, group, task, reward=1.0, member=False)
    job.orchestration = "external"
    job.harbor_job_config = {
        MACHINE_MEASURE_CONFIG_KEY: {
            "executed_task_digest": task.digest,
            "role": "execution_integrity",
            "context_origin": origin,
        }
    }
    await session.flush()
    await drain_score_queue(session)
    assert await trial_machine_contexts(session, [trial.trial_id]) == {}
    role = await session.scalar(
        sa.select(
            trial_machine_role_expression(
                TrialOutcome.root_agent_job_id,
                Trial.task_id,
                Trial.task_digest,
                root_trial_id=TrialOutcome.root_trial_id,
            )
        )
        .select_from(Trial)
        .join(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
        .where(Trial.trial_id == trial.trial_id)
    )
    assert role == "task_score"
    detail = (
        await client.get(f"/trials/{trial.trial_id}", headers=as_user(OWNER))
    ).json()
    assert detail["machine_measure"]["context_origin"] == "legacy"
    assert detail["machine_measure"]["role"] == "task_score"
    assert detail["machine_measure"]["quality_value"] == 1.0
    assert (
        job.harbor_job_config[MACHINE_MEASURE_CONFIG_KEY]["role"]
        == "execution_integrity"
    )
