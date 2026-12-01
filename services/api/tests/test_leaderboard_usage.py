"""Leaderboard usage follows balanced scored evidence and preserves unknowns."""

import json
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _launch, _read
from custom_benchmark_rounds_api_support import (
    FINISHED,
    _benchmark,
    _replaced_slot,
    _trial,
)
from leaderboard_groups_kept_support import _preview, _settings
from leaderboard_groups_support import comparison_document

from ge_api.db.tables import JobSubmission, RunGroupAttemptExecution, Trial
from ge_api.services.agent_receipts import (
    EARLIER_RECEIPT_TEXT,
    agent_receipt_lineage,
    counted_receipt_sql,
    split_receipts,
)
from ge_api.services.leaderboard_usage import (
    agent_seconds,
    aggregate_usage,
    counted_usage,
    usage_by_root,
)
from ge_core.harbor.attempt_outcome import AGENT_ENVIRONMENT_ERROR, ATTEMPT_FAILURE_KEY
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    summarize_trajectories,
)


def _window(seconds):
    """Produce the persisted Harbor phase timestamp shape."""
    return {
        "started_at": FINISHED.isoformat(),
        "finished_at": (FINISHED + timedelta(seconds=seconds)).isoformat(),
    }


@pytest.mark.parametrize("saved", [False, True])
async def test_usage_only_included_scored_attempts(client, session, users, saved):
    """Unbalanced, ungraded and foreign configuration attempts add no usage."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    for index, task in enumerate(tasks):
        _, trial = await _trial(
            session,
            group,
            task,
            cost=index + 1,
            tokens=(100, 80, 10),
            seconds=60 + index * 60,
        )
        trial.harbor_payload = {
            **trial.harbor_payload,
            "agent_execution": None,
            "step_results": [
                {"agent_execution": _window(10)},
                {"agent_execution": _window(20)},
            ],
        }
    extra = await _launch(session, benchmark, tasks, tasks)
    await _trial(
        session,
        extra,
        tasks[0],
        cost=1000,
        tokens=(100000, 0, 10000),
        finished_at=FINISHED + timedelta(days=1),
    )
    await _trial(session, extra, tasks[1], reward=None, cost=2000)
    await session.flush()
    if saved:
        settings = await _settings(client, benchmark)
        page = await _preview(
            client,
            benchmark,
            comparison_document(settings, harness_versions={"codex": ["1.0.0"]}),
        )
    else:
        page = (await _read(client, benchmark)).json()
    row = page["items"][0]
    usage = row["usage"]
    assert usage["scored_attempts"] == 2
    assert usage["input_tokens"] == 200
    assert usage["output_tokens"] == 20
    assert usage["cached_input_tokens"] == 160
    assert usage["total_tokens"] == 220
    assert usage["cost_usd"] == 3
    assert usage["cost_complete_attempts"] == 2
    assert usage["average_agent_seconds"] == 30
    assert usage["total_completion_seconds"] == 180
    assert usage["average_completion_seconds"] == 90
    assert sorted(
        e["completion_seconds"] for e in row["evidence"] if e["included"]
    ) == [60, 120]
    assert usage["agent_duration_covered_attempts"] == 2
    assert row["next_round_covered_tasks"] == 1


def test_partial_estimates_unknowns_and_recorded_zero():
    """Keep known subtotals, retry sums, estimate provenance and missing coverage."""
    summary = summarize_trajectories(
        [{}, {}],
        [
            {
                "total_prompt_tokens": 100,
                "total_completion_tokens": 10,
                "total_cached_tokens": 80,
                "total_cost_usd": 1,
            },
            {},
        ],
    )
    summary.update(estimated_cost_usd=2.5, estimated_trajectories=1)
    usage = aggregate_usage(
        [
            {
                "retained_metrics": summary,
                "source_cost_usd": 1,
                "source_agent_execution": _window(0),
            },
            {"source_input_tokens": 0, "source_output_tokens": 0, "source_cost_usd": 0},
            {},
        ]
    )
    assert usage.scored_attempts == 3
    assert usage.total_tokens == 110
    assert usage.total_tokens_covered_attempts == 1
    assert usage.cost_usd == 2.5
    assert usage.cost_is_estimated
    assert usage.cost_covered_attempts == 2
    assert usage.cost_complete_attempts == 1
    assert usage.average_agent_seconds == 0
    assert usage.agent_duration_covered_attempts == 1
    assert usage.retained_metrics.missing_trajectory_inventory
    assert aggregate_usage([{}]).cost_usd is None
    assert aggregate_usage([]).average_completion_seconds is None


def test_complete_retained_lineage_cost_beats_single_root_cost():
    """Retry receipts are counted once instead of reverting to the final root cost."""
    summary = summarize_trajectories(
        [{}],
        [
            {
                "total_prompt_tokens": 300,
                "total_completion_tokens": 30,
                "total_cost_usd": 3,
            }
        ],
    )
    usage = aggregate_usage(
        [
            {
                "retained_metrics": summary,
                "source_cost_usd": 1,
                "source_input_tokens": 100,
            }
        ]
    )
    assert usage.cost_usd == 3
    assert usage.input_tokens == 300
    assert usage.cost_complete_attempts == 1


@pytest.mark.parametrize(
    "steps,count", [([_window(10), None], 2), ([_window(10)], 2), ([_window(-1)], 1)]
)
def test_incomplete_or_invalid_multistep_duration_is_unknown(steps, count):
    """A missing phase cannot shorten a supposedly complete attempt duration."""
    assert (
        agent_seconds({"source_step_executions": steps, "source_step_count": count})
        is None
    )


async def test_retained_metrics_project_with_trajectory_coverage(
    client, session, users
):
    """A retained partial trajectory contributes a subtotal rather than fake zeros."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    _, trial = await _trial(session, group, tasks[0])
    summary = summarize_trajectories(
        [{}, {}], [{"total_prompt_tokens": 100, "total_completion_tokens": 10}, {}]
    )
    summary.update(
        estimated_cost_usd=0.5,
        estimated_trajectories=1,
        pricing_basis="Frozen catalog token rates",
    )
    trial.harbor_payload = {**trial.harbor_payload, RETAINED_METRICS_KEY: summary}
    await session.flush()
    usage = (await _read(client, benchmark)).json()["items"][0]["usage"]
    assert usage["total_tokens"] == 110
    assert usage["total_tokens_covered_attempts"] == 0
    assert usage["cost_usd"] == 0.5
    assert usage["cost_is_estimated"]
    assert usage["cost_complete_attempts"] == 0
    assert usage["retained_metrics"]["total_trajectories"] == 2


