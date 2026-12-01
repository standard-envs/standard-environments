"""The Analyze board's per-trial inputs the projector stores beside the registry's
metrics: a failed trial's failure class, its agent-failure measure, and a run's
retried spend, each equal to what the board derived from raw rows before."""

from datetime import timedelta

import pytest
import sqlalchemy as sa
from analyze_board_support import _rebuilt
from custom_benchmark_leaderboard_support import _launch
from custom_benchmark_rounds_api_support import FINISHED, _benchmark, _trial

from ge_api.db.tables import (
    JobSubmission,
    ScoreRefreshQueue,
    TrialMetricValue,
    TrialOutcome,
)
from ge_api.services import analyze_queries
from ge_api.services.board_inputs import (
    agent_failure_value,
    backfill_stored_inputs,
    retry_spend,
)
from ge_api.services.metric_registry import (
    GRADER_PREFIXES,
    STORED_METRICS,
)
from ge_api.services.score_projection import projection_differences
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY
from ge_core.harbor.reward_errors import JUDGE_KINDS
from ge_core.models.trial import PREFERRED_REWARD_DIMENSION


async def _failed(session, group, task, reason):
    """One failed attempt as ingest records it, its job carrying *reason*."""
    job, trial = await _trial(session, group, task, reward=None)
    trial.harbor_payload = {**trial.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    job.failure_reason = reason
    await session.flush()
    return job, trial


async def _outcomes(session):
    """Stored outcomes by trial id."""
    return {o.trial_id: o for o in await session.scalars(sa.select(TrialOutcome))}


async def _values(session, key):
    """Stored metric rows of *key*, by trial id."""
    return {
        r.trial_id: r.value
        for r in await session.scalars(
            sa.select(TrialMetricValue).where(TrialMetricValue.metric_key == key)
        )
    }


async def test_a_failed_outcome_stores_its_failure_class(session, users):
    """A platform reason stores `system`, an agent reason and no reason `agent`; a
    scored trial in a failed job and a void trial store none."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    _, platform = await _failed(session, group, tasks[0], "runner_image_stale")
    _, agent = await _failed(session, group, tasks[0], "agent_no_model_calls")
    _, bare = await _failed(session, group, tasks[0], None)
    sjob, scored = await _trial(session, group, tasks[0], reward=1.0)
    sjob.failure_reason = "runner_image_stale"
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    stored = await _outcomes(session)
    assert stored[platform.trial_id].failure_class == "system"
    assert stored[agent.trial_id].failure_class == "agent"
    assert stored[bare.trial_id].failure_class == "agent"
    assert stored[scored.trial_id].failure_class is None


async def test_agent_failure_rows_follow_the_counted_rule(session, users):
    """Scored is 0, an agent failure 1, a platform failure and a void trial no row, and
    the board's cells hold one `agent_failure` per trial, the stored row not doubled."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    _, scored = await _trial(session, group, tasks[0], reward=1.0)
    _, agent = await _failed(session, group, tasks[0], "agent_no_model_calls")
    _, platform = await _failed(session, group, tasks[0], "runner_image_stale")
    await drain_score_queue(session, rebuild=False)
    rows = await _values(session, "agent_failure")
    assert rows == {scored.trial_id: 0.0, agent.trial_id: 1.0}
    params = {
        "configs": ["c0"] * 3,
        "trials": [str(t.trial_id) for t in (scored, agent, platform)],
        "run_keys": [m.key for m in STORED_METRICS if not m.graded],
        "primary": PREFERRED_REWARD_DIMENSION,
        "judge_kinds": sorted(JUDGE_KINDS),
        "graders": list(GRADER_PREFIXES),
    }
    cells = (await session.execute(sa.text(analyze_queries.CELLS), params)).all()
    [cell] = [c for c in cells if c.key == "agent_failure"]
    assert (cell.mean, cell.n) == (pytest.approx(0.5), 2)


async def _retried(session):
    """The retried-spend fixture of the board's own test: one earlier attempt that
    spent cost 1 and 100 input tokens, then the counted run."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    failed, _ = await _trial(
        session, group, tasks[0], reward=None, failed=True, tokens=(100, 80, 10), cost=1
    )
    _, run = await _trial(
        session,
        group,
        tasks[0],
        reward=0.5,
        tokens=(200, 160, 20),
        cost=2,
        retry_of=failed,
        member=False,
    )
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    return benchmark, run


async def test_retry_spend_is_stored_on_the_root_trial(session, users):
    """The root holds what its earlier attempt spent and how many there were; the
    counted attempt's own spend is not in it."""
    _, run = await _retried(session)
    cost = await _values(session, "retried:cost_usd")
    attempts = await _values(session, "retried_attempts")
    tokens = await _values(session, "retried:input_tokens")
    root = (await _outcomes(session))[run.trial_id].root_trial_id
    assert cost == {root: 1.0} and attempts == {root: 1.0}
    assert tokens == {root: 100.0}


async def test_an_earlier_attempt_with_no_usage_still_counts(session, users):
    """An agent that started and recorded nothing adds no spend rows, only the count."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    failed, bare = await _trial(session, group, tasks[0], reward=None, failed=True)
    bare.harbor_payload = {
        **bare.harbor_payload,
        "agent_execution": {
            "started_at": (FINISHED - timedelta(seconds=30)).isoformat()
        },
    }
    await _trial(
        session,
        group,
        tasks[0],
        reward=0.5,
        tokens=(200, 160, 20),
        cost=2,
        retry_of=failed,
        member=False,
    )
    await drain_score_queue(session, rebuild=False)
    assert list((await _values(session, "retried_attempts")).values()) == [1.0]
    assert await _values(session, "retried:cost_usd") == {}


async def test_stored_retry_rows_equal_the_retried_statement(session, users):
    """Per (task, key), the stored rows sum to what `RETRIED` reads from receipts."""
    benchmark, run = await _retried(session)
    trial_ids = [str(run.trial_id)]
    params = {
        "configs": ["c0"],
        "trials": trial_ids,
        "run_keys": [m.key for m in STORED_METRICS if not m.graded],
        "primary": PREFERRED_REWARD_DIMENSION,
        "judge_kinds": sorted(JUDGE_KINDS),
        "graders": list(GRADER_PREFIXES),
        "usage": ["cost_usd", "input_tokens"],
    }
    read = {
        r.key: r.spent
        for r in (await session.execute(sa.text(analyze_queries.RETRIED), params))
        if r.key is not None
    }
    stored = {
        "cost_usd": next(iter((await _values(session, "retried:cost_usd")).values())),
        "input_tokens": next(
            iter((await _values(session, "retried:input_tokens")).values())
        ),
    }
    assert read == stored


async def test_cells_hold_no_stored_input_key(session, users):
    """`retried*` and a second `agent_failure` never appear as measures of the board."""
    benchmark, _ = await _retried(session)
    board = await _rebuilt(session, benchmark)
    keys = [c["key"] for c in board["cells"]]
    assert not [k for k in keys if k.startswith("retried")]
    assert keys.count("agent_failure") == 1


async def test_a_failure_reason_edit_alone_requeues_the_family(session, users):
    """Only `failure_reason` changes on a failed job: the family is queued again."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    job, _ = await _failed(session, group, tasks[0], "agent_no_model_calls")
    await drain_score_queue(session, rebuild=False)
    assert not (await session.scalars(sa.select(ScoreRefreshQueue))).all()
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(failure_reason="runner_image_stale")
    )
    assert (await session.scalars(sa.select(ScoreRefreshQueue))).all()
    await drain_score_queue(session, rebuild=False)
    [outcome] = [
        o for o in (await _outcomes(session)).values() if o.outcome_class == "failed"
    ]
    assert outcome.failure_class == "system"


