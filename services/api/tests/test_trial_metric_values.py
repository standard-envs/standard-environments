"""Stored trial metric values: written with the outcomes, kept current by the queue.
Fixtures follow the production writers: ingest rows and `compact_trajectory`."""

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import _benchmark, _group, _trial

from ge_api.db.tables import (
    ScoreRefreshQueue,
    Trial,
    TrialCriterionResult,
    TrialMetricProjection,
    TrialMetricValue,
    TrialReward,
)
from ge_api.services.metric_registry import (
    CriterionInput,
    RewardInput,
    TrialMetricInput,
    extract_metrics,
)
from ge_api.services.score_projection import project_family
from ge_api.services.trace_metrics import (
    EXTRACTOR_VERSION,
    compact_trajectory,
    source_revision,
)

START = "2026-10-20T10:00:00+00:00"


async def _family(session):
    """One benchmark task and its launch group."""
    benchmark, tasks = await _benchmark(session, 1)
    return tasks[0], await _group(session, benchmark, tasks)


async def _values(session, trial) -> dict[str, tuple[float, bool]]:
    """The stored value rows of one trial, keyed by metric."""
    rows = await session.execute(
        sa.select(TrialMetricValue)
        .where(TrialMetricValue.trial_id == trial.trial_id)
        .execution_options(populate_existing=True)
    )
    return {r.metric_key: (r.value, r.complete) for r in rows.scalars()}


def _atif(*names: str) -> dict[str, Any]:
    """An ATIF document with one agent step per tool name."""
    return {
        "schema_version": "ATIF-v1.6",
        "agent": {"name": "codex"},
        "steps": [
            {
                "step_id": i + 1,
                "source": "agent",
                "llm_call_count": 1,
                "tool_calls": [
                    {"tool_call_id": f"c{i}", "function_name": n, "arguments": {}}
                ],
                "metrics": {"prompt_tokens": 5, "completion_tokens": 1},
            }
            for i, n in enumerate(names)
        ],
    }


async def _project(session, job, trial, document: dict[str, Any]) -> None:
    """Save a trace projection the way `save_metrics` binds it to the evidence."""
    await session.refresh(trial)
    session.add(
        TrialMetricProjection(
            trial_id=trial.trial_id,
            source_revision=source_revision(trial, job),
            extractor_version=EXTRACTOR_VERSION,
            document=document,
        )
    )
    await session.flush()


async def test_trial_with_tokens_cost_and_timings_stores_complete_values(
    session, users
):
    """Tokens, cost and phase timings of a finished trial are stored complete."""
    task, group = await _family(session)
    _job, trial = await _trial(
        session, group, task, cost=0.5, tokens=(1000, 250, 40), seconds=90.0
    )
    trial.harbor_payload = {
        **trial.harbor_payload,
        "agent_execution": {
            "started_at": START,
            "finished_at": "2026-10-20T10:01:30+00:00",
        },
        "verifier": {
            "started_at": "2026-10-20T10:01:30+00:00",
            "finished_at": "2026-10-20T10:01:40+00:00",
        },
    }
    await session.flush()
    await project_family(session, task.org, task.name)
    assert await _values(session, trial) == {
        "input_tokens": (1000.0, True),
        "uncached_input_tokens": (750.0, True),
        "cached_tokens": (250.0, True),
        "output_tokens": (40.0, True),
        "cache_hit_rate": (0.25, True),
        "cost_usd": (0.5, True),
        "wall_seconds": (90.0, True),
        "agent_execution_seconds": (90.0, True),
        "output_tokens_per_second": (40 / 90, True),
        "verifier_seconds": (10.0, True),
        "reward:reward": (1.0, True),
        # A scored trial's agent-failure measure is 0, stored beside its usage.
        "agent_failure": (0.0, True),
    }


async def test_trace_projection_landing_after_the_projector_ran_adds_turns(
    session, users
):
    """The projection queues its family, and the next projection stores turns."""
    task, group = await _family(session)
    job, trial = await _trial(session, group, task)
    await project_family(session, task.org, task.name)
    assert "turns" not in await _values(session, trial)
    await session.execute(sa.delete(ScoreRefreshQueue))
    await _project(
        session, job, trial, compact_trajectory(_atif("exec_command", "apply_patch"))
    )
    queued = (
        await session.execute(
            sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
        )
    ).all()
    assert [tuple(r) for r in queued] == [(task.org, task.name)]
    await project_family(session, task.org, task.name)
    values = await _values(session, trial)
    assert values["turns"] == (2.0, True) and values["tool_calls"] == (2.0, True)
    assert values["share_run"] == (0.5, True) and values["share_edit"] == (0.5, True)


