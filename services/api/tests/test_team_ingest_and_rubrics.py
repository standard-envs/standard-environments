"""STA-1075B tests: team ingest, evolving rubrics, withheld grades, and eval config."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from score_projection_support import NOON, SCORED, A, B, C, D, family_row, reward_row
from session_reads_support import Rows
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, JobTeamSeat, Trial, TrialTeamMember
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import EvaluationConfigurationRead
from ge_api.services import (
    evaluation_config,
    results,
    retained_agent_metadata,
    retained_job_metrics,
    score_projection,
    trial_policy,
    trial_projection,
)
from ge_api.services.evaluation_config import (
    UnrecordedReason,
    evaluate_configuration,
)
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.team_evidence import (
    TeamMemberEvidence,
    TeamUsageSummary,
)
from ge_core.models.credential import CredentialProvider
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.reward_map import DEFAULT_ROW

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
DIGEST_V1 = "sha256:" + "1" * 64
DIGEST_V2 = "sha256:" + "2" * 64
TRACE_DIGEST = "sha256:" + "a" * 64
FINISHED = datetime(2026, 12, 22, 5, 0, tzinfo=UTC)


def _team_payload(
    *,
    trial_id: UUID | None = None,
    rewards: dict[str, float] | None = None,
    reward_valid: bool | None = None,
    seats: dict[str, dict[str, Any]] | None = None,
    rubric_revision: str | None = None,
    grader_task_digest: str | None = None,
    task_digest: str = DIGEST_V1,
    agent_result_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one hosted `team-harness` TrialResult payload matching Roll Call shape."""
    seat_map = seats or {
        "orchestrator": {
            "cli": "claude",
            "model": "claude-opus-5-5",
            "reasoning": "high",
            "exit": 0,
            "trajectory": "orchestrator/trajectory.json",
            "steps": 6,
        },
        "agent1": {
            "cli": "codex",
            "model": "gpt-6.3-astra",
            "reasoning": "high",
            "exit": 0,
            "trajectory": "agent1/trajectory.json",
            "steps": 4,
        },
    }
    verifier_result: dict[str, Any] = {}
    if rewards is not None:
        verifier_result["rewards"] = rewards
    if rubric_revision is not None or grader_task_digest is not None:
        verifier_result["metadata"] = {
            **({"rubric_revision": rubric_revision} if rubric_revision else {}),
            **(
                {"grader_task_digest": grader_task_digest} if grader_task_digest else {}
            ),
        }
    agent_result: dict[str, Any] = {
        "n_input_tokens": 50000,
        "n_cache_tokens": 40000,
        "n_output_tokens": 1200,
        "cost_usd": 0.25,
        "metadata": {"team": {"seats": seat_map}},
    }
    if agent_result_extra:
        agent_result.update(agent_result_extra)
    payload: dict[str, Any] = {
        "id": str(trial_id or uuid4()),
        "task_name": "rex/roll-call",
        "trial_name": "roll-call__t1",
        "_lock_task_digest": task_digest,
        "agent_info": {"name": TEAM_HARNESS, "version": "0.1.0"},
        "agent_result": agent_result,
        "verifier_result": verifier_result or None,
        "exception_info": None,
        "started_at": "2026-12-22T04:55:00Z",
        "finished_at": "2026-12-22T05:00:00Z",
        "config": {
            "schema_version": 1,
            "timeout_multiplier": 1.0,
            "task": {"path": "task"},
            "trials_dir": "jobs/team",
            "agent": {
                "name": None,
                "import_path": "team_harness.harbor:TeamAgent",
                "model_name": None,
            },
            "environment": {
                "type": None,
                "import_path": "team_harness.harbor:TeamEnvironment",
            },
        },
    }
    if reward_valid is not None:
        payload["reward_valid"] = reward_valid
    return payload


class _MockIngestSession:
    """Record SQL inserts/deletes during `ingest_trial_result` without a database."""

    def __init__(self, *, planned_seats: list[JobTeamSeat] | None = None) -> None:
        """Initialize captured writes and optional frozen `JobTeamSeat` rows."""
        self.planned_seats = planned_seats or []
        self.trial_params: dict[str, Any] = {}
        self.trial_update_columns: set[str] = set()
        self.team_members: list[dict[str, Any]] = []
        self.rewards: list[dict[str, Any]] = []
        self.criteria: list[dict[str, Any]] = []
        self.cost_params: dict[str, Any] = {}

    async def execute(
        self, statement: Any, params: list[dict[str, Any]] | None = None
    ) -> Any:
        """Dispatch SELECT/INSERT/DELETE statements and capture inserted rows."""
        if isinstance(statement, sa.Insert):
            table_name = statement.table.name
            if params is not None:
                rows = list(params)
            else:
                compiled = statement.compile(dialect=postgresql.dialect())
                raw_params = dict(compiled.params)
                # Multi-row values insert exposes `_multi_values` on statement.
                multi = getattr(statement, "_multi_values", None)
                if multi:
                    rows = [
                        {
                            (k.key if hasattr(k, "key") else str(k)): (
                                v.value if hasattr(v, "value") else v
                            )
                            for k, v in row.items()
                        }
                        for group in multi
                        for row in group
                    ]
                else:
                    rows = [raw_params]
            if table_name == "trial_team_members":
                self.team_members = rows
            elif table_name == "trial_rewards":
                self.rewards = rows
            elif table_name == "trial_criterion_results":
                self.criteria = rows
            elif table_name == "cost_attribution":
                self.cost_params = rows[0] if rows else {}
            return Mock(one_or_none=Mock(return_value=None))
        return Mock(one_or_none=Mock(return_value=None))

    async def scalar(self, statement: Any) -> Any:
        """Capture `trials` upsert params and update columns; return credential."""
        if isinstance(statement, sa.Insert) and statement.table.name == "trials":
            self.trial_params = dict(
                statement.compile(dialect=postgresql.dialect()).params
            )
            on_conflict = getattr(statement, "_post_values_clause", None)
            update_map = getattr(on_conflict, "update_values_to_set", None) or ()
            self.trial_update_columns = {
                k.name if hasattr(k, "name") else str(k) for k, _ in update_map
            }
            return self.trial_params["credential_source"]
        return None

    async def scalars(self, statement: Any) -> Any:
        """Answer `JobTeamSeat` (honoring job_id) and `TrialReward.dimension` reads."""
        sql = str(statement)
        if "job_team_seats" in sql:
            params = statement.compile(dialect=postgresql.dialect()).params
            wanted = next((v for k, v in params.items() if "job_id" in k), None)
            return [
                r for r in self.planned_seats if wanted is None or r.job_id == wanted
            ]
        if "trial_rewards" in sql:
            return [row["dimension"] for row in self.rewards]
        return []