async def test_the_backfill_stores_what_the_projector_stores(session, users):
    """Rows projected before these inputs existed gain the class, the agent-failure
    rows and the retried spend, equal to a fresh projection; a second run is a no-op."""
    benchmark, run = await _retried(session)
    stored = next(iter((await _outcomes(session)).values()))
    await session.execute(sa.update(TrialOutcome).values(failure_class=None))
    await session.execute(
        sa.delete(TrialMetricValue).where(
            sa.or_(
                TrialMetricValue.metric_key == "agent_failure",
                TrialMetricValue.metric_key.like("retried%"),
            )
        )
    )
    sessions = worker_sessions(session)
    first = await backfill_stored_inputs(sessions)
    assert first > 0
    org, name = stored.task_org, stored.task_name
    differences, _ = await projection_differences(session, [(org, name)])
    assert differences == []
    assert await backfill_stored_inputs(sessions) == 0


async def test_a_row_another_writer_stored_meanwhile_does_not_stop_the_backfill(
    session, users
):
    """A second start-up pass or the live drain may store a missing row between the
    backfill's select and its insert; the backfill keeps that row and goes on."""
    await _retried(session)
    await session.execute(
        sa.delete(TrialMetricValue).where(
            TrialMetricValue.metric_key == "agent_failure"
        )
    )
    real = worker_sessions(session)
    raced: list[dict] = []

    def sessions():
        """Sessions whose first metric insert finds its first row already stored."""
        s = real()
        execute = s.execute

        async def racing(statement, *args, **kwargs):
            """Store the insert's first row as the other writer would, then insert."""
            table = getattr(getattr(statement, "table", None), "name", None)
            if table == TrialMetricValue.__tablename__ and args and not raced:
                raced.append(args[0][0])
                await execute(sa.insert(TrialMetricValue), [args[0][0]])
            return await execute(statement, *args, **kwargs)

        s.execute = racing
        return s

    assert await backfill_stored_inputs(sessions) > 0
    assert raced and raced[0]["trial_id"] in await _values(session, "agent_failure")