async def test_a_step_that_started_no_agent_leaves_agent_seconds_known(
    client, session, users
):
    """Agent time sums the steps that started an agent; a skipped step is no gap."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    _, trial = await _trial(session, group, tasks[0], reward=0.5, seconds=120)
    trial.harbor_payload = {
        **trial.harbor_payload,
        "agent_execution": None,
        "step_results": [
            {"step_name": "call_01", "agent_execution": _window(90)},
            {"step_name": "report", "agent_execution": None, "agent_skipped": True},
        ],
    }
    await session.flush()
    usage = (await _read(client, benchmark)).json()["items"][0]["usage"]
    assert usage["average_agent_seconds"] == 90


@pytest.mark.parametrize("retained", [False, True])
async def test_round_usage_counts_the_counted_attempt_not_its_retried_ones(
    client, session, users, retained
):
    """An agent retry's earlier attempt adds no usage to the round (it is counted in
    `retried_attempts`); later grading adds no usage or agent time."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    failed, first = await _trial(
        session, group, tasks[0], reward=None, failed=True, tokens=(100, 80, 10), cost=1
    )
    source, replacement = await _trial(
        session,
        group,
        tasks[0],
        reward=0.5,
        tokens=(200, 160, 20),
        cost=2,
        seconds=120,
        retry_of=failed,
        member=False,
    )
    replacement.harbor_payload = {
        **replacement.harbor_payload,
        "agent_execution": _window(90),
    }
    if retained:
        for trial, count, cost in ((first, 100, 1), (replacement, 200, 2)):
            trial.harbor_payload = {
                **trial.harbor_payload,
                RETAINED_METRICS_KEY: summarize_trajectories(
                    [{}],
                    [
                        {
                            "total_prompt_tokens": count,
                            "total_completion_tokens": count // 10,
                            "total_cached_tokens": count * 8 // 10,
                            "total_cost_usd": cost,
                        }
                    ],
                ),
            }
    regrade, final = await _trial(
        session,
        group,
        tasks[0],
        reward=0.8,
        tokens=(9999, 9999, 9999),
        cost=9999,
        seconds=9999,
        member=False,
        finished_at=FINISHED + timedelta(days=1),
    )
    regrade.retry_of_trial_id = replacement.trial_id
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    row = (await _read(client, benchmark)).json()["items"][0]
    assert row["evidence"][0]["trial_id"] == str(final.trial_id)
    usage = row["usage"]
    assert usage["scored_attempts"] == 1
    assert usage["total_tokens"] == 220
    assert usage["cached_input_tokens"] == 160
    assert usage["cost_usd"] == 2
    assert usage["per_round"]["cost_usd"] == 2
    assert usage["retried_attempts"] == 1
    assert usage["total_tokens_covered_attempts"] == 1
    assert usage["cost_complete_attempts"] == 1
    assert usage["average_agent_seconds"] == 90
    assert usage["total_completion_seconds"] == 120
    assert usage["average_completion_seconds"] == 120