async def _run_ingest(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    *,
    evidence: results._TrialEvidence,
    planned_seats: list[JobTeamSeat] | None = None,
    job_id: UUID | None = None,
) -> _MockIngestSession:
    """Execute `ingest_trial_result` against `_MockIngestSession`."""
    session = _MockIngestSession(planned_seats=planned_seats)
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        payload,
        job_id=job_id or uuid4(),
        credential_source=CredentialSource.OWNER_KEYS,
        resolve_task_by_digest=False,
        _evidence=evidence,
        _quality_run=None,
        _judge_env={
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "claude-sonnet-5-5",
        },
        _gateway_quantizations=(None, None),
        _uses_gateway_route=False,
        _agent_route=(None, False),
        _agent_credential_provider=None,
        _judge_credential_source=CredentialSource.BYO_OAUTH,
        _judge_credential_provider=CredentialProvider.ANTHROPIC,
        _judge_credential_exposed=False,
        _judge_isolation_unproven=False,
        _judge_model_exposed=False,
    )
    return session


# ---------------------------------------------------------------------------
# 1. Two evolving rubrics (v1 & v2) on the same team task family
# ---------------------------------------------------------------------------


async def test_two_evolving_rubrics_preserve_dimensions_repeated_criteria_and_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ingest rubric v1 and v2 preserving revisions, arbitrary dims, and checks."""
    v1_payload = _team_payload(
        trial_id=A,
        rewards={"reward": 0.75, "communication": 1.0, "quality": 0.5},
        rubric_revision="rubric-v1",
        grader_task_digest=DIGEST_V1,
        task_digest=DIGEST_V1,
    )
    v1_details = {
        "reward": {"score": 0.75, "kind": "programmatic", "criteria": []},
        "communication": {
            "kind": "programmatic",
            "score": 1.0,
            "criteria": [
                {"name": "ack_received", "value": 1.0, "weight": 1.0},
                {"name": "ack_received", "value": 1.0, "weight": 0.5},
            ],
        },
        "quality": {
            "kind": "agent",
            "score": 0.5,
            "criteria": [{"name": "clarity", "value": 0.5, "weight": 2.0}],
        },
    }
    v2_payload = _team_payload(
        trial_id=B,
        rewards={"reward": 0.9, "code_review": 0.8, "release_safety": 1.0},
        rubric_revision="rubric-v2",
        grader_task_digest=DIGEST_V2,
        task_digest=DIGEST_V1,
    )
    v2_details = {
        "reward": {"score": 0.9, "kind": "programmatic", "criteria": []},
        "code_review": {
            "kind": "programmatic",
            "score": 0.8,
            "criteria": [
                {"name": "check_diff", "value": 1.0, "weight": 1.0},
                {"name": "check_diff", "value": 0.6, "weight": 1.0},
            ],
        },
        "release_safety": {
            "kind": "agent",
            "score": 1.0,
            "criteria": [{"name": "no_secret_leak", "value": 1.0, "weight": 3.0}],
        },
    }

    s1 = await _run_ingest(
        monkeypatch,
        v1_payload,
        evidence=results._TrialEvidence(
            authority="batch_attested",
            reward_details=v1_details,
            reward_details_present=True,
            grader_task_digest=DIGEST_V1,
        ),
    )
    s2 = await _run_ingest(
        monkeypatch,
        v2_payload,
        evidence=results._TrialEvidence(
            authority="batch_attested",
            reward_details=v2_details,
            reward_details_present=True,
            grader_task_digest=DIGEST_V2,
        ),
    )

    assert s1.trial_params["rubric_revision"] == "rubric-v1"
    assert s1.trial_params["grader_task_digest"] == DIGEST_V1
    assert s1.trial_params["grade_status"] == "complete"
    assert s2.trial_params["rubric_revision"] == "rubric-v2"
    assert s2.trial_params["grader_task_digest"] == DIGEST_V2
    assert s2.trial_params["grade_status"] == "complete"

    # Both trials kept repeated criterion names distinctly (2x each check name).
    v1_comm = [c for c in s1.criteria if c["dimension"] == "communication"]
    assert len(v1_comm) == 2
    assert len({c["criterion_id"] for c in v1_comm}) == 2
    v2_rev = [c for c in s2.criteria if c["dimension"] == "code_review"]
    assert len(v2_rev) == 2
    assert len({c["criterion_id"] for c in v2_rev}) == 2

    # Score projection preserves both revisions side by side with aggregate reward.
    row1 = family_row(
        trial_id=A,
        job_id=C,
        task_id=D,
        task_version=1,
        task_digest=DIGEST_V1,
        grader_task_digest=DIGEST_V1,
        rubric_revision="rubric-v1",
        grade_status="complete",
        agent_name=TEAM_HARNESS,
        outcome_class="scored",
        authoritative=True,
        counted=True,
        finished_at=NOON,
        from_ungraded=False,
        root_trial_id=A,
        job_eligible=True,
    )
    row2 = family_row(
        trial_id=B,
        job_id=C,
        task_id=D,
        task_version=1,
        task_digest=DIGEST_V1,
        grader_task_digest=DIGEST_V2,
        rubric_revision="rubric-v2",
        grade_status="complete",
        agent_name=TEAM_HARNESS,
        outcome_class="scored",
        authoritative=True,
        counted=True,
        finished_at=NOON,
        from_ungraded=False,
        root_trial_id=B,
        job_eligible=True,
    )
    monkeypatch.setattr(
        score_projection,
        "_load_family",
        AsyncMock(return_value=({A: row1, B: row2}, {}, [row1, row2], [])),
    )
    monkeypatch.setattr(
        score_projection, "reward_rows", AsyncMock(return_value={D: DEFAULT_ROW})
    )
    monkeypatch.setattr(score_projection, "usage_by_root", AsyncMock(return_value={}))
    monkeypatch.setattr(score_projection, "_metric_values", AsyncMock(return_value={}))
    monkeypatch.setattr(score_projection, "input_rows", lambda *_a: {})
    proj_session = SimpleNamespace(
        execute=AsyncMock(
            return_value=Rows(
                [
                    reward_row("reward", 0.75, SCORED, trial_id=A),
                    reward_row("communication", 1.0, SCORED, trial_id=A),
                    reward_row("reward", 0.9, SCORED, trial_id=B),
                    reward_row("release_safety", 1.0, SCORED, trial_id=B),
                ]
            )
        )
    )
    projected = await score_projection.compute_family(
        cast(AsyncSession, proj_session), "rex", "roll-call"
    )
    assert projected.outcomes[A]["score_reward"] == 0.75
    assert projected.outcomes[B]["score_reward"] == 0.9
    assert projected.grades[A]["rubric_revision"] == "rubric-v1"
    assert projected.grades[A]["grader_task_digest"] == DIGEST_V1
    assert projected.grades[B]["rubric_revision"] == "rubric-v2"
    assert projected.grades[B]["grader_task_digest"] == DIGEST_V2


# ---------------------------------------------------------------------------
# 2. Four-way distinction: unassigned vs startup_failed vs withheld vs genuine 0.0
# ---------------------------------------------------------------------------


async def test_four_way_distinction_unassigned_startup_failed_withheld_and_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep unassigned seats, startup failures, withheld grades, and 0.0 apart."""
    job_id = uuid4()
    planned_rows = [
        JobTeamSeat(
            job_id=job_id,
            seat_name="orchestrator",
            role="lead",
            cli="claude",
            model="claude-opus-5-5",
            reasoning="high",
            options={},
        ),
        JobTeamSeat(
            job_id=job_id,
            seat_name="agent_idle",
            role="worker",
            cli="pi",
            model="deepseek-flash",
            reasoning="max",
            options={},
        ),
        JobTeamSeat(
            job_id=job_id,
            seat_name="agent_boot",
            role="worker",
            cli="codex",
            model="gpt-6-luna",
            reasoning="xhigh",
            options={},
        ),
    ]
    observed_members = (
        TeamMemberEvidence(
            seat_name="orchestrator",
            observed_cli="claude-code",
            observed_model="claude-opus-5-5",
            lifecycle_status="completed",
            assigned=True,
            assignment_count=0,
            trajectory_path="agent/orchestrator/trajectory.json",
            n_steps=5,
            trace_digest=TRACE_DIGEST,
        ),
        TeamMemberEvidence(
            seat_name="agent_boot",
            observed_cli="codex",
            observed_model="gpt-6-luna",
            lifecycle_status="startup_failed",
            assigned=False,
            assignment_count=0,
            startup_error="container failed to connect to hub",
        ),
    )

    # Case A: withheld grade (`reward_valid=False`) carrying numeric rewards must NOT
    # persist scored rows or leak as 0.0.
    withheld_payload = _team_payload(
        trial_id=A,
        rewards={"reward": 0.0, "quality": 0.5},
        reward_valid=False,
        rubric_revision="rubric-v2",
    )
    withheld_session = await _run_ingest(
        monkeypatch,
        withheld_payload,
        evidence=results._TrialEvidence(
            authority="batch_attested",
            team_members=observed_members,
            reward_details={"reward": {"score": 0.0, "criteria": []}},
            reward_details_present=True,
        ),
        planned_seats=planned_rows,
        job_id=job_id,
    )
    assert withheld_session.trial_params["grade_status"] == "withheld"
    assert withheld_session.rewards == []
    assert withheld_session.criteria == []
    members_by_seat = {m["seat_name"]: m for m in withheld_session.team_members}
    assert members_by_seat["agent_idle"]["lifecycle_status"] == "unassigned"
    assert members_by_seat["agent_idle"]["assigned"] is False
    assert members_by_seat["agent_idle"]["startup_error"] is None
    assert members_by_seat["agent_boot"]["lifecycle_status"] == "startup_failed"
    assert (
        members_by_seat["agent_boot"]["startup_error"]
        == "container failed to connect to hub"
    )

    # Case B: genuine 0.0 (`reward_valid` absent/True) stays complete and scored 0.0.
    zero_payload = _team_payload(
        trial_id=B,
        rewards={"reward": 0.0, "quality": 0.0},
        rubric_revision="rubric-v2",
    )
    zero_session = await _run_ingest(
        monkeypatch,
        zero_payload,
        evidence=results._TrialEvidence(
            authority="batch_attested",
            team_members=observed_members,
        ),
        planned_seats=planned_rows,
        job_id=job_id,
    )
    assert zero_session.trial_params["grade_status"] == "complete"
    reward_by_dim = {r["dimension"]: r for r in zero_session.rewards}
    assert reward_by_dim["reward"]["status"] == "scored"
    assert reward_by_dim["reward"]["value"] == 0.0

    # Verify score_projection keeps withheld non-scored/ungraded vs genuine 0.0 scored!
    withheld_row = family_row(
        trial_id=A,
        job_id=C,
        task_id=D,
        task_version=1,
        task_digest=DIGEST_V1,
        grader_task_digest=DIGEST_V1,
        rubric_revision="rubric-v2",
        grade_status="withheld",
        agent_name=TEAM_HARNESS,
        outcome_class="unscored",
        authoritative=True,
        counted=False,
        finished_at=NOON,
        from_ungraded=False,
        root_trial_id=A,
        job_eligible=False,
    )
    zero_row = family_row(
        trial_id=B,
        job_id=C,
        task_id=D,
        task_version=1,
        task_digest=DIGEST_V1,
        grader_task_digest=DIGEST_V1,
        rubric_revision="rubric-v2",
        grade_status="complete",
        agent_name=TEAM_HARNESS,
        outcome_class="scored",
        authoritative=True,
        counted=True,
        finished_at=NOON,
        from_ungraded=False,
        root_trial_id=B,
        job_eligible=True,
    )
    monkeypatch.setattr(
        score_projection,
        "_load_family",
        AsyncMock(
            return_value=(
                {A: withheld_row, B: zero_row},
                {},
                [withheld_row, zero_row],
                [],
            )
        ),
    )
    monkeypatch.setattr(
        score_projection, "reward_rows", AsyncMock(return_value={D: DEFAULT_ROW})
    )
    monkeypatch.setattr(score_projection, "usage_by_root", AsyncMock(return_value={}))
    monkeypatch.setattr(score_projection, "_metric_values", AsyncMock(return_value={}))
    monkeypatch.setattr(score_projection, "input_rows", lambda *_a: {})
    proj_session = SimpleNamespace(
        execute=AsyncMock(
            return_value=Rows([reward_row("reward", 0.0, SCORED, trial_id=B)])
        )
    )
    projected = await score_projection.compute_family(
        cast(AsyncSession, proj_session), "rex", "roll-call"
    )
    assert projected.outcomes[A]["score_reward"] is None
    assert projected.outcomes[A]["display_reward"] is None
    assert projected.outcomes[A]["solved"] is None
    assert projected.outcomes[A]["eligible"] is False
    assert projected.outcomes[A]["ungraded"] is True
    assert projected.grades[A]["status"] == "withheld"
    assert projected.grades[A]["counted"] is False

    assert projected.outcomes[B]["score_reward"] == 0.0
    assert projected.outcomes[B]["solved"] is False
    assert projected.outcomes[B]["eligible"] is True
    assert projected.grades[B]["status"] == "scored"
    assert projected.grades[B]["reward"] == 0.0

    # Verify SQL `complete_grade` predicate guards `grade_status` NULL-safely.
    compiled_sql = str(
        sa.select(Trial.trial_id)
        .where(trial_policy.complete_grade(Trial))
        .compile(dialect=postgresql.dialect())
    )
    assert "grade_status IS DISTINCT FROM" in compiled_sql