async def test_a_class_the_projector_wrote_meanwhile_is_not_overwritten(session, users):
    """The live drain may re-project a failed outcome between the backfill's select and
    its update; the backfill leaves the class that projection wrote."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    job, _ = await _failed(session, group, tasks[0], "agent_no_model_calls")
    await drain_score_queue(session, rebuild=False)
    await session.execute(sa.update(TrialOutcome).values(failure_class=None))
    real = worker_sessions(session)

    def sessions():
        """Sessions whose class update runs after the job's reason moved and the
        drain re-projected the outcome as a platform failure."""
        s = real()
        execute = s.execute

        async def racing(statement, *args, **kwargs):
            """Re-project as the drain would, then run the backfill's statement."""
            table = getattr(getattr(statement, "table", None), "name", None)
            if table == TrialOutcome.__tablename__:
                await execute(
                    sa.update(TrialOutcome)
                    .where(TrialOutcome.outcome_class == "failed")
                    .values(failure_class="system")
                )
            return await execute(statement, *args, **kwargs)

        s.execute = racing
        return s

    await backfill_stored_inputs(sessions)
    [outcome] = [
        o for o in (await _outcomes(session)).values() if o.outcome_class == "failed"
    ]
    assert outcome.failure_class == "system"


def test_agent_failure_value_truth_table():
    """The measure the board counted: 0 scored, 1 agent failure, none otherwise."""
    assert agent_failure_value("scored", None) == 0.0
    assert agent_failure_value("failed", "agent") == 1.0
    assert agent_failure_value("failed", "system") is None
    assert agent_failure_value("void", None) is None
    assert agent_failure_value("unscored", None) is None


def test_retry_spend_sums_each_earlier_receipt_once_and_skips_unreadable_ones():
    """Receipts shaped as `usage_by_root` stores them: the counted one is not spend,
    two earlier ones sum, a receipt with no trial id is skipped, a bare one counts."""
    root, a, b = "r", "a", "b"
    receipts: list[dict[str, str | None]] = [
        {"receipt_trial_id": root},
        {"receipt_trial_id": a},
        {"receipt_trial_id": b},
        {"receipt_trial_id": None},
    ]
    measured = {(a, "cost_usd"): 1.0, (b, "cost_usd"): 0.5, (root, "cost_usd"): 9.0}
    assert retry_spend(receipts, root, measured) == {
        "retried_attempts": 2.0,
        "retried:cost_usd": 1.5,
    }
    assert retry_spend([{"receipt_trial_id": root}], root, measured) == {}


async def test_the_start_up_pass_backfills_stored_inputs_before_projecting(
    session, users, monkeypatch
):
    """Each start-up step that commits queue rows projects them in its commit, which
    may start a rebuild or a follow that reads the stored inputs: backfill first."""
    from ge_api.services import score_projection

    calls: list[str] = []

    def recorded(name):
        """A stand-in for one start-up step that records its turn."""

        async def step(sessions, **kwargs):
            """Record this step."""
            calls.append(name)
            return 0

        return step

    steps = (
        "queue_stale_sentinels",
        "queue_unstarted_receipts",
        "queue_refusal_labels",
        "queue_lineage_retained",
        "backfill_stored_inputs",
        "_project_families",
    )
    for name in steps:
        monkeypatch.setattr(score_projection, name, recorded(name))
    await score_projection.project_queued(worker_sessions(session))
    assert calls[0] == "backfill_stored_inputs"
    assert sorted(calls) == sorted(steps)
