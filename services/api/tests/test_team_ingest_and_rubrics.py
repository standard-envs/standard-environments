"""STA-1075B tests: team projection, rubrics, withheld policy, and eval config."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from score_projection_support import NOON, SCORED, A, B, C, D, family_row, reward_row
from session_reads_support import Rows
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Trial, TrialTeamMember
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import EvaluationConfigurationRead
from ge_api.services import (
    evaluation_config,
    retained_agent_metadata,
    retained_job_metrics,
    runs,
    score_projection,
    trial_policy,
    trial_projection,
)
from ge_api.services.evaluation_config import (
    UnrecordedReason,
    evaluate_configuration,
)
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.reward_details import parse_reward_details
from ge_core.models.credential import CredentialProvider
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.reward_map import DEFAULT_ROW

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
DIGEST_V1 = "sha256:" + "1" * 64
DIGEST_V2 = "sha256:" + "2" * 64
FINISHED = datetime(2026, 12, 22, 5, 0, tzinfo=UTC)


def _team_payload(
    *,
    trial_id: UUID | None = None,
    seats: dict[str, dict[str, Any]] | None = None,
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
    return {
        "id": str(trial_id or uuid4()),
        "task_name": "rex/roll-call",
        "trial_name": "roll-call__t1",
        "_lock_task_digest": DIGEST_V1,
        "agent_info": {"name": TEAM_HARNESS, "version": "0.1.0"},
        "agent_result": {
            "n_input_tokens": 50000,
            "n_cache_tokens": 40000,
            "n_output_tokens": 1200,
            "cost_usd": 0.25,
            "metadata": {"team": {"seats": seat_map}},
        },
        "verifier_result": None,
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


async def test_two_evolving_rubrics_projection_and_repeated_criteria(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two evolving rubrics preserve revisions, arbitrary dims, and repeated checks."""
    v1_rows = parse_reward_details(
        {
            "communication": {
                "kind": "programmatic",
                "score": 1.0,
                "criteria": [
                    {"name": "ack_received", "value": 1.0, "weight": 1.0},
                    {"name": "ack_received", "value": 1.0, "weight": 0.5},
                ],
            }
        },
        keep_repeated_names=True,
    )
    v2_rows = parse_reward_details(
        {
            "code_review": {
                "kind": "programmatic",
                "score": 0.8,
                "criteria": [
                    {"name": "check_diff", "value": 1.0, "weight": 1.0},
                    {"name": "check_diff", "value": 0.6, "weight": 1.0},
                ],
            }
        },
        keep_repeated_names=True,
    )
    assert len(v1_rows) == 2 and len({r.criterion_id for r in v1_rows}) == 2
    assert len(v2_rows) == 2 and len({r.criterion_id for r in v2_rows}) == 2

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