@pytest.mark.parametrize(
    "launch_state", ["never started", "started", "unplaced", "grader unplaced"]
)
async def test_a_launch_that_never_started_leaves_its_replacement_usage_complete(
    client, session, users, launch_state
):
    """A replaced launch with no trial spent nothing unless an agent may have run: one
    started but never placed (no capacity) ran none, so its replacement is whole."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _replaced_slot(
        session, group, tasks[0], reward=0.5, tokens=(200, 160, 20), cost=2
    )
    if launch_state != "never started":
        launch = await session.scalar(
            sa.select(JobSubmission)
            .join(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.job_id == JobSubmission.job_id,
            )
            .where(RunGroupAttemptExecution.attempt_number == 0)
        )
        launch.started_at = FINISHED - timedelta(hours=1)
        if launch_state.endswith("unplaced"):
            # A grader stage without capacity ran its agent first, so it stays partial.
            launch.failure_stage = (
                "grader" if launch_state.startswith("grader") else "agent"
            )
            launch.failure_reason = "placement_no_capacity"
        await session.flush()
    usage = (await _read(client, benchmark)).json()["items"][0]["usage"]
    assert usage["scored_attempts"] == 1
    assert usage["total_tokens"] == 220
    assert usage["cost_usd"] == 2
    # The counted attempt is whole whatever an earlier launch did or did not spend.
    assert usage["total_tokens_covered_attempts"] == 1
    assert usage["cost_complete_attempts"] == 1
    assert usage["retried_attempts"] == 0


def _failed_execution_payload(agent_execution):
    """A failed execution's payload as the result writer stores it, its agent window
    null when the environment failed first (production rows read 2026-11-02)."""
    return {
        "_ge_evidence_authority": "batch_attested",
        "agent_setup": _window(5),
        "agent_execution": agent_execution,
        "environment_setup": None,
        "step_results": None,
        ATTEMPT_FAILURE_KEY: {
            "phase": "agent",
            "code": AGENT_ENVIRONMENT_ERROR,
            "message": "RuntimeError: container exited before the agent started",
            "retryable": True,
        },
        RETAINED_METRICS_KEY: {
            "model_names": [],
            "trajectories": [
                {"name": "sha256-e77350107ec3a286762bd997d__5RmPAHK", "metrics": {}}
            ],
            "known_cost_usd": None,
            "estimated_cost_usd": None,
            "total_trajectories": 1,
            "observed_trajectories": 0,
            "estimated_trajectories": 0,
            "known_prompt_tokens": None,
            "known_completion_tokens": None,
            "known_cached_tokens": None,
            "prompt_tokens_covered_trajectories": 0,
            "completion_tokens_covered_trajectories": 0,
            "cached_tokens_covered_trajectories": 0,
            "cost_usd_covered_trajectories": 0,
        },
    }


@pytest.mark.parametrize("agent_started", [False, True])
async def test_a_predecessor_whose_agent_never_started_leaves_usage_complete(
    client, session, users, agent_started
):
    """A replacement's usage is its own whatever its predecessor spent; a predecessor
    whose agent started is one `retried_attempts`; one that never ran, none."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _replaced_slot(
        session,
        group,
        tasks[0],
        errored=True,
        reward=0.5,
        tokens=(200, 160, 20),
        cost=2,
    )
    predecessor = await session.scalar(
        sa.select(Trial)
        .join(RunGroupAttemptExecution, RunGroupAttemptExecution.job_id == Trial.job_id)
        .where(RunGroupAttemptExecution.attempt_number == 0)
    )
    predecessor.harbor_payload = _failed_execution_payload(
        _window(40) if agent_started else None
    )
    await session.flush()
    usage = (await _read(client, benchmark)).json()["items"][0]["usage"]
    assert usage["scored_attempts"] == 1
    assert usage["total_tokens"] == 220 and usage["cost_usd"] == 2
    assert usage["total_tokens_covered_attempts"] == 1
    assert usage["cost_complete_attempts"] == 1
    assert usage["retried_attempts"] == int(agent_started)


def _stored(root, *receipts):
    """A root's usage as `usage_by_root` stores it (string receipt ids), reduced to its
    counted attempt as `populate_usage` does."""
    stored = {"usage_receipts": list(receipts)}
    return counted_usage(stored, UUID(root))


def _receipt(identity, tokens, cost):
    """One stored receipt entry, in the shape `usage_by_root` writes."""
    return {
        "receipt_trial_id": identity,
        "source_input_tokens": tokens,
        "source_output_tokens": tokens // 10,
        "source_cost_usd": cost,
    }