# ---------------------------------------------------------------------------
# 3. Hosted team-harness evaluation_config stability, distinctness & parity
# ---------------------------------------------------------------------------


def test_team_harness_evaluation_config_stability_and_distinctness() -> None:
    """Same lineup produces identical digest across rounds; seat changes move it."""
    judge_kwargs: dict[str, Any] = {
        "credential_source": CredentialSource.OWNER_KEYS,
        "judge_env": {
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "claude-sonnet-5-5",
        },
        "judge_credential_source": CredentialSource.BYO_OAUTH,
        "judge_credential_provider": CredentialProvider.ANTHROPIC,
    }
    seats_round_1 = {
        "orchestrator": {
            "cli": "claude",
            "model": "claude-opus-5-5",
            "reasoning": "high",
        },
        "agent1": {"cli": "codex", "model": "gpt-6.3-astra", "reasoning": "high"},
    }
    # Different insertion order across rounds must hash identically.
    seats_round_2 = {
        "agent1": {"cli": "codex", "model": "gpt-6.3-astra", "reasoning": "high"},
        "orchestrator": {
            "cli": "claude",
            "model": "claude-opus-5-5",
            "reasoning": "high",
        },
    }
    r1 = evaluate_configuration(_team_payload(seats=seats_round_1), **judge_kwargs)
    r2 = evaluate_configuration(_team_payload(seats=seats_round_2), **judge_kwargs)
    assert not isinstance(r1, UnrecordedReason)
    assert not isinstance(r2, UnrecordedReason)
    doc1, digest1 = r1
    doc2, digest2 = r2
    assert digest1 == digest2
    assert doc1 == doc2
    assert doc1["harness"] == TEAM_HARNESS
    assert doc1["model_provider"] == TEAM_HARNESS
    assert doc1["judge"]["backend"] == "claude-code"

    # Must validate through EvaluationConfigurationRead and public_configuration.
    validated = EvaluationConfigurationRead.model_validate({"digest": digest1, **doc1})
    assert validated.harness == TEAM_HARNESS
    pub = public_configuration(
        doc1, [{"judge": doc1["judge"], "trial_count": 2}], levels=()
    )
    assert pub.harness == TEAM_HARNESS

    # Changing a seat's model, CLI, or reasoning changes the digest.
    for mutated in (
        {
            **seats_round_1,
            "agent1": {
                "cli": "codex",
                "model": "gpt-6-luna",
                "reasoning": "high",
            },
        },
        {
            **seats_round_1,
            "agent1": {
                "cli": "claude",
                "model": "gpt-6.3-astra",
                "reasoning": "high",
            },
        },
        {
            **seats_round_1,
            "agent1": {
                "cli": "codex",
                "model": "gpt-6.3-astra",
                "reasoning": "low",
            },
        },
    ):
        changed = evaluate_configuration(_team_payload(seats=mutated), **judge_kwargs)
        assert not isinstance(changed, UnrecordedReason)
        assert changed[1] != digest1

    # Missing seat roster fails closed.
    empty = evaluate_configuration(
        {
            "agent_info": {"name": TEAM_HARNESS, "version": "0.1.0"},
            "agent_result": {"metadata": {"team": {"seats": {}}}},
        },
        **judge_kwargs,
    )
    assert empty is UnrecordedReason.NO_MODEL_INFO


