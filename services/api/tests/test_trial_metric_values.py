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