async def test_a_trial_with_no_trace_projection_stores_no_trace_rows(session, users):
    """Without a projection, turns and every tool metric stay unrecorded."""
    task, group = await _family(session)
    _job, trial = await _trial(session, group, task, tokens=(10, 0, 5))
    await project_family(session, task.org, task.name)
    values = await _values(session, trial)
    assert {"turns", "tool_calls", "llm_calls", "commands"}.isdisjoint(values)
    assert values["input_tokens"] == (10.0, True)


async def test_a_projection_for_other_evidence_is_not_used(session, users):
    """A projection bound to a different revision describes other evidence."""
    task, group = await _family(session)
    job, trial = await _trial(session, group, task)
    await _project(session, job, trial, compact_trajectory(_atif("apply_patch")))
    await session.execute(
        sa.update(TrialMetricProjection)
        .where(TrialMetricProjection.trial_id == trial.trial_id)
        .values(source_revision="stale")
    )
    await project_family(session, task.org, task.name)
    assert "turns" not in await _values(session, trial)


async def test_criteria_store_the_fraction_and_a_change_queues_the_family(
    session, users
):
    """Three of four criteria passing: 0.75 and not all-pass; a regrade re-queues."""
    task, group = await _family(session)
    _job, trial = await _trial(session, group, task)
    for i in range(4):
        session.add(
            TrialCriterionResult(
                trial_id=trial.trial_id,
                dimension="reward",
                criterion_id=f"c{i}",
                score=1.0 if i < 3 else 0.0,
                weight=1.0,
                passed=i < 3,
                status="scored",
            )
        )
    await session.flush()
    await project_family(session, task.org, task.name)
    values = await _values(session, trial)
    assert values["criterion_pass_fraction"] == (0.75, True)
    assert values["criterion_all_pass"] == (0.0, True)
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(
        sa.update(TrialCriterionResult)
        .where(TrialCriterionResult.criterion_id == "c3")
        .values(score=1.0, passed=True)
    )
    assert (
        await session.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id)))
    ) == 1
    await project_family(session, task.org, task.name)
    assert (await _values(session, trial))["criterion_all_pass"] == (1.0, True)


async def test_a_code_reviews_recall_and_findings_are_stored_as_the_graders_own(
    session, users
):
    """Four recall criteria, three passed, five findings: stored by the grader's own
    names, with no precision or F1 derived from them."""
    task, group = await _family(session)
    _job, trial = await _trial(session, group, task)
    session.add_all(
        [
            TrialReward(
                trial_id=trial.trial_id, dimension="recall", value=0.5, status="scored"
            ),
            TrialReward(
                trial_id=trial.trial_id,
                dimension="findings",
                value=5.0,
                status="scored",
            ),
            *(
                TrialCriterionResult(
                    trial_id=trial.trial_id,
                    dimension="recall",
                    criterion_id=f"bug-{i}",
                    score=1.0 if i < 3 else 0.0,
                    passed=i < 3,
                    status="scored",
                )
                for i in range(4)
            ),
        ]
    )
    await session.flush()
    await project_family(session, task.org, task.name)
    values = await _values(session, trial)
    assert values["reward:recall"] == (0.5, True)
    assert values["reward:findings"] == (5.0, True)
    assert values["criteria_passed:recall"] == (3.0, True)
    assert values["criteria_scored:recall"] == (4.0, True)
    assert "key_precision" not in values and "key_f1" not in values


async def test_gateway_usage_is_a_trial_own_only_in_a_single_trial_job(session, users):
    """Job-scoped usage is shared by the trials of a job, so two trials store none."""
    task, group = await _family(session)
    job, trial = await _trial(session, group, task)
    usage = {"scope": "job", "requests": 17, "failed_requests": 3}
    trial.harbor_payload = {**trial.harbor_payload, "_ge_gateway_usage": usage}
    await session.flush()
    await project_family(session, task.org, task.name)
    assert (await _values(session, trial))["gateway_requests"] == (17.0, True)
    _other_job, sibling = await _trial(session, group, task)
    sibling.job_id = job.job_id
    await session.flush()
    await project_family(session, task.org, task.name)
    assert "gateway_requests" not in await _values(session, trial)