def test_single_agent_golden_digest_unchanged() -> None:
    """Adding team-harness does not shift single-agent evaluation digests."""
    single_payload = {
        "agent_info": {
            "name": "codex",
            "version": "0.12.0",
            "model_info": {"name": "gpt-6.3-astra", "provider": "openai"},
        },
        "config": {
            "agent": {"name": "codex", "model_name": "openai/gpt-6.3-astra"},
            "environment": {"type": "docker"},
        },
    }
    evaluated = evaluate_configuration(
        single_payload,
        credential_source=CredentialSource.BYO_API_KEY,
        judge_env={},
    )
    assert not isinstance(evaluated, UnrecordedReason)
    doc, digest = evaluated
    assert doc["harness"] == "codex"
    assert doc["model_provider"] == "openai"
    assert doc["model_name"] == "gpt-6.3-astra"
    assert digest == evaluation_config.round_identity_digest(doc)


# ---------------------------------------------------------------------------
# 4. Retained usage folding without double-counting
# ---------------------------------------------------------------------------


async def test_team_retained_usage_folds_without_double_counting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Team seat trajectories are discovered cleanly and never summed twice."""
    trial_dir = tmp_path / "team__1"
    for seat, prompt, comp, cost in (
        ("orchestrator", 1000, 100, 0.05),
        ("agent1", 2000, 200, 0.10),
    ):
        path = trial_dir / "agent" / seat / "trajectory.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "schema_version": "ATIF-v1.7",
                    "agent": {
                        "name": "claude-code",
                        "version": "2.1.0",
                        "model_name": "claude-opus-5-5",
                    },
                    "steps": [{"step_id": 1, "source": "agent", "message": "hi"}],
                    "final_metrics": {
                        "total_prompt_tokens": prompt,
                        "total_cached_tokens": 500,
                        "total_completion_tokens": comp,
                        "total_cost_usd": cost,
                    },
                }
            )
        )
    summary, _efforts, _agent = (
        retained_agent_metadata._collect_retained_agent_evidence(trial_dir)
    )
    assert summary is not None
    assert summary["total_trajectories"] == 2
    assert summary["known_prompt_tokens"] == 3000
    assert summary["known_completion_tokens"] == 300
    assert [t["name"] for t in summary["trajectories"]] == ["agent1", "orchestrator"]

    payload = _team_payload()
    assert retained_job_metrics.harbor_inventory_matches(payload, summary) is True

    # When agent_result already carries totals, hub usage.json must NOT be added on top!
    s_with_harbor = await _run_ingest(
        monkeypatch,
        payload,
        evidence=results._TrialEvidence(
            authority="batch_attested",
            retained_metrics=summary,
            team_usage=TeamUsageSummary(
                n_input_tokens=99999,
                n_cache_tokens=88888,
                n_output_tokens=7777,
                cost_usd=9.99,
            ),
        ),
    )
    assert s_with_harbor.trial_params["n_input_tokens"] == 50000
    assert s_with_harbor.trial_params["cost_usd"] == 0.25

    # When agent_result omits totals, hub usage.json fills missing totals cleanly.
    no_totals_payload = _team_payload(
        agent_result_extra={
            "n_input_tokens": None,
            "n_cache_tokens": None,
            "n_output_tokens": None,
            "cost_usd": None,
        }
    )
    s_fallback = await _run_ingest(
        monkeypatch,
        no_totals_payload,
        evidence=results._TrialEvidence(
            authority="batch_attested",
            team_usage=TeamUsageSummary(
                n_input_tokens=12345,
                n_cache_tokens=6000,
                n_output_tokens=456,
                cost_usd=0.42,
            ),
        ),
    )
    assert s_fallback.trial_params["n_input_tokens"] == 12345
    assert s_fallback.trial_params["n_cache_tokens"] == 6000
    assert s_fallback.trial_params["n_output_tokens"] == 456
    assert s_fallback.trial_params["cost_usd"] == 0.42


# ---------------------------------------------------------------------------
# 5. TrialDetail projection, startup_error redaction & zero non-team queries
# ---------------------------------------------------------------------------


async def test_trial_detail_projects_team_members_rubric_and_redacts_startup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Team TrialDetail exposes members/rubric/status and redacts startup_error."""
    trial_id = uuid4()
    job_id = uuid4()
    trial = Trial(
        trial_id=trial_id,
        job_id=job_id,
        trial_name="roll-call__t1",
        trial_uri="file:///home/op/roll-call__t1",
        task_id=None,
        task_name="rex/roll-call",
        agent_name=TEAM_HARNESS,
        agent_version="0.1.0",
        credential_source=CredentialSource.OWNER_KEYS,
        submitted_by=OWNER.user_id,
        owner_only=False,
        finished_at=FINISHED,
        grader_task_digest=DIGEST_V2,
        rubric_revision="rubric-v2",
        grade_status="withheld",
        harbor_payload={"agent_result": {"n_output_tokens": 50}},
    )
    member_rows = [
        TrialTeamMember(
            trial_id=trial_id,
            seat_name="agent_boot",
            role="worker",
            planned_cli="codex",
            planned_model="gpt-6-luna",
            lifecycle_status="startup_failed",
            assigned=False,
            assignment_count=0,
            startup_error="internal host /srv/secret path failed",
        ),
        TrialTeamMember(
            trial_id=trial_id,
            seat_name="agent_idle",
            role="worker",
            planned_cli="pi",
            planned_model="deepseek-flash",
            lifecycle_status="unassigned",
            assigned=False,
            assignment_count=0,
        ),
    ]
    job = JobSubmission(job_id=job_id, output_dir="gs://out/job")

    def make_session() -> Any:
        """Build a mocked AsyncSession for `load_trial_detail`."""
        return cast(
            AsyncSession,
            SimpleNamespace(
                scalar=AsyncMock(side_effect=[trial]),
                scalars=AsyncMock(side_effect=[[], [], [], member_rows]),
                execute=AsyncMock(
                    return_value=SimpleNamespace(one_or_none=lambda: None)
                ),
                get=AsyncMock(return_value=job),
            ),
        )

    monkeypatch.setattr(trial_projection, "reward_rows", AsyncMock(return_value={}))
    monkeypatch.setattr(
        trial_projection, "trial_preference", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        trial_projection, "judge_selectors_for_jobs", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        trial_projection, "agent_phase_source", AsyncMock(return_value=None)
    )

    owner_detail = await trial_projection.load_trial_detail(
        make_session(), OWNER, cast(Any, None), trial_id, grading_actions=False
    )
    assert owner_detail.rubric_revision == "rubric-v2"
    assert owner_detail.grader_task_digest == DIGEST_V2
    assert owner_detail.grade_status == "withheld"
    assert owner_detail.reward is None
    assert owner_detail.solved is None
    assert len(owner_detail.team_members) == 2
    assert (
        owner_detail.team_members[0].startup_error
        == "internal host /srv/secret path failed"
    )
    assert owner_detail.team_members[1].lifecycle_status == "unassigned"

    stranger_detail = await trial_projection.load_trial_detail(
        make_session(), STRANGER, cast(Any, None), trial_id, grading_actions=False
    )
    assert stranger_detail.redacted is True
    assert stranger_detail.team_members[0].lifecycle_status == "startup_failed"
    assert stranger_detail.team_members[0].startup_error is None

    # Non-team trial issues NO TrialTeamMember query (only 3 scalars calls, not 4!).
    plain_trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="plain__t1",
        task_id=None,
        task_name="acme/plain",
        agent_name="codex",
        credential_source=CredentialSource.OWNER_KEYS,
        submitted_by=OWNER.user_id,
        owner_only=False,
        finished_at=FINISHED,
        harbor_payload={},
    )
    plain_session = cast(
        AsyncSession,
        SimpleNamespace(
            scalar=AsyncMock(side_effect=[plain_trial, None]),
            scalars=AsyncMock(side_effect=[[], [], []]),
            execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: None)),
            get=AsyncMock(return_value=job),
        ),
    )
    plain_detail = await trial_projection.load_trial_detail(
        plain_session,
        OWNER,
        cast(Any, None),
        plain_trial.trial_id,
        grading_actions=False,
    )
    assert plain_detail.team_members == []
    assert plain_session.scalars.await_count == 3