async def test_withheld_incomplete_and_genuine_zero_projection_and_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Withheld/incomplete grades stay unscored while genuine 0.0 stays scored."""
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

    # Non-team errored trial without rewards emits no TrialGrade row.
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
    proj_plain = await score_projection.compute_family(
        cast(AsyncSession, SimpleNamespace(execute=AsyncMock(return_value=Rows([])))),
        "acme",
        "plain",
    )
    assert A not in proj_plain.grades

    # _grade_status preserves "incomplete" and "errored" even with a primary reward row.
    assert (
        score_projection._grade_status(
            [reward_row("reward", 0.5, SCORED)], "incomplete"
        )
        == "incomplete"
    )
    assert (
        score_projection._grade_status([reward_row("reward", 1.0, SCORED)], "errored")
        == "errored"
    )

    # Errored grade_status with a scored primary reward row stays unscored and errored.
    errored_scored_row = family_row(
        trial_id=A,
        job_id=C,
        task_id=D,
        task_version=1,
        task_digest=DIGEST_V1,
        grade_status="errored",
        agent_name=TEAM_HARNESS,
        outcome_class="scored",
        authoritative=True,
        counted=False,
        finished_at=NOON,
        from_ungraded=False,
        root_trial_id=A,
        job_eligible=False,
    )
    monkeypatch.setattr(
        score_projection,
        "_load_family",
        AsyncMock(return_value=({A: errored_scored_row}, {}, [errored_scored_row], [])),
    )
    proj_err_scored = await score_projection.compute_family(
        cast(
            AsyncSession,
            SimpleNamespace(
                execute=AsyncMock(
                    return_value=Rows([reward_row("reward", 1.0, SCORED, trial_id=A)])
                )
            ),
        ),
        "rex",
        "roll-call",
    )
    assert proj_err_scored.outcomes[A]["outcome_class"] == "unscored"
    assert proj_err_scored.outcomes[A]["score_reward"] is None
    assert proj_err_scored.outcomes[A]["display_reward"] is None
    assert proj_err_scored.outcomes[A]["solved"] is None
    assert proj_err_scored.outcomes[A]["eligible"] is False
    assert proj_err_scored.outcomes[A]["ungraded"] is True
    assert proj_err_scored.grades[A]["status"] == "errored"
    assert proj_err_scored.grades[A]["reward"] is None
    assert proj_err_scored.grades[A]["counted"] is False

    # SQL predicates guard grade_status NULL-safely for withheld, incomplete, errored.
    cg_sql = str(
        sa.select(Trial.trial_id)
        .where(trial_policy.complete_grade(Trial))
        .compile(dialect=postgresql.dialect())
    )
    assert cg_sql.count("grade_status IS DISTINCT FROM") == 3
    oc_sql = str(
        sa.select(
            trial_policy.outcome_class(
                Trial, errored=sa.literal(False), scored=sa.literal(True)
            )
        ).compile(dialect=postgresql.dialect())
    )
    assert oc_sql.count("grade_status IS DISTINCT FROM") == 3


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
    seats_r1 = {
        "orchestrator": {
            "cli": "claude",
            "model": "claude-opus-5-5",
            "reasoning": "high",
        },
        "agent1": {"cli": "codex", "model": "gpt-6.3-astra", "reasoning": "high"},
    }
    seats_r2 = {
        "agent1": {"cli": "codex", "model": "gpt-6.3-astra", "reasoning": "high"},
        "orchestrator": {
            "cli": "claude",
            "model": "claude-opus-5-5",
            "reasoning": "high",
        },
    }
    # Omitting trusted frozen team_seats fails closed even when artifact seats exist.
    assert (
        evaluate_configuration(_team_payload(seats=seats_r1), **judge_kwargs)
        is UnrecordedReason.NO_MODEL_INFO
    )
    r1 = evaluate_configuration(
        _team_payload(seats=seats_r1), team_seats=seats_r1, **judge_kwargs
    )
    r2 = evaluate_configuration(
        _team_payload(seats=seats_r2), team_seats=seats_r2, **judge_kwargs
    )
    assert not isinstance(r1, UnrecordedReason)
    assert not isinstance(r2, UnrecordedReason)
    doc1, digest1 = r1
    doc2, digest2 = r2
    assert digest1 == digest2 and doc1 == doc2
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

    for mutated in (
        {
            **seats_r1,
            "agent1": {"cli": "codex", "model": "gpt-6-luna", "reasoning": "high"},
        },
        {
            **seats_r1,
            "agent1": {"cli": "claude", "model": "gpt-6.3-astra", "reasoning": "high"},
        },
        {
            **seats_r1,
            "agent1": {"cli": "codex", "model": "gpt-6.3-astra", "reasoning": "low"},
        },
    ):
        changed = evaluate_configuration(
            _team_payload(seats=mutated), team_seats=mutated, **judge_kwargs
        )
        assert not isinstance(changed, UnrecordedReason)
        assert changed[1] != digest1

    # Omitted model on non-scripted fixed-command seat is admitted when frozen.
    omitted_seats = {
        "orchestrator": {"cli": "claude", "model": "claude-opus-5-5"},
        "runner": {"cli": "codex", "model": None},
    }
    omitted = evaluate_configuration(
        _team_payload(seats=omitted_seats),
        credential_source=CredentialSource.OWNER_KEYS,
        judge_env={},
        team_seats=omitted_seats,
    )
    assert not isinstance(omitted, UnrecordedReason)

    # Empty seat roster and colliding normalized seat names fail closed.
    empty = evaluate_configuration(
        {
            "agent_info": {"name": TEAM_HARNESS, "version": "0.1.0"},
            "agent_result": {"metadata": {"team": {"seats": {}}}},
        },
        team_seats={},
        **judge_kwargs,
    )
    assert empty is UnrecordedReason.NO_MODEL_INFO

    colliding = {
        "agent1": {"cli": "codex", "model": "gpt-6-luna"},
        " agent1 ": {"cli": "claude", "model": "claude-opus-5-5"},
    }
    assert (
        evaluate_configuration(
            _team_payload(),
            credential_source=CredentialSource.OWNER_KEYS,
            judge_env={},
            team_seats=colliding,
        )
        is UnrecordedReason.MODEL_IDENTITY_UNPROVEN
    )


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


def test_team_retained_trajectory_inventory_and_harbor_inventory_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Team traces are discovered cleanly; missing or linked traces stay incomplete."""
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
    assert retained_job_metrics.harbor_inventory_matches(_team_payload(), summary)

    # Missing expected seat declared in result.json + symlinked seat trace.
    partial_dir = tmp_path / "team_missing_seat"
    (partial_dir / "agent" / "orchestrator").mkdir(parents=True)
    (partial_dir / "agent" / "orchestrator" / "trajectory.json").write_text(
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
    outside = tmp_path / "outside_trace.json"
    outside.write_text(json.dumps({"steps": []}))
    (partial_dir / "agent" / "agent2").mkdir(parents=True)
    (partial_dir / "agent" / "agent2" / "trajectory.json").symlink_to(outside)
    (partial_dir / "result.json").write_text(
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
        partial_dir
    )
    assert partial_summary is not None
    assert partial_summary["total_trajectories"] == 3
    assert partial_summary["observed_trajectories"] == 1
    assert retained_agent_metadata.collect_atif_final_metrics(partial_dir) is None

    # Trace-less team run keeps 1-context fallback in harbor_inventory_matches.
    traceless = _team_payload(
        seats={
            "orchestrator": {"cli": "claude", "model": "claude-opus-5-5"},
            "agent1": {"cli": "codex", "model": "gpt-6-luna"},
        }
    )
    assert retained_job_metrics.harbor_inventory_matches(
        traceless, {"total_trajectories": 1}
    )

    # Oversized result.json past MAX_INGEST_JSON_BYTES is skipped without JSON decode.
    monkeypatch.setattr(retained_agent_metadata, "MAX_INGEST_JSON_BYTES", 32)
    is_team, expected = retained_agent_metadata._team_result_seats(partial_dir)
    assert (is_team, expected) == (False, set())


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

    # Shared list & detail grade-status summary suppresses withheld/errored/incomplete.
    for status in ("withheld", "errored", "incomplete"):
        list_read = trial_projection.trial_read(plain_trial, OWNER, scored=False)
        trial_projection.apply_trial_grade_summary(
            list_read,
            grade_status=status,
            reward_dimension="reward",
            reward=1.0,
            solved=True,
        )
        assert (list_read.reward_dimension, list_read.reward, list_read.solved) == (
            None,
            None,
            None,
        )
    scored_read = trial_projection.trial_read(plain_trial, OWNER, scored=True)
    trial_projection.apply_trial_grade_summary(
        scored_read,
        grade_status="complete",
        reward_dimension="reward",
        reward=0.8,
        solved=True,
    )
    assert (scored_read.reward_dimension, scored_read.reward, scored_read.solved) == (
        "reward",
        0.8,
        True,
    )

    # trial_grade_summaries / trial_reward_summaries match detail for unscored statuses.
    monkeypatch.setattr(runs, "reward_rows", AsyncMock(return_value={D: DEFAULT_ROW}))
    summary_session = cast(
        AsyncSession,
        SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    [
                        (
                            A,
                            D,
                            True,
                            False,
                            "rex",
                            "roll-call",
                            TEAM_HARNESS,
                            "errored",
                        ),
                        (
                            B,
                            D,
                            True,
                            True,
                            "rex",
                            "roll-call",
                            TEAM_HARNESS,
                            "complete",
                        ),
                    ],
                    Rows(
                        [
                            (A, "reward", 1.0, SCORED),
                            (B, "reward", 1.0, SCORED),
                        ]
                    ),
                ]
            )
        ),
    )
    grade_summaries = await runs.trial_grade_summaries(summary_session, [A, B])
    assert grade_summaries[A] == runs.TrialGradeSummary(
        None, None, None, False, ("rex", "roll-call")
    )
    assert grade_summaries[B].dimension == "reward"
    assert grade_summaries[B].display_reward == 1.0
    assert grade_summaries[B].solved is True