def test_roots_sharing_an_earlier_attempt_each_count_only_their_own():
    """Two scored roots retried from one shared predecessor add nothing for it."""
    one, two, shared = (str(uuid4()) for _ in range(3))
    usage = aggregate_usage(
        [
            _stored(one, _receipt(shared, 100, 1), _receipt(one, 200, 2)),
            _stored(two, _receipt(shared, 100, 1), _receipt(two, 300, 3)),
        ]
    )
    assert usage.scored_attempts == 2
    assert usage.total_tokens == 550
    assert usage.cost_usd == 5
    assert usage.cost_complete_attempts == 2
    assert usage.retried_attempts == 1


def test_an_unknown_earlier_attempt_does_not_make_the_counted_one_partial():
    """A predecessor with no recorded usage leaves the counted attempt whole."""
    one, shared = str(uuid4()), str(uuid4())
    usage = aggregate_usage(
        [_stored(one, {"receipt_trial_id": shared}, _receipt(one, 100, 1))]
    )
    assert usage.total_tokens == 110
    assert usage.cost_usd == 1
    assert usage.total_tokens_covered_attempts == 1
    assert usage.cost_complete_attempts == 1


def test_total_tokens_preserve_known_input_or_output_without_the_other_category():
    """A missing token category leaves its known counterpart in the partial total."""
    usage = aggregate_usage(
        [
            {"source_input_tokens": 100},
            {"source_input_tokens": 200, "source_output_tokens": 20},
            {"source_output_tokens": 30},
        ]
    )
    assert usage.input_tokens == 300
    assert usage.output_tokens == 50
    assert usage.total_tokens == 350
    assert usage.total_tokens_covered_attempts == 1


def test_per_round_usage_divides_balanced_sample_totals_by_rounds():
    """A multi-round row reports one round's usage, comparable to a 1-round row."""
    usage = aggregate_usage(
        [
            {
                "source_input_tokens": 100,
                "source_output_tokens": 10,
                "source_cost_usd": 1,
                "source_started_at": FINISHED,
                "source_finished_at": FINISHED + timedelta(seconds=60),
            },
            {
                "source_input_tokens": 300,
                "source_output_tokens": 30,
                "source_cost_usd": 3,
                "source_started_at": FINISHED,
                "source_finished_at": FINISHED + timedelta(seconds=120),
            },
        ],
        rounds=2,
    )
    assert usage.rounds == 2
    assert usage.total_tokens == 440
    assert usage.per_round is not None
    assert usage.per_round.input_tokens == 200
    assert usage.per_round.output_tokens == 20
    assert usage.per_round.cached_input_tokens is None
    assert usage.per_round.total_tokens == 220
    assert usage.per_round.cost_usd == 2
    assert usage.per_round.completion_seconds == 90
    assert aggregate_usage([{}], rounds=1).per_round.cost_usd is None
    assert aggregate_usage([]).per_round is None


async def test_the_three_forms_of_the_counted_attempt_split_one_lineage_alike(
    client, session, users
):
    """`split_receipts`, `counted_receipt_sql` and `EARLIER_RECEIPT_TEXT` agree on which
    receipts of a real lineage (stored by `usage_by_root`) are the counted one."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    failed, first = await _trial(
        session, group, tasks[0], reward=None, failed=True, tokens=(100, 80, 10), cost=1
    )
    _, root = await _trial(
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
    stored = (await usage_by_root(session, [root.trial_id]))[root.trial_id]
    counted, earlier = split_receipts(stored["usage_receipts"], str(root.trial_id))
    assert [r["receipt_trial_id"] for r in counted] == [str(root.trial_id)]
    assert earlier == {str(first.trial_id)}

    roots = sa.select(
        sa.literal(root.trial_id).label("root_trial_id"),
        sa.literal(root.job_id).label("root_job_id"),
    ).cte("parity_roots")
    receipts, _ = agent_receipt_lineage(roots)
    in_sql = set(
        await session.scalars(
            sa.select(receipts.c.receipt_trial_id).where(counted_receipt_sql(receipts))
        )
    )
    assert in_sql == {root.trial_id}
    in_text = set(
        await session.scalars(
            sa.text(
                "SELECT CAST(e->>'receipt_trial_id' AS uuid) FROM (SELECT "
                "CAST(:root AS uuid) AS root_trial_id) c, "
                "jsonb_array_elements(CAST(:usage AS jsonb)) e WHERE "
                + EARLIER_RECEIPT_TEXT
            ).bindparams(
                root=str(root.trial_id),
                usage=json.dumps(stored["usage_receipts"]),
            )
        )
    )
    assert in_text == {first.trial_id}