# ---------------------------------------------------------------------------
# 6. Regression guards for local review findings
# ---------------------------------------------------------------------------


async def test_local_review_regression_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify member preservation, lock-first rubric precedence, and grade scoping."""
    # Finding 1: re-ingest without hub/payload seats skips deleting TrialTeamMember.
    deletes: list[str] = []

    class _TrackingSession(_MockIngestSession):
        """Record deleted tables in addition to inserted rows."""

        async def execute(
            self, statement: Any, params: list[dict[str, Any]] | None = None
        ) -> Any:
            """Track DELETE targets before delegating."""
            if isinstance(statement, sa.Delete):
                deletes.append(statement.table.name)
            return await super().execute(statement, params)

    job_id = uuid4()
    bare_payload = _team_payload(trial_id=A, rewards={"reward": 0.5})
    bare_payload["agent_result"] = {"n_input_tokens": 100, "n_output_tokens": 20}
    session = _TrackingSession(
        planned_seats=[
            JobTeamSeat(
                job_id=job_id,
                seat_name="orchestrator",
                cli="claude",
                model="claude-opus-5-5",
                options={},
            )
        ]
    )
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        bare_payload,
        job_id=job_id,
        credential_source=CredentialSource.OWNER_KEYS,
        resolve_task_by_digest=False,
        _evidence=results._TrialEvidence(authority="batch_attested"),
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
    assert "trial_team_members" not in deletes
    assert session.team_members == []

    # Finding 2 & 6: lock.json wins over forged payload via _read_trial_results.
    trial_dir = tmp_path / "roll-call__t2"
    trial_dir.mkdir(parents=True)
    forged_payload = _team_payload(
        trial_id=B,
        rewards={"reward": 1.0},
        rubric_revision="forged-rev",
        grader_task_digest=DIGEST_V2,
    )
    (trial_dir / "result.json").write_text(json.dumps(forged_payload))
    (trial_dir / "lock.json").write_text(
        json.dumps(
            {
                "task": {"digest": DIGEST_V1},
                "rubric_revision": 3,
                "verifier": {"rubric_revision": "lock-rev-7"},
            }
        )
    )
    [candidate] = results._read_trial_results(tmp_path).candidates
    assert isinstance(candidate.result, dict)
    lock_session = await _run_ingest(
        monkeypatch,
        candidate.result,
        evidence=candidate.evidence,
    )
    assert lock_session.trial_params["grader_task_digest"] == DIGEST_V1
    assert lock_session.trial_params["rubric_revision"] == "lock-rev-7"

    # Explicit-only rubric_revision: stays None when neither lock nor verifier sets one.
    no_rev_session = await _run_ingest(
        monkeypatch,
        _team_payload(trial_id=B, rewards={"reward": 1.0}),
        evidence=results._TrialEvidence(
            authority="batch_attested", grader_task_digest=DIGEST_V1
        ),
    )
    assert no_rev_session.trial_params["grader_task_digest"] == DIGEST_V1
    assert no_rev_session.trial_params["rubric_revision"] is None

    # Partial replay without verifier_result preserves grade_status and rubric cols!
    partial_replay = _team_payload(trial_id=A, rewards=None)
    partial_session = await _run_ingest(
        monkeypatch,
        partial_replay,
        evidence=results._TrialEvidence(authority="batch_attested"),
    )
    assert "grade_status" not in partial_session.trial_update_columns
    assert "grader_task_digest" not in partial_session.trial_update_columns
    assert "rubric_revision" not in partial_session.trial_update_columns

    # Authoritative reward map updates grade_status and rubric cols on conflict.
    auth_session = await _run_ingest(
        monkeypatch,
        _team_payload(trial_id=A, rewards={"reward": 1.0}),
        evidence=results._TrialEvidence(authority="batch_attested"),
    )
    assert "grade_status" in auth_session.trial_update_columns
    assert "grader_task_digest" in auth_session.trial_update_columns
    assert "rubric_revision" in auth_session.trial_update_columns

    # Missing or symlinked expected seat traces keep total_trajectories honest!
    partial_team_dir = tmp_path / "team_missing_seat"
    (partial_team_dir / "agent" / "orchestrator").mkdir(parents=True)
    (partial_team_dir / "agent" / "orchestrator" / "trajectory.json").write_text(
        json.dumps(
            {
                "agent": {
                    "name": "claude-code",
                    "version": "2.1.0",
                    "model_name": "claude-opus-5-5",
                },
                "steps": [{"step_id": 1, "source": "agent", "message": "ok"}],
                "final_metrics": {
                    "total_prompt_tokens": 100,
                    "total_cached_tokens": 20,
                    "total_completion_tokens": 10,
                    "total_cost_usd": 0.1,
                },
            }
        )
    )
    # agent1 declared in result.json but missing on disk; agent2 is a symlinked trace.
    outside_trace = tmp_path / "outside_trace.json"
    outside_trace.write_text(json.dumps({"steps": []}))
    (partial_team_dir / "agent" / "agent2").mkdir(parents=True)
    (partial_team_dir / "agent" / "agent2" / "trajectory.json").symlink_to(
        outside_trace
    )
    (partial_team_dir / "result.json").write_text(
        json.dumps(
            _team_payload(
                seats={
                    "orchestrator": {
                        "cli": "claude",
                        "model": "claude-opus-5-5",
                        "trajectory": "orchestrator/trajectory.json",
                    },
                    "agent1": {
                        "cli": "codex",
                        "model": "gpt-6-luna",
                        "trajectory": "agent1/trajectory.json",
                    },
                }
            )
        )
    )
    partial_summary, _, _ = retained_agent_metadata._collect_retained_agent_evidence(
        partial_team_dir
    )
    assert partial_summary is not None
    assert partial_summary["total_trajectories"] == 3
    assert partial_summary["observed_trajectories"] == 1
    assert retained_agent_metadata.collect_atif_final_metrics(partial_team_dir) is None

    # trial_policy.outcome_class excludes both withheld and incomplete from scored.
    oc_sql = str(
        sa.select(
            trial_policy.outcome_class(
                Trial, errored=sa.literal(False), scored=sa.literal(True)
            )
        ).compile(dialect=postgresql.dialect())
    )
    assert "grade_status IS DISTINCT FROM" in oc_sql
    assert oc_sql.count("grade_status IS DISTINCT FROM") >= 2

    # Harbor placeholder 0.0 cost clears before adopting priced hub usage.json cost.
    placeholder_payload = _team_payload(
        trial_id=B,
        rewards={"reward": 1.0},
        agent_result_extra={"cost_usd": 0.0},
    )
    ph_session = await _run_ingest(
        monkeypatch,
        placeholder_payload,
        evidence=results._TrialEvidence(
            authority="batch_attested",
            retained_metrics={
                "total_trajectories": 2,
                "observed_trajectories": 2,
                "cost_usd_covered_trajectories": 0,
                "trajectories": [],
            },
            team_usage=TeamUsageSummary(cost_usd=0.63),
        ),
    )
    assert ph_session.trial_params["cost_usd"] == 0.63

    # Trace-less team run keeps 1-context fallback in harbor_inventory_matches.
    traceless = _team_payload(
        seats={
            "orchestrator": {"cli": "claude", "model": "claude-opus-5-5"},
            "agent1": {"cli": "codex", "model": "gpt-6-luna"},
        }
    )
    assert (
        retained_job_metrics.harbor_inventory_matches(
            traceless, {"total_trajectories": 1}
        )
        is True
    )

    # Non-scripted seat with omitted model (fixed command) is admitted by eval config.
    omitted_model_eval = evaluate_configuration(
        _team_payload(
            seats={
                "orchestrator": {"cli": "claude", "model": "claude-opus-5-5"},
                "runner": {"cli": "codex", "model": None},
            }
        ),
        credential_source=CredentialSource.OWNER_KEYS,
        judge_env={},
    )
    assert not isinstance(omitted_model_eval, UnrecordedReason)

    # Colliding normalized seat names ("agent1" vs " agent1 ") fail closed.
    colliding_seats = evaluate_configuration(
        _team_payload(
            seats={
                "agent1": {"cli": "codex", "model": "gpt-6-luna"},
                " agent1 ": {"cli": "claude", "model": "claude-opus-5-5"},
            }
        ),
        credential_source=CredentialSource.OWNER_KEYS,
        judge_env={},
    )
    assert colliding_seats is UnrecordedReason.MODEL_IDENTITY_UNPROVEN
    assert (
        evaluate_configuration(
            _team_payload(),
            credential_source=CredentialSource.OWNER_KEYS,
            judge_env={},
            team_seats={
                "agent1": {"cli": "codex", "model": "gpt-6-luna"},
                " agent1 ": {"cli": "claude", "model": "claude-opus-5-5"},
            },
        )
        is UnrecordedReason.MODEL_IDENTITY_UNPROVEN
    )

    # score_projection._grade_status preserves "incomplete" even with a primary row.
    assert (
        score_projection._grade_status(
            [reward_row("reward", 0.5, SCORED)], "incomplete"
        )
        == "incomplete"
    )

    # Finding 3: non-team incomplete/errored trial without rewards emits no TrialGrade.
    plain_err = family_row(
        trial_id=A,
        job_id=C,
        task_id=D,
        task_version=1,
        task_digest=DIGEST_V1,
        grade_status="errored",
        agent_name="codex",
        outcome_class="void",
        authoritative=True,
        counted=False,
        finished_at=NOON,
        from_ungraded=True,
        root_trial_id=A,
        job_eligible=False,
    )
    monkeypatch.setattr(
        score_projection,
        "_load_family",
        AsyncMock(return_value=({}, {A: plain_err}, [plain_err], [])),
    )
    monkeypatch.setattr(
        score_projection, "reward_rows", AsyncMock(return_value={D: DEFAULT_ROW})
    )
    monkeypatch.setattr(score_projection, "usage_by_root", AsyncMock(return_value={}))
    monkeypatch.setattr(score_projection, "_metric_values", AsyncMock(return_value={}))
    monkeypatch.setattr(score_projection, "input_rows", lambda *_a: {})
    proj = await score_projection.compute_family(
        cast(
            AsyncSession,
            SimpleNamespace(execute=AsyncMock(return_value=Rows([]))),
        ),
        "acme",
        "plain",
    )
    assert A not in proj.grades

    # Finding 5: colliding scrubbed seat names raise ValueError before insert.
    with pytest.raises(ValueError, match="collide"):
        await results._ingest_team_members(
            cast(AsyncSession, _MockIngestSession()),
            A,
            (
                TeamMemberEvidence(
                    seat_name="secret-a",
                    trajectory_path="agent/secret-a/trajectory.json",
                ),
                TeamMemberEvidence(
                    seat_name="secret-b",
                    trajectory_path="agent/secret-b/trajectory.json",
                ),
            ),
            scrub=lambda text: "[redacted]" if "secret-" in text else text,
        )

    # Finding 7: partial token totals from Harbor/ATIF do not mix with hub usage.
    partial_payload = _team_payload(
        trial_id=B,
        agent_result_extra={
            "n_input_tokens": 500,
            "n_cache_tokens": None,
            "n_output_tokens": None,
            "cost_usd": None,
        },
    )
    s_no_mix = await _run_ingest(
        monkeypatch,
        partial_payload,
        evidence=results._TrialEvidence(
            authority="batch_attested",
            team_usage=TeamUsageSummary(
                n_input_tokens=9999,
                n_cache_tokens=4000,
                n_output_tokens=777,
                cost_usd=0.33,
            ),
        ),
    )
    assert s_no_mix.trial_params["n_input_tokens"] == 500
    assert s_no_mix.trial_params["n_output_tokens"] is None
