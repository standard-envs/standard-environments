"""STA-345: agent scoring reaches the persisted trial outcome."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import results


@pytest.mark.parametrize(
    ("kind", "usage", "marker", "value"),
    [
        ("ContentPolicyViolationError", 0, "_ge_score_reason", "refusal"),
        ("AgentSafetyRefusalError", 0, "_ge_attempt_outcome", "failed"),
        ("OutputTokenExceededError", 10, "_ge_budget_zero", True),
        ("AgentTimeoutError", 10, "_ge_timeout_zero", True),
    ],
)
async def test_ingest_records_the_agent_scoring_outcome(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    usage: int,
    marker: str,
    value: str | bool,
) -> None:
    """Persist the score reason or zero marker without miscounting other limits."""

    class TrialCaptured(Exception):
        """Stop before writing the trial to the database."""

    stored: dict[str, Any] = {}

    async def capture(statement: Any) -> None:
        """Capture the PostgreSQL trial upsert built by live ingest."""
        assert isinstance(statement, sa.Insert) and statement.table.name == "trials"
        stored.update(statement.compile(dialect=postgresql.dialect()).params)
        raise TrialCaptured

    writer: Any = SimpleNamespace(
        execute=AsyncMock(return_value=Mock(one_or_none=Mock(return_value=None))),
        scalar=AsyncMock(side_effect=capture),
    )
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    finished = "2026-12-03T12:01:00Z"
    payload = {
        "id": str(uuid4()),
        "finished_at": finished,
        "exception_info": {"exception_type": kind},
        "agent_execution": {"finished_at": finished},
        "agent_result": {
            "n_input_tokens": usage,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "verifier_result": None if usage else {"rewards": {"reward": 0.0}},
        "verifier": {"started_at": "2026-12-03T12:00:00Z"} if usage else None,
    }

    with pytest.raises(TrialCaptured):
        await results.ingest_trial_result(
            writer,
            payload,
            job_id=uuid4(),
            _evidence=results._TrialEvidence(),
            _quality_run=None,
            _judge_env={},
            _gateway_quantizations=(None, None),
            _uses_gateway_route=False,
            _agent_route=(None, False),
            _agent_credential_provider=None,
            _judge_credential_source=None,
            _judge_credential_provider=None,
            _judge_credential_exposed=False,
            _judge_isolation_unproven=False,
            _judge_model_exposed=False,
        )

    projected = stored["harbor_payload"]
    assert projected[marker] == value
    assert ("_ge_timeout_zero" in projected) == (kind == "AgentTimeoutError")
    assert projected["verifier_result"] == payload["verifier_result"]
    if kind != "AgentSafetyRefusalError":
        assert stored["exception_type"] is None