async def test_reprojection_replaces_values_and_drops_ones_no_longer_recorded(
    session, users
):
    """A value that disappears from the source disappears from the table."""
    task, group = await _family(session)
    _job, trial = await _trial(session, group, task, cost=1.0, tokens=(10, 2, 3))
    await project_family(session, task.org, task.name)
    assert (await _values(session, trial))["cost_usd"] == (1.0, True)
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trial.trial_id)
        .values(cost_usd=None, cost_measurement_source=None, n_input_tokens=20)
    )
    await project_family(session, task.org, task.name)
    values = await _values(session, trial)
    assert "cost_usd" not in values and values["input_tokens"] == (20.0, True)


async def test_deleting_a_trial_removes_its_values(session, users):
    """The values cascade with their trial."""
    task, group = await _family(session)
    _job, trial = await _trial(session, group, task, tokens=(10, 0, 5))
    await project_family(session, task.org, task.name)
    assert await _values(session, trial)
    await session.execute(sa.delete(Trial).where(Trial.trial_id == trial.trial_id))
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TrialMetricValue)
            .where(TrialMetricValue.trial_id == trial.trial_id)
        )
    ) == 0


async def test_a_job_without_trials_of_this_family_is_untouched(session, users):
    """Values are only ever written for trials of the projected family."""
    task, group = await _family(session)
    other_task, other_group = await _family(session)
    _job, other = await _trial(session, other_group, other_task, tokens=(1, 0, 1))
    await project_family(session, task.org, task.name)
    assert await _values(session, other) == {}


FIXTURE = Path(__file__).parent / "fixtures" / "trial_metric_parity.json"
PARITY_CASES = json.loads(FIXTURE.read_text())["cases"]


def _wire_input(case: dict[str, Any]) -> TrialMetricInput:
    """The registry input a stored copy of this wire trial would give."""
    trial = case["trial"]
    started = datetime.fromisoformat(trial["started_at"])
    finished = datetime.fromisoformat(trial["finished_at"])
    return TrialMetricInput(
        agent_name=trial["agent_name"],
        n_input_tokens=trial["n_input_tokens"],
        n_cache_tokens=trial["n_cache_tokens"],
        n_output_tokens=trial["n_output_tokens"],
        cost_usd=trial["cost_usd"],
        runtime_seconds=(finished - started).total_seconds(),
        harbor_payload=trial["harbor_payload"],
        job_trial_count=len(set(case["job_trial_ids"])),
        rewards=[
            RewardInput(r["dimension"], r["value"], r["status"])
            for r in trial["rewards"]
        ],
        criteria=[
            CriterionInput(
                c["criterion_id"],
                c["dimension"],
                c["score"],
                c["passed"],
                c["status"],
                c["error"],
            )
            for c in trial["criterion_results"]
        ],
    )


@pytest.mark.parametrize("name", sorted(PARITY_CASES))
def test_registry_reproduces_the_web_derivation_of_the_same_trial(name):
    """Every value the page derives today is stored equal, and every one it leaves
    unrecorded has no row. The recorded values are `projectRunObservability`'s."""
    case = PARITY_CASES[name]
    stored = extract_metrics(_wire_input(case))
    web = {**case["web"]["metrics"], **case["web"]["detail"]}
    for key, expected in web.items():
        value = expected["value"] if isinstance(expected, dict) else expected
        if value is None:
            assert key not in stored, key
            continue
        assert stored[key].value == pytest.approx(value, abs=1e-9), key
        if isinstance(expected, dict):
            assert stored[key].complete == (expected["covered"] == expected["eligible"])


async def test_a_saved_trace_keeps_its_shell_classes_through_the_stored_read(
    session, users
):
    """A projection saved as `save_metrics` writes it moves a read-only shell call
    from run to search on the persisted path, not only in `compact_trajectory`."""
    task, group = await _family(session)
    job, trial = await _trial(session, group, task)
    document = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "codex"},
            "steps": [
                {
                    "step_id": 1,
                    "source": "agent",
                    "llm_call_count": 1,
                    "tool_calls": [
                        {
                            "tool_call_id": "c0",
                            "function_name": "exec_command",
                            "arguments": {"cmd": "rg foo"},
                        }
                    ],
                    "metrics": {"prompt_tokens": 5, "completion_tokens": 1},
                }
            ],
        }
    )
    await _project(session, job, trial, document)
    await project_family(session, task.org, task.name)
    values = await _values(session, trial)
    assert values["share_search"] == (1.0, True)
    assert values["share_run"] == (0.0, True)
