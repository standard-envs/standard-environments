"""STA-1075B tests: team projection, rubrics, withheld policy, and eval config."""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor.models.job.config import JobConfig
from harbor.models.trial.config import TrialConfig
from score_projection_support import NOON, SCORED, A, B, C, D, family_row, reward_row
from selected_reads_support import selected_rows
from session_reads_support import Rows
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSeatCredential,
    JobSubmission,
    JobTeamSeat,
    Trial,
    TrialTeamMember,
)
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import EvaluationConfigurationRead
from ge_api.services import (
    effective_effort,
    evaluation_config,
    evaluation_config_backfill,
    ingest,
    results,
    retained_agent_metadata,
    retained_job_metrics,
    runs,
    score_projection,
    trial_policy,
    trial_projection,
)
from ge_api.services.evaluation_config import (
    TeamClasses,
    UnrecordedReason,
    evaluate_configuration,
)
from ge_api.services.evaluation_config_lineage import (
    load_job_team_seat_rows,
    team_operator_classes,
    team_seat_config_map,
)
from ge_cli_core.team import TEAM_HARNESS
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import GcpBatchSettings, Settings
from ge_core.gcp_batch.manifest import InstalledTeamOperator
from ge_core.gcp_batch.operator_exec import OperatorLaunch
from ge_core.harbor import provider_support
from ge_core.harbor.reward_details import parse_reward_details
from ge_core.harbor.team_contract import effective_contract
from ge_core.harbor.team_evidence import (
    PlannedSeatSpec,
    merge_team_member_evidence,
)
from ge_core.harbor.trajectory_metrics import METRIC_FIELDS
from ge_core.models.credential import CredentialKind, CredentialProvider, env_for
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import JobSpec, TeamRolePayload
from ge_core.reward_map import DEFAULT_ROW
from ge_core.runner_images import TeamOperatorBinding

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


#: What a deployment installs; no local class shares a name with it.
OPERATOR_CLASSES = {
    "agent": "example:Agent",
    "environment": "example:Environment",
    "verifier": "example:Verifier",
}
TEAM_SEATS: dict[str, dict[str, Any]] = {
    "orchestrator": {"cli": "claude", "model": "claude-opus-5-5", "reasoning": "high"},
    "agent1": {"cli": "codex", "model": "gpt-6.3-astra", "reasoning": "high"},
}


def _job_seats(job_id: UUID) -> list[JobTeamSeat]:
    """The rows a submission writes for `TEAM_SEATS`."""
    return [
        JobTeamSeat(
            job_id=job_id,
            seat_name=name,
            role="worker",
            options={},
            is_scripted=False,
            is_override=False,
            **seat,
        )
        for name, seat in TEAM_SEATS.items()
    ]


def _hosted_payload(**payload: Any) -> dict[str, Any]:
    """The team payload with the config Harbor writes for the operator's own launch."""
    contract = effective_contract(
        {"members": [{"name": name, **seat} for name, seat in TEAM_SEATS.items()]},
        DIGEST_V1,
        contract_id=UUID(int=42),
        task_digest=DIGEST_V1,
        package_fingerprint="b" * 64,
    ).descriptor()
    installed = InstalledTeamOperator(
        contract_id=contract.contract_id,
        image="registry.example/operator@sha256:" + "d" * 64,
        **OPERATOR_CLASSES,
    )
    runner = "registry.example/runner@sha256:" + "a" * 64
    binding = TeamOperatorBinding(contract, runner, installed.image, installed)
    spec = JobSpec(job_id=uuid4(), harbor_job_config={}, team_execution=contract)
    launch = OperatorLaunch(spec.job_id, Path("/w/attach"), Path("/w/task"), binding)
    job = JobConfig.model_validate(launch.config(spec))
    [agent] = job.agents
    config = TrialConfig(
        task=job.tasks[0],
        trials_dir=job.jobs_dir / job.job_name,
        agent=agent,
        environment=job.environment,
        verifier=job.verifier,
    )
    return {**_team_payload(**payload), "config": config.model_dump(mode="json")}


def test_a_hosted_trial_stores_its_local_lineups_setup() -> None:
    """The same lineup gets one setup, whichever classes the lane ran it with."""
    evidence: dict[str, Any] = {
        "credential_source": CredentialSource.OWNER_KEYS,
        "judge_env": {},
        "team_seats": TEAM_SEATS,
    }
    local = evaluate_configuration(_team_payload(), **evidence)
    assert not isinstance(local, UnrecordedReason)
    classes = TeamClasses(**OPERATOR_CLASSES)
    hosted = _hosted_payload()
    assert evaluate_configuration(hosted, team_operator=classes, **evidence) == local
    # A job that froze no operator accepts the local classes alone, and one that did
    # accepts its own alone.
    refused = UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED
    assert evaluate_configuration(hosted, **evidence) is refused
    for name in OPERATOR_CLASSES:
        other = classes._replace(**{name: "example:Other"})
        assert evaluate_configuration(hosted, team_operator=other, **evidence) is (
            refused
        )


def _plain_payload(tmp_path: Path, **runner: Any) -> dict[str, Any]:
    """The team payload with the config the ordinary runner gives Harbor for a team:
    one agent on a raw key and one on the gateway."""
    gateway = "https://gateway.example.org"
    anthropic, openai = CredentialProvider.ANTHROPIC, CredentialProvider.OPENAI
    kind = CredentialKind.API_KEY
    raw = provider_support.team_seat_run(
        provider_support.team_cli_route("claude-code", anthropic, kind),
        "claude-opus-5-5",
    )
    routed = provider_support.team_seat_run(
        provider_support.team_cli_route("codex", openai, kind),
        "gpt-6.3-astra",
        upstream=gateway,
    )
    roles = {
        "schema_version": 1,
        "job_id": uuid4(),
        "roster": {
            "members": [{"name": name, **seat} for name, seat in TEAM_SEATS.items()]
        },
        "seats": {
            "orchestrator": {
                "credential": env_for(anthropic, kind, "made-up"),
                "run": raw,
            },
            "agent1": {
                "gateway_runtime": GatewayRuntime(key="made-up", base_url=gateway),
                "run": routed,
            },
        },
    }
    spec = JobSpec(
        job_id=roles["job_id"],
        harbor_job_config={
            "tasks": [{"path": "/tasks/team"}],
            "agents": [{"name": TEAM_HARNESS}],
        },
        team_roles=TeamRolePayload.model_validate(roles),
    )
    lane = LocalHarborRunner(
        tmp_path, harbor_bin="true", environment="docker", **runner
    )
    job = JobConfig.model_validate(lane._render_config(spec))
    [agent] = job.agents
    config = TrialConfig(
        task=job.tasks[0],
        trials_dir=job.jobs_dir / job.job_name,
        agent=agent,
        environment=job.environment,
        verifier=job.verifier,
    )
    return {**_team_payload(), "config": config.model_dump(mode="json")}


@pytest.mark.parametrize("builds", [False, True], ids=["prebuilt", "built"])
def test_a_plain_teams_trial_stores_its_lineups_setup(
    tmp_path: Path, builds: bool
) -> None:
    """A team run as one ordinary task gets its lineup's one setup, another lineup gets
    another, and an entry the runner never writes leaves the trial with none."""
    evidence: dict[str, Any] = {
        "credential_source": CredentialSource.OWNER_KEYS,
        "judge_env": {},
    }
    payload = _plain_payload(
        tmp_path, source_image_builds=builds, source_build_images={}
    )
    [agent, environment] = [payload["config"][k] for k in ("agent", "environment")]
    assert agent["import_path"] == "team_harness.harbor:PlainTeam"
    model_hosts = {"api.anthropic.com", "gateway.example.org"}
    assert model_hosts <= set(agent["extra_allowed_hosts"])
    assert environment["extra_allowed_hosts"]
    local = evaluate_configuration(_team_payload(), team_seats=TEAM_SEATS, **evidence)
    assert not isinstance(local, UnrecordedReason)
    stored = evaluate_configuration(payload, team_seats=TEAM_SEATS, **evidence)
    # How the image was made is recorded, and splits no setup, as in an ordinary run.
    environment = {"type": "team", "source_build": builds}
    assert stored == ({**local[0], "environment": environment}, local[1])
    other = {**TEAM_SEATS, "agent1": {**TEAM_SEATS["agent1"], "model": "gpt-6-luna"}}
    changed = evaluate_configuration(payload, team_seats=other, **evidence)
    assert not isinstance(changed, UnrecordedReason)
    assert changed[1] != local[1]

    for role, name, value in (
        ("agent", "import_path", "example:Agent"),
        ("agent", "env", {}),
        ("agent", "env", {**agent["env"], "EXTRA": "1"}),
        ("agent", "env", {"TEAM_SEATS_FILE": "/etc/seats.json"}),
        ("agent", "kwargs", {"extra": 1}),
        ("environment", "extra_allowed_hosts", ["unknown.example.org"]),
        ("environment", "import_path", "example:Environment"),
    ):
        edited = {**payload["config"][role], name: value}
        config = {**payload["config"], role: edited}
        assert evaluate_configuration(
            {**payload, "config": config}, team_seats=TEAM_SEATS, **evidence
        ) is (UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED), (name, value)
    # A job that froze an operator accepts that operator's classes alone.
    assert evaluate_configuration(
        payload,
        team_seats=TEAM_SEATS,
        team_operator=TeamClasses(**OPERATOR_CLASSES),
        **evidence,
    ) is (UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED)


def _stub_ingest(
    monkeypatch: pytest.MonkeyPatch,
    session: _MockIngestSession,
    stored_source: CredentialSource | None,
) -> None:
    """Drop the writes around a trial's; its row names *stored_source*, or what ingest
    gave it."""
    write = session.scalar

    async def scalar(stmt: Any) -> Any:
        """Answer the trial's insert with the source its row holds."""
        written = await write(stmt)
        return stored_source or written if isinstance(stmt, sa.Insert) else written

    monkeypatch.setattr(session, "scalar", scalar)
    for name in (
        "_intern_agent",
        "_intern_model",
        "notify_leaderboard_pages",
        "record_trial_serving_providers",
    ):
        monkeypatch.setattr(results, name, AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )


@pytest.mark.parametrize(
    ("frozen", "stored_source"),
    [
        (True, CredentialSource.OWNER_KEYS),
        # The row already named another source, so ingest evaluates a second time.
        (True, CredentialSource.BYO_API_KEY),
        (False, CredentialSource.OWNER_KEYS),
    ],
)
async def test_job_ingest_reads_the_operator_its_job_froze(
    monkeypatch: pytest.MonkeyPatch, frozen: bool, stored_source: CredentialSource
) -> None:
    """Ingest takes the classes from the job row, and from nowhere else."""
    job_id, trial_id = uuid4(), uuid4()
    job = JobSubmission(
        job_id=job_id,
        environment="gcpbatch",
        submitted_at=FINISHED,
        harbor_job_config={"team_operator": OPERATOR_CLASSES} if frozen else {},
    )
    session = _MockIngestSession(job_seats=_job_seats(job_id), job_submission=job)
    _stub_ingest(monkeypatch, session, stored_source)
    await results.ingest_job_result(
        cast(AsyncSession, session),
        job_id,
        {"id": str(uuid4()), "trial_results": [_hosted_payload(trial_id=trial_id)]},
        credential_source=CredentialSource.OWNER_KEYS,
    )
    stored = session.trials[trial_id]
    if frozen:
        assert stored["evaluation_config"]["credential_source"] == stored_source
        assert stored["evaluation_config"]["environment"]["type"] == "team"
        assert stored["evaluation_config_unrecorded"] is None
    else:
        assert stored["evaluation_config"] is None
        assert stored["evaluation_config_unrecorded"] == "agent_option_not_accepted"


@pytest.mark.parametrize(
    ("stored_source", "reason"),
    [
        (None, "credential_source_unknown"),
        # The trial's row already named who paid, so only the missing seats are left.
        (CredentialSource.OWNER_KEYS, "no_model_info"),
    ],
)
async def test_an_import_that_names_its_own_operator_stores_no_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_source: CredentialSource | None,
    reason: str,
) -> None:
    """An uploader can write a whole class map and run a trial with those classes."""
    trial_id = uuid4()
    trial = _hosted_payload(trial_id=trial_id)
    folder = tmp_path / trial["trial_name"]
    folder.mkdir()
    for path, document in (
        (tmp_path / "config.json", {"team_operator": OPERATOR_CLASSES}),
        (tmp_path / "result.json", {"id": str(uuid4())}),
        (folder / "lock.json", {}),
        (folder / "result.json", trial),
    ):
        path.write_text(json.dumps(document))
    session = _MockIngestSession()
    jobs: list[JobSubmission] = []

    def add(job: JobSubmission) -> None:
        """Give the import's job the id its insert would."""
        job.job_id = uuid4()
        session.job_submission = job
        jobs.append(job)

    monkeypatch.setattr(session, "add", add, raising=False)
    _stub_ingest(monkeypatch, session, stored_source)
    report = await ingest.ingest_job(
        cast(AsyncSession, session), AsyncMock(), OWNER, tmp_path
    )
    assert [outcome.status for outcome in report.outcomes] == ["ingested"]
    [job] = jobs
    assert team_operator_classes(job.harbor_job_config) == TeamClasses(
        **OPERATOR_CLASSES
    )
    stored = session.trials[trial_id]
    assert stored["evaluation_config"] is None
    assert stored["evaluation_config_unrecorded"] == reason


async def test_backfill_answers_for_the_operator_that_ran_the_trial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job's own classes outlast an operator change; a job from before jobs froze them
    resolves only under the contract it was admitted with."""
    contract, later = str(UUID(int=42)), UUID(int=43)
    execution = {"team_execution": {"contract_id": contract}}
    froze, before, regrade = uuid4(), uuid4(), uuid4()
    configs = {
        froze: {**execution, "team_operator": OPERATOR_CLASSES},
        before: execution,
        regrade: execution,
    }
    trials = {
        job_id: Trial(
            trial_id=uuid4(),
            job_id=job_id,
            agent_name=TEAM_HARNESS,
            credential_source=CredentialSource.OWNER_KEYS,
            harbor_payload=_hosted_payload(),
        )
        for job_id in configs
    }
    lineage = {regrade: (trials[before].trial_id, before)}
    job_rows = [
        (job_id, *lineage.get(job_id, (None, None)), "gcpbatch", FINISHED, config)
        for job_id, config in configs.items()
    ]

    async def scalars(stmt: Any) -> list[Any]:
        """Serve the trials, and the seats of the two jobs whose agents ran."""
        if "FROM job_team_seats" in str(stmt):
            return [*_job_seats(froze), *_job_seats(before)]
        return list(trials.values())

    async def execute(stmt: Any) -> Any:
        """Serve the job and source rows; every other read is empty."""
        sql = str(stmt)
        if "FROM job_submissions" in sql and "credential_source" in sql:
            return Rows([(before, None, None, CredentialSource.OWNER_KEYS)])
        return Rows(job_rows if "FROM job_submissions" in sql else [])

    monkeypatch.setattr(
        evaluation_config_backfill,
        "self_hosted_route_facts",
        AsyncMock(return_value={}),
    )
    session = cast(AsyncSession, SimpleNamespace(scalars=scalars, execute=execute))

    async def projected(contract_id: UUID | None) -> set[UUID]:
        """The jobs whose trial resolves with this operator installed, if any."""
        operator = contract_id and {
            "contract_id": str(contract_id),
            "image": "registry.example/operator@sha256:" + "d" * 64,
            **OPERATOR_CLASSES,
        }
        settings = Settings(gcpbatch=GcpBatchSettings(team_operator=operator))
        monkeypatch.setattr(
            evaluation_config_backfill, "get_settings", lambda: settings
        )
        report = await evaluation_config_backfill.backfill_evaluation_configs(
            session, dry_run=True
        )
        assert report.unresolved_reasons.keys() <= {"agent_option_not_accepted"}
        done = set(report.projected_trial_ids)
        return {job_id for job_id, trial in trials.items() if trial.trial_id in done}

    assert await projected(UUID(contract)) == {froze, before, regrade}
    assert await projected(later) == {froze}
    assert await projected(None) == {froze}


@pytest.mark.parametrize(
    "config",
    [
        {"team_operator": "example:Agent"},
        {"team_operator": {"agent": "example:Agent"}},
        {"team_operator": {**OPERATOR_CLASSES, "verifier": None}},
        {"team_execution": "a contract"},
    ],
)
def test_an_imported_config_of_another_shape_names_no_operator(
    config: dict[str, Any],
) -> None:
    """An import stores its uploader's config, and a wrong one must not end the read."""
    installed = InstalledTeamOperator(
        contract_id=UUID(int=42),
        image="registry.example/operator@sha256:" + "d" * 64,
        **OPERATOR_CLASSES,
    )
    assert team_operator_classes(config, installed) is None


def _seat_row(
    seat_name: str, binding: dict[str, Any] | None = None, **fields: Any
) -> JobTeamSeat:
    """One stored seat, with the *binding* its launch froze beside it."""
    row = {"options": {}, "is_scripted": False, "is_override": False, **fields}
    grant = JobSeatCredential(seat_name=seat_name, binding=binding)
    return JobTeamSeat(seat_name=seat_name, grant=grant if binding else None, **row)


def _team_setup(*rows: JobTeamSeat) -> tuple[dict[str, Any], str]:
    """The setup and round digest ingest stores for a team of *rows*."""
    evaluated = evaluate_configuration(
        {
            "agent_info": {"name": TEAM_HARNESS, "version": "0.1.0"},
            "agent_result": {},
        },
        credential_source=CredentialSource.OWNER_KEYS,
        judge_env={},
        team_seats=team_seat_config_map(rows),
    )
    assert not isinstance(evaluated, UnrecordedReason)
    return evaluated


#: What an owner-paid seat's launch froze before a self-hosted model could run one.
OWNER_BINDING = {
    "provider": "openrouter",
    "kind": None,
    "route": "byok",
    "protocol": "responses",
    "harness": "codex",
    "version": "9.9.9",
    "model": "openrouter/inclusionai/ling-3.0-flash",
    "effort": None,
}


@pytest.mark.parametrize(
    "rows, digest, lineup",
    [
        (
            [
                _seat_row(
                    "lead", cli="claude-code", model="claude-opus-5-5", reasoning="high"
                ),
                _seat_row(
                    "worker",
                    {**OWNER_BINDING, "provider": "openai", "kind": "api_key"},
                    cli="codex",
                    model="gpt-6.3-astra",
                    harness_version="0.178.0",
                ),
            ],
            "sha256:3280acf525fc4f9d3b104c06b56883fc7a875bc577eccb267f679d7dbbf58a16",
            "sha256:203e97bdf0750d7114695f3743ff345a65739243f6c48a85d67da0ac4a7a47f3",
        ),
        (
            [
                _seat_row(
                    "lead",
                    OWNER_BINDING,
                    cli="codex",
                    model="openrouter/inclusionai/ling-3.0-flash",
                    gateway="litellm",
                    harness_version="9.9.9",
                )
            ],
            "sha256:13d37e7a29cb949a474985c45407195f13627d2e1cad82834251ba567359205a",
            "sha256:a95f6f23ed7243f8cd18db9f607cd128d18689f30f81863c68e78be7bc2f3585",
        ),
        (
            [
                _seat_row(
                    "lead",
                    cli="pi",
                    model="deepseek/deepseek-flash",
                    options={"thinking": "low", "max_turns": 9},
                ),
                _seat_row("tests", cli="script", is_scripted=True),
            ],
            "sha256:7167f1afa1c3a7d6d562d78e83590b7378e53a218059ebc23bfce808c9f64287",
            "sha256:2e5fa92bd6e7841a00097a66de93792056d4240c4eaffaba361ed5ea4df61d95",
        ),
    ],
    ids=["saved keys", "owner's keys", "options and a script"],
)
def test_a_team_without_a_self_hosted_model_keeps_its_digests(
    rows: list[JobTeamSeat], digest: str, lineup: str
) -> None:
    """These digests were printed by the code of `02181d70e`, before a seat could run on
    a self-hosted model; stored trials are grouped by them."""
    document, computed = _team_setup(*rows)
    assert (computed, document["agent_options"]["lineup_digest"]) == (digest, lineup)


def _self_hosted_seat(reasoning: str | None = None, **facts: Any) -> JobTeamSeat:
    """A seat on a self-hosted model, with what `TeamLaunch.admit` freezes of it."""
    model = "self-hosted/unsloth/Qwen2.5-7B"
    build = {
        "entry": "sh-1a2b3c4d-qwen2-5-7b",
        "quantization": "Q8_0",
        "context_length": 32768,
        "sampling": {"temperature": 0.5, "reasoning": "on"},
        "load_settings": {"cache_type_kv": "q8_0", "llama_extra_args": ["--key s3"]},
        **facts,
    }
    binding = {**OWNER_BINDING, "provider": "self_hosted", "model": model}
    return _seat_row(
        "lead",
        {**binding, "self_hosted": build},
        cli="codex",
        model=model,
        reasoning=reasoning,
        gateway="litellm",
    )


def test_a_self_hosted_seats_record_states_its_build() -> None:
    """The seat states what an ordinary run on the model states of itself. The record is
    public, so an argument list, which can hold a key, is only a fingerprint."""
    document, _ = _team_setup(_self_hosted_seat())
    seat = document["agent_options"]["seats"]["lead"]
    arguments = seat["model_load_settings"].pop("llama_extra_args")
    assert arguments.startswith("sha256:") and "s3" not in json.dumps(document)
    assert seat == {
        "cli": "codex",
        "model": "self-hosted/unsloth/Qwen2.5-7B",
        "model_quantization": "Q8_0",
        "model_parameters": {"temperature": 0.5, "reasoning": "on"},
        "model_load_settings": {"cache_type_kv": "q8_0"},
    }


def test_a_seats_effort_and_its_models_own_reasoning_are_both_recorded() -> None:
    """No launch takes an effort on a self-hosted model today. A seat that had one would
    still say what its model was set to, so two teams that differ there stay apart."""
    setups = {}
    for effort, reasoning in (("high", "on"), ("high", "off"), ("low", "off")):
        sampling = {"temperature": 0.5, "reasoning": reasoning}
        seat = _self_hosted_seat(reasoning=effort, sampling=sampling)
        document, digest = _team_setup(seat)
        setups[digest] = document["agent_options"]["seats"]["lead"]
    assert len(setups) == 3
    assert [
        (seat["reasoning"], seat["model_parameters"]["reasoning"])
        for seat in setups.values()
    ] == [("high", "on"), ("high", "off"), ("low", "off")]


def test_a_self_hosted_model_with_nothing_set_is_still_scored() -> None:
    """A launch freezes a model with no sampling as null, not as an empty object."""
    document, _ = _team_setup(_self_hosted_seat(sampling=None, load_settings={}))
    assert document["agent_options"]["seats"]["lead"] == {
        "cli": "codex",
        "model": "self-hosted/unsloth/Qwen2.5-7B",
        "model_quantization": "Q8_0",
    }


@pytest.mark.parametrize(
    "facts, same_round",
    [
        ({"quantization": "Q4_K_M"}, False),
        ({"sampling": {"temperature": 0.9, "reasoning": "on"}}, False),
        ({"sampling": {"temperature": 0.5, "reasoning": "off"}}, False),
        ({"load_settings": {"cache_type_kv": "f16"}}, False),
        ({"context_length": 8192}, True),
        ({"entry": "sh-9f8e7d6c-qwen2-5-7b"}, True),
    ],
    ids=["quantization", "sampling", "thinking", "load", "window", "another server"],
)
def test_two_builds_of_one_self_hosted_model_are_two_rounds(
    facts: dict[str, Any], same_round: bool
) -> None:
    """A seat's build splits a team's rounds where it splits an ordinary run's: the
    context window and the server it ran on split neither."""
    _, first = _team_setup(_self_hosted_seat())
    _, second = _team_setup(_self_hosted_seat(**facts))
    assert (first == second) is same_round


async def test_scoring_reads_each_seat_with_its_binding() -> None:
    """The seat rows come with their grant in one statement: read later, it raises."""
    read = AsyncMock(return_value=[])
    await load_job_team_seat_rows(
        cast(AsyncSession, SimpleNamespace(scalars=read)), [uuid4()]
    )
    [statement] = read.await_args_list[0].args
    assert "JOIN job_seat_credentials" in str(statement)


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
    trial_dir.mkdir(parents=True)
    (trial_dir / "result.json").write_text(json.dumps(_team_payload()))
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
    summary, *_ = retained_agent_metadata._collect_retained_agent_evidence(trial_dir)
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
    partial_summary, *_ = retained_agent_metadata._collect_retained_agent_evidence(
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


def _step_seat_trace(folder: Path, tokens: int) -> None:
    """Write one seat's trace the way team-harness leaves it in *folder*."""
    folder.mkdir(parents=True)
    agent = {"name": "codex", "version": "0.174.0", "model_name": "gpt-6.3-astra"}
    metrics = {
        "total_prompt_tokens": tokens,
        "total_cached_tokens": 0,
        "total_completion_tokens": 10,
        "total_cost_usd": 0.1,
    }
    document = {"agent": agent, "steps": [], "final_metrics": metrics}
    (folder / "trajectory.json").write_text(json.dumps(document))


def _team_of_two_steps(trial_dir: Path, agent: str = TEAM_HARNESS) -> None:
    """A trial Harbor ran in two steps, each with its own seats' traces."""
    for step, seat, tokens in (
        ("one", "lead", 100),
        ("one", "dev", 200),
        ("two", "lead", 300),
    ):
        _step_seat_trace(trial_dir / "steps" / step / "agent" / seat, tokens)
    (trial_dir / "result.json").write_text(
        json.dumps(
            {
                "agent_info": {"name": agent, "version": "0.1.0"},
                "agent_result": None,
                "step_results": [{"step_name": "one"}, {"step_name": "two"}],
            }
        )
    )


def test_a_team_trials_totals_add_every_seat_of_every_step(tmp_path: Path) -> None:
    """Harbor files each step's seats under that step, so none is at the trial's top."""
    trial_dir = tmp_path / "team__1"
    _team_of_two_steps(trial_dir)
    summary = retained_agent_metadata.collect_retained_agent_metrics(trial_dir)
    assert summary is not None
    assert [t["name"] for t in summary["trajectories"]] == [
        "one/dev",
        "one/lead",
        "two/lead",
    ]
    totals = retained_agent_metadata.collect_atif_final_metrics(trial_dir)
    assert totals is not None
    assert (totals["total_prompt_tokens"], totals["total_completion_tokens"]) == (
        600,
        30,
    )


def test_a_linked_seat_leaves_a_stepped_teams_totals_incomplete(tmp_path: Path) -> None:
    """A link is counted as a seat whose trace is refused, never read or left out."""
    trial_dir, outside = tmp_path / "team__1", tmp_path / "outside"
    _team_of_two_steps(trial_dir)
    _step_seat_trace(outside, 9000)
    (trial_dir / "steps" / "two" / "agent" / "dev").symlink_to(outside)
    summary = retained_agent_metadata.collect_retained_agent_metrics(trial_dir)
    assert summary is not None
    assert (summary["total_trajectories"], summary["observed_trajectories"]) == (4, 3)
    assert summary["known_prompt_tokens"] == 600
    assert retained_agent_metadata.collect_atif_final_metrics(trial_dir) is None


def test_a_seat_under_a_linked_steps_folder_is_not_read(tmp_path: Path) -> None:
    """The link check runs from the seat up to the trial, past its step's folder."""
    real, linked = tmp_path / "team__1", tmp_path / "team__2"
    _team_of_two_steps(real)
    linked.mkdir()
    (linked / "steps").symlink_to(real / "steps")
    seat = Path("steps", "one", "agent", "dev")
    assert retained_agent_metadata._atif_document(real / seat) is not None
    assert retained_agent_metadata._atif_document(linked / seat) is None


def test_harbors_totals_cover_the_traces_a_teams_step_declares() -> None:
    """A team's step holds one context for all its seats, not one trace."""
    seats = {
        "lead": {"trajectory": "lead/trajectory.json"},
        "dev": {"trajectory": "dev/trajectory.json"},
        "idle": {"trajectory": None},
    }
    record = {
        "agent_info": {"name": TEAM_HARNESS},
        "agent_result": None,
        "step_results": [
            {
                "step_name": "one",
                "agent_result": {"metadata": {"team": {"seats": seats}}},
            }
        ],
    }
    matches = retained_job_metrics.harbor_inventory_matches
    assert matches(record, {"total_trajectories": 2})
    assert not matches(record, {"total_trajectories": 1})


def test_a_single_agents_steps_are_counted_once_each(tmp_path: Path) -> None:
    """Only a team has seats, so another agent's own subfolders are not agents."""
    trial_dir = tmp_path / "codex__1"
    _team_of_two_steps(trial_dir, agent="codex")
    summary = retained_agent_metadata.collect_retained_agent_metrics(trial_dir)
    assert summary is not None
    assert [t["name"] for t in summary["trajectories"]] == ["one", "two"]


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

    # Non-team trial with no persisted TrialTeamMember rows returns empty members.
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
            scalars=AsyncMock(side_effect=[[], [], [], []]),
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
    assert plain_session.scalars.await_count == 4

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


class _MockIngestSession:
    """In-memory AsyncSession honoring JobTeamSeat/TrialTeamMember/Trial predicates."""

    def __init__(
        self,
        *,
        job_seats: list[JobTeamSeat] | None = None,
        job_submission: JobSubmission | None = None,
    ) -> None:
        """Initialize in-memory tables and statement recorders for ingest tests."""
        self.job_seats = list(job_seats or [])
        self.job_submission = job_submission
        self.trials: dict[UUID, dict[str, Any]] = {}
        self.trial_update_keys: list[set[str]] = []
        self.team_members: dict[UUID, list[dict[str, Any]]] = {}
        self.team_member_deletes = 0
        self.rewards: dict[UUID, list[dict[str, Any]]] = {}
        self.criteria: dict[UUID, list[dict[str, Any]]] = {}
        self.costs: dict[UUID, dict[str, Any]] = {}

    def begin_nested(self) -> Any:
        """Open one trial's savepoint, which has nothing to roll back here."""
        return nullcontext()

    async def flush(self) -> None:
        """Write nothing: each statement already changed the in-memory rows."""

    @staticmethod
    def _compile(stmt: Any) -> tuple[str, dict[str, Any]]:
        """Compile *stmt* to PostgreSQL SQL text and bound parameter dict."""
        compiled = stmt.compile(dialect=postgresql.dialect())
        return str(compiled), dict(compiled.params)

    def _matching_job_seats(
        self, sql: str, params: dict[str, Any]
    ) -> list[JobTeamSeat]:
        """Return frozen JobTeamSeat rows matching the compiled job_id predicate."""
        wanted: set[UUID] = set()
        for value in params.values():
            if isinstance(value, UUID):
                wanted.add(value)
            elif isinstance(value, (list, tuple, set)):
                wanted.update(v for v in value if isinstance(v, UUID))
        if not wanted:
            return []
        return sorted(
            [seat for seat in self.job_seats if seat.job_id in wanted],
            key=lambda s: (str(s.job_id), s.seat_name),
        )

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        """Handle SELECT/INSERT/UPDATE/DELETE statements against in-memory rows."""
        sql, bound = self._compile(stmt)
        if isinstance(stmt, sa.Insert):
            table = stmt.table.name
            rows: list[dict[str, Any]] = []
            if isinstance(params, list):
                rows = [dict(r) for r in params]
            elif isinstance(params, dict):
                rows = [dict(params)]
            else:
                multi = getattr(stmt, "_multi_values", None)
                if multi:
                    for group in multi:
                        for item in group:
                            if isinstance(item, dict):
                                rows.append(
                                    {
                                        getattr(k, "name", str(k)): v
                                        for k, v in item.items()
                                    }
                                )
                if not rows and bound:
                    if "trial_id" in bound:
                        rows = [dict(bound)]
                    else:
                        indexed: dict[int, dict[str, Any]] = {}
                        for k, v in bound.items():
                            base, sep, suffix = k.rpartition("_m")
                            if sep and suffix.isdigit():
                                indexed.setdefault(int(suffix), {})[base] = v
                        rows = [indexed[i] for i in sorted(indexed)]
            if table == "trial_team_members":
                for row in rows:
                    self.team_members.setdefault(row["trial_id"], []).append(dict(row))
            elif table == "trial_rewards":
                for row in rows:
                    self.rewards.setdefault(row["trial_id"], []).append(dict(row))
            elif table == "trial_criterion_results":
                for row in rows:
                    self.criteria.setdefault(row["trial_id"], []).append(dict(row))
            elif table == "cost_attribution" and rows:
                self.costs[rows[0]["trial_id"]] = dict(rows[0])
            return SimpleNamespace(all=lambda: [], one_or_none=lambda: None)
        if isinstance(stmt, sa.Delete):
            table = stmt.table.name
            tid = next((v for v in bound.values() if isinstance(v, UUID)), None)
            if table == "trial_team_members" and tid is not None:
                self.team_member_deletes += 1
                self.team_members.pop(tid, None)
            elif table == "trial_rewards" and tid is not None:
                self.rewards.pop(tid, None)
            elif table == "trial_criterion_results" and tid is not None:
                self.criteria.pop(tid, None)
            return SimpleNamespace()
        if isinstance(stmt, sa.Update):
            if stmt.table.name == "trials":
                tid = next((v for v in bound.values() if isinstance(v, UUID)), None)
                if tid in self.trials:
                    self.trials[tid].update(bound)
            return SimpleNamespace()
        if "FROM trials" in sql and "cost_attribution" in sql:
            tid = next((v for v in bound.values() if isinstance(v, UUID)), None)
            stored = self.trials.get(tid) if tid is not None else None
            if stored is None:
                return SimpleNamespace(one_or_none=lambda: None)
            prev = SimpleNamespace(
                job_id=stored.get("job_id"),
                agent_trial_name=None,
                credential_source=stored["credential_source"],
                cost_usd=stored.get("cost_usd"),
                cost_measurement_source=stored.get("cost_measurement_source"),
                harbor_step_costs=None,
                harbor_step_count=0,
                harbor_root_cost=None,
                **{f"known_{field}": None for _, field in METRIC_FIELDS},
                ledger_trial_id=tid if tid in self.costs else None,
            )
            return SimpleNamespace(one_or_none=lambda: prev)
        if "FROM job_submissions" in sql and "retry_of_trial_id" in sql:
            return SimpleNamespace(one_or_none=lambda: None)
        if "FROM job_team_seats" in sql:
            seats = self._matching_job_seats(sql, bound)
            return SimpleNamespace(all=lambda: seats)
        return SimpleNamespace(
            all=lambda: [],
            tuples=lambda: [],
            one_or_none=lambda: None,
        )

    async def scalar(self, stmt: Any) -> Any:
        """Handle scalar INSERT/SELECT queries including Trial upsert conflict set_."""
        sql, bound = self._compile(stmt)
        if isinstance(stmt, sa.Insert) and stmt.table.name == "trials":
            tid = bound["trial_id"]
            on_conflict = getattr(stmt, "_post_values_clause", None)
            set_pairs = (
                getattr(on_conflict, "update_values_to_set", None) or []
                if on_conflict is not None
                else []
            )
            set_keys = {str(k) for k, _ in set_pairs}
            self.trial_update_keys.append(set_keys)
            if tid not in self.trials:
                self.trials[tid] = dict(bound)
            else:
                for key in set_keys:
                    if key in bound:
                        self.trials[tid][key] = bound[key]
            return self.trials[tid]["credential_source"]
        if "FROM trial_team_members" in sql:
            tid = next((v for v in bound.values() if isinstance(v, UUID)), None)
            stored = self.team_members.get(tid, []) if tid is not None else []
            found = selected_rows(stmt, [TrialTeamMember(**row) for row in stored])
            return found[0][0] if found else None
        if "FROM job_submissions" in sql:
            return self.job_submission
        return None

    async def scalars(self, stmt: Any) -> list[Any]:
        """Handle scalars() queries for JobTeamSeat and TrialReward dimensions."""
        sql, bound = self._compile(stmt)
        if "FROM job_team_seats" in sql:
            return self._matching_job_seats(sql, bound)
        if "FROM trial_rewards" in sql:
            tid = next((v for v in bound.values() if isinstance(v, UUID)), None)
            return [r["dimension"] for r in self.rewards.get(tid, [])] if tid else []
        return []

    async def get(self, model: Any, ident: Any, **_kwargs: Any) -> Any:
        """Return stub rows for session.get() lookups."""
        if model is JobSubmission and self.job_submission is not None:
            return self.job_submission
        return None


async def test_metadata_only_replay_preserves_stored_team_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Metadata-only replay with result seats must not clobber stored member rows."""
    trial_id = uuid4()
    job_id = uuid4()
    job_dir = tmp_path / "full_job"
    trial_dir = job_dir / "roll-call__t1"
    (trial_dir / "agent" / "hub").mkdir(parents=True)
    (trial_dir / "agent" / "orchestrator").mkdir(parents=True)
    payload = _team_payload(trial_id=trial_id)
    payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    (trial_dir / "result.json").write_text(json.dumps(payload))
    (trial_dir / "agent" / "hub" / "lifecycle.json").write_text(
        json.dumps(
            {
                "ended": "orchestrator finished",
                "seats": {
                    "orchestrator": {
                        "cli": "claude",
                        "model": "claude-opus-5-5",
                        "launch_utc": "2026-12-22T04:55:00Z",
                        "exit": 0,
                    }
                },
            }
        )
    )
    (trial_dir / "agent" / "hub" / "usage.json").write_text(
        json.dumps(
            {
                "total": {
                    "requests": 5,
                    "usd": 0.42,
                    "unpriced": 0,
                    "tokens": {"input": 100, "cache_read": 200, "output": 50},
                },
                "agents": {
                    "orchestrator": {
                        "requests": 5,
                        "usd": 0.42,
                        "unpriced": 0,
                        "tokens": {"input": 100, "cache_read": 200, "output": 50},
                    }
                },
            }
        )
    )
    (trial_dir / "agent" / "orchestrator" / "trajectory.json").write_text(
        json.dumps(
            {
                "agent": {
                    "name": "claude-code",
                    "version": "2.1.0",
                    "model_name": "claude-opus-5-5",
                },
                "steps": [{"step_id": 1, "source": "agent", "message": "done"}],
                "final_metrics": {
                    "total_prompt_tokens": 300,
                    "total_cached_tokens": 200,
                    "total_completion_tokens": 50,
                    "total_cost_usd": 0.42,
                },
            }
        )
    )

    seats = [
        JobTeamSeat(
            job_id=job_id,
            seat_name="orchestrator",
            role="lead",
            cli="claude",
            model="claude-opus-5-5",
            reasoning="high",
            options={},
            is_scripted=False,
            is_override=False,
        ),
        JobTeamSeat(
            job_id=job_id,
            seat_name="agent1",
            role="worker",
            cli="codex",
            model="gpt-6.3-astra",
            reasoning="high",
            options={},
            is_scripted=False,
            is_override=False,
        ),
    ]
    session = _MockIngestSession(job_seats=seats)
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    [full_cand] = results._read_trial_results(job_dir).candidates
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], full_cand.result),
        job_id=job_id,
        credential_source=CredentialSource.OWNER_KEYS,
        _evidence=full_cand.evidence,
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
    stored = {row["seat_name"]: row for row in session.team_members.get(trial_id, [])}
    assert "orchestrator" in stored
    assert stored["orchestrator"]["trace_digest"] is not None
    assert (
        stored["orchestrator"]["trajectory_path"]
        == "agent/orchestrator/trajectory.json"
    )
    assert stored["orchestrator"]["n_input_tokens"] == 300
    assert stored["orchestrator"]["cost_usd"] == 0.42
    deletes_after_full = session.team_member_deletes

    # Metadata-only replay: only result.json (with metadata.team.seats), no hub/traces.
    replay_dir = tmp_path / "replay_job"
    replay_trial = replay_dir / "roll-call__t1"
    replay_trial.mkdir(parents=True)
    (replay_trial / "result.json").write_text(json.dumps(payload))
    [replay_cand] = results._read_trial_results(replay_dir).candidates
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], replay_cand.result),
        job_id=job_id,
        credential_source=CredentialSource.OWNER_KEYS,
        _evidence=replay_cand.evidence,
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
    after_replay = {
        row["seat_name"]: row for row in session.team_members.get(trial_id, [])
    }
    assert session.team_member_deletes == deletes_after_full
    assert (
        after_replay["orchestrator"]["trace_digest"]
        == stored["orchestrator"]["trace_digest"]
    )
    assert (
        after_replay["orchestrator"]["trajectory_path"]
        == "agent/orchestrator/trajectory.json"
    )
    assert after_replay["orchestrator"]["n_input_tokens"] == 300
    assert after_replay["orchestrator"]["cost_usd"] == 0.42

    # Metadata-only first ingest inserts; later authoritative ingest replaces it.
    fresh_session = _MockIngestSession(job_seats=seats)
    await results.ingest_trial_result(
        cast(AsyncSession, fresh_session),
        cast(dict[str, Any], replay_cand.result),
        job_id=job_id,
        credential_source=CredentialSource.OWNER_KEYS,
        _evidence=replay_cand.evidence,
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
    meta_rows = {
        r["seat_name"]: r for r in fresh_session.team_members.get(trial_id, [])
    }
    assert set(meta_rows) == {"orchestrator", "agent1"}
    assert meta_rows["orchestrator"]["trace_digest"] is None

    await results.ingest_trial_result(
        cast(AsyncSession, fresh_session),
        cast(dict[str, Any], full_cand.result),
        job_id=job_id,
        credential_source=CredentialSource.OWNER_KEYS,
        _evidence=full_cand.evidence,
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
    upgraded = {r["seat_name"]: r for r in fresh_session.team_members.get(trial_id, [])}
    assert upgraded["orchestrator"]["trace_digest"] is not None
    assert upgraded["orchestrator"]["cost_usd"] == 0.42


def _direct_ingest_kwargs(**overrides: Any) -> dict[str, Any]:
    """Return minimal direct-call kwargs for `results.ingest_trial_result`."""
    base: dict[str, Any] = {
        "credential_source": CredentialSource.OWNER_KEYS,
        "_quality_run": None,
        "_judge_env": {},
        "_gateway_quantizations": (None, None),
        "_uses_gateway_route": False,
        "_agent_route": (None, False),
        "_agent_credential_provider": None,
        "_judge_credential_source": None,
        "_judge_credential_provider": None,
        "_judge_credential_exposed": False,
        "_judge_isolation_unproven": False,
        "_judge_model_exposed": False,
    }
    base.update(overrides)
    return base


async def test_non_authoritative_replay_preserves_grade_status_and_rubric_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay without verifier_result preserves grade_status and rubric columns."""
    trial_id = uuid4()
    job_id = uuid4()
    session = _MockIngestSession()
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    scored_dir = tmp_path / "scored"
    tdir = scored_dir / "t1"
    tdir.mkdir(parents=True)
    payload = _team_payload(trial_id=trial_id)
    payload["verifier_result"] = {"rewards": {"reward": 0.9}}
    (tdir / "result.json").write_text(json.dumps(payload))
    (tdir / "lock.json").write_text(
        json.dumps({"task": {"digest": DIGEST_V1}, "rubric_revision": "rubric-v1"})
    )
    [scored_cand] = results._read_trial_results(scored_dir).candidates
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], scored_cand.result),
        job_id=job_id,
        _evidence=scored_cand.evidence,
        **_direct_ingest_kwargs(),
    )
    assert session.trials[trial_id]["grade_status"] == "complete"
    assert session.trials[trial_id]["grader_task_digest"] == DIGEST_V1
    assert session.trials[trial_id]["rubric_revision"] == "rubric-v1"
    assert len(session.rewards[trial_id]) == 1

    # Partial replay omits verifier_result and lock.json.
    partial_payload = _team_payload(trial_id=trial_id)
    partial_payload["verifier_result"] = None
    partial_payload.pop("_lock_task_digest", None)
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        partial_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(),
        **_direct_ingest_kwargs(),
    )
    replay_update_keys = session.trial_update_keys[-1]
    assert "grade_status" not in replay_update_keys
    assert "grader_task_digest" not in replay_update_keys
    assert "rubric_revision" not in replay_update_keys
    assert session.trials[trial_id]["grade_status"] == "complete"
    assert session.trials[trial_id]["grader_task_digest"] == DIGEST_V1
    assert session.trials[trial_id]["rubric_revision"] == "rubric-v1"
    assert len(session.rewards[trial_id]) == 1

    # Authoritative re-ingest replaces grade_status and rubric provenance cleanly.
    regrade_dir = tmp_path / "regrade"
    rdir = regrade_dir / "t1"
    rdir.mkdir(parents=True)
    regrade_payload = _team_payload(trial_id=trial_id)
    regrade_payload["verifier_result"] = {"rewards": {"reward": 0.75}}
    (rdir / "result.json").write_text(json.dumps(regrade_payload))
    (rdir / "lock.json").write_text(json.dumps({"task": {"digest": DIGEST_V2}}))
    [regrade_cand] = results._read_trial_results(regrade_dir).candidates
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], regrade_cand.result),
        job_id=job_id,
        _evidence=regrade_cand.evidence,
        **_direct_ingest_kwargs(),
    )
    auth_update_keys = session.trial_update_keys[-1]
    assert {"grade_status", "grader_task_digest", "rubric_revision"} <= auth_update_keys
    assert session.trials[trial_id]["grader_task_digest"] == DIGEST_V2
    assert session.trials[trial_id]["rubric_revision"] is None
    assert session.rewards[trial_id][0]["value"] == 0.75


async def test_incomplete_trajectory_coverage_retains_hub_tokens_and_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A seat without a trace has the hub's tokens beside the other's own, and the hub's
    cost, which has every call, stays the trial's."""
    trial_id = uuid4()
    job_id = uuid4()
    job_dir = tmp_path / "incomplete_cov"
    tdir = job_dir / "roll-call__t1"
    (tdir / "agent" / "hub").mkdir(parents=True)
    (tdir / "agent" / "orchestrator").mkdir(parents=True)
    payload = _team_payload(trial_id=trial_id)
    payload["agent_result"] = {
        "metadata": payload["agent_result"]["metadata"],
    }
    payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    (tdir / "result.json").write_text(json.dumps(payload))
    # Only orchestrator trajectory exists; agent1 trajectory is missing.
    (tdir / "agent" / "orchestrator" / "trajectory.json").write_text(
        json.dumps(
            {
                "agent": {
                    "name": "claude-code",
                    "version": "2.1.0",
                    "model_name": "claude-opus-5-5",
                },
                "steps": [{"step_id": 1, "source": "agent", "message": "hi"}],
                "final_metrics": {
                    "total_prompt_tokens": 120,
                    "total_cached_tokens": 40,
                    "total_completion_tokens": 15,
                    "total_cost_usd": 0.12,
                },
            }
        )
    )
    (tdir / "agent" / "hub" / "usage.json").write_text(
        json.dumps(
            {
                "total": {
                    "requests": 7,
                    "usd": 0.42,
                    "unpriced": 0,
                    "tokens": {"input": 100, "cache_read": 200, "output": 50},
                },
                "agents": {
                    "orchestrator": {
                        "requests": 4,
                        "usd": 0.25,
                        "unpriced": 0,
                        "tokens": {"input": 50, "cache_read": 100, "output": 20},
                    },
                    "agent1": {
                        "requests": 3,
                        "usd": 0.17,
                        "unpriced": 0,
                        "tokens": {"input": 50, "cache_read": 100, "output": 30},
                    },
                },
            }
        )
    )
    session = _MockIngestSession()
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    [cand] = results._read_trial_results(job_dir).candidates
    assert cand.evidence.retained_metrics is not None
    assert cand.evidence.retained_metrics["total_trajectories"] == 2
    assert cand.evidence.retained_metrics["observed_trajectories"] == 1

    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], cand.result),
        job_id=job_id,
        _evidence=cand.evidence,
        **_direct_ingest_kwargs(),
    )
    stored_trial = session.trials[trial_id]
    assert stored_trial["n_input_tokens"] == 120 + (50 + 100)
    assert stored_trial["n_cache_tokens"] == 40 + 100
    assert stored_trial["n_output_tokens"] == 15 + 30
    assert stored_trial["cost_usd"] == 0.42
    assert session.costs[trial_id]["n_input_tokens"] == 270
    assert session.costs[trial_id]["n_cache_tokens"] == 140
    assert session.costs[trial_id]["n_output_tokens"] == 45
    assert session.costs[trial_id]["cost_usd"] == 0.42
    retained_out = stored_trial["harbor_payload"]["_ge_retained_metrics"]
    assert retained_out["known_prompt_tokens"] == 270
    assert retained_out["known_cached_tokens"] == 140
    assert retained_out["known_completion_tokens"] == 45

    # Partial Harbor tokens (input/output present, cache None) must NOT mix hub cache.
    partial_tid = uuid4()
    partial_payload = _team_payload(trial_id=partial_tid)
    partial_payload["agent_result"] = {
        "n_input_tokens": 500,
        "n_cache_tokens": None,
        "n_output_tokens": 80,
        "cost_usd": 0.9,
        "metadata": partial_payload["agent_result"]["metadata"],
    }
    partial_payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        partial_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(team_usage=cand.evidence.team_usage),
        **_direct_ingest_kwargs(),
    )
    # Neither counted every seat, so each amount is known and none is a total.
    assert session.trials[partial_tid]["n_input_tokens"] is None
    assert session.trials[partial_tid]["n_cache_tokens"] is None
    assert session.trials[partial_tid]["n_output_tokens"] is None
    partial_out = session.trials[partial_tid]["harbor_payload"]["_ge_retained_metrics"]
    assert partial_out["known_prompt_tokens"] == 500
    assert partial_out["known_completion_tokens"] == 80


async def test_harbor_placeholder_zero_cost_cleared_before_hub_cost_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor placeholder 0.0 cost clears before adopting priced hub u.cost_usd."""
    trial_id = uuid4()
    job_id = uuid4()
    job_dir = tmp_path / "placeholder_zero"
    tdir = job_dir / "roll-call__t1"
    (tdir / "agent" / "hub").mkdir(parents=True)
    (tdir / "agent" / "orchestrator").mkdir(parents=True)
    payload = _team_payload(trial_id=trial_id)
    payload["agent_result"]["cost_usd"] = 0.0
    payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    (tdir / "result.json").write_text(json.dumps(payload))
    (tdir / "agent" / "orchestrator" / "trajectory.json").write_text(
        json.dumps(
            {
                "agent": {
                    "name": "claude-code",
                    "version": "2.1.0",
                    "model_name": "claude-opus-5-5",
                },
                "steps": [{"step_id": 1, "source": "agent", "message": "hi"}],
                "final_metrics": {
                    "total_prompt_tokens": 100,
                    "total_cached_tokens": 50,
                    "total_completion_tokens": 20,
                },
            }
        )
    )
    (tdir / "agent" / "hub" / "usage.json").write_text(
        json.dumps(
            {
                "total": {
                    "requests": 10,
                    "usd": 0.53,
                    "unpriced": 0,
                    "tokens": {"input": 200, "cache_read": 300, "output": 40},
                },
                "agents": {
                    "orchestrator": {
                        "requests": 6,
                        "usd": 0.33,
                        "unpriced": 0,
                        "tokens": {"input": 120, "cache_read": 180, "output": 25},
                    },
                    "agent1": {
                        "requests": 4,
                        "usd": 0.2,
                        "unpriced": 0,
                        "tokens": {"input": 80, "cache_read": 120, "output": 15},
                    },
                },
            }
        )
    )
    session = _MockIngestSession()
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    [cand] = results._read_trial_results(job_dir).candidates
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], cand.result),
        job_id=job_id,
        _evidence=cand.evidence,
        **_direct_ingest_kwargs(),
    )
    assert session.trials[trial_id]["cost_usd"] == 0.53
    assert session.costs[trial_id]["cost_usd"] == 0.53


async def test_lock_first_rubric_provenance_end_to_end_through_read_trial_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """lock.json wins over forged verifier metadata; rubric_revision stays explicit."""
    session = _MockIngestSession()
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    # Case A: lock.json carries both task.digest and explicit rubric_revision.
    tid_a = uuid4()
    dir_a = tmp_path / "case_a"
    t_a = dir_a / "t1"
    t_a.mkdir(parents=True)
    payload_a = _team_payload(trial_id=tid_a)
    payload_a["verifier_result"] = {
        "rewards": {"reward": 1.0},
        "metadata": {
            "grader_task_digest": DIGEST_V2,
            "rubric_revision": "forged-rev",
        },
    }
    (t_a / "result.json").write_text(json.dumps(payload_a))
    (t_a / "lock.json").write_text(
        json.dumps({"task": {"digest": DIGEST_V1}, "rubric_revision": "lock-rev"})
    )
    [cand_a] = results._read_trial_results(dir_a).candidates
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], cand_a.result),
        job_id=uuid4(),
        _evidence=cand_a.evidence,
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid_a]["grader_task_digest"] == DIGEST_V1
    assert session.trials[tid_a]["rubric_revision"] == "lock-rev"

    # Case B: lock.json has digest only, verifier omits revision -> None.
    tid_b = uuid4()
    dir_b = tmp_path / "case_b"
    t_b = dir_b / "t1"
    t_b.mkdir(parents=True)
    payload_b = _team_payload(trial_id=tid_b)
    payload_b["verifier_result"] = {
        "rewards": {"reward": 1.0},
        "metadata": {"grader_task_digest": DIGEST_V2},
    }
    (t_b / "result.json").write_text(json.dumps(payload_b))
    (t_b / "lock.json").write_text(json.dumps({"task": {"digest": DIGEST_V1}}))
    [cand_b] = results._read_trial_results(dir_b).candidates
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], cand_b.result),
        job_id=uuid4(),
        _evidence=cand_b.evidence,
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid_b]["grader_task_digest"] == DIGEST_V1
    assert session.trials[tid_b]["rubric_revision"] is None

    # Case C: invalid evidence ignores verifier metadata completely.
    tid_c = uuid4()
    payload_c = _team_payload(trial_id=tid_c)
    payload_c.pop("_lock_task_digest", None)
    payload_c["verifier_result"] = {
        "rewards": {"reward": 1.0},
        "metadata": {
            "grader_task_digest": DIGEST_V2,
            "rubric_revision": "untrusted-rev",
        },
    }
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        payload_c,
        job_id=uuid4(),
        _evidence=results._TrialEvidence(
            authority="invalid", reason="artifact_hmac_mismatch"
        ),
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid_c]["grader_task_digest"] is None
    assert session.trials[tid_c]["rubric_revision"] is None

    # Case D: >128-char lock rubric_revision is preserved and still beats verifier.
    tid_d = uuid4()
    dir_d = tmp_path / "case_d"
    t_d = dir_d / "t1"
    t_d.mkdir(parents=True)
    long_rev = "rubric-rev-" + "x" * 160
    payload_d = _team_payload(trial_id=tid_d)
    payload_d["verifier_result"] = {
        "rewards": {"reward": 1.0},
        "metadata": {"rubric_revision": "short-forged-rev"},
    }
    (t_d / "result.json").write_text(json.dumps(payload_d))
    (t_d / "lock.json").write_text(
        json.dumps({"task": {"digest": DIGEST_V1}, "rubric_revision": long_rev})
    )
    [cand_d] = results._read_trial_results(dir_d).candidates
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], cand_d.result),
        job_id=uuid4(),
        _evidence=cand_d.evidence,
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid_d]["rubric_revision"] == long_rev


async def test_withheld_grade_vs_genuine_zero_vs_incomplete_and_errored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reward_valid=False clears scored rows/criteria; genuine 0.0 stays complete."""
    session = _MockIngestSession()
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    # Seed a scored trial with criteria, then withhold via verifier reward_valid=False.
    tid = uuid4()
    job_id = uuid4()
    scored_payload = _team_payload(trial_id=tid)
    scored_payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        scored_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(
            reward_details={
                "reward": {
                    "kind": "programmatic",
                    "score": 1.0,
                    "criteria": [{"name": "c1", "value": 1.0, "weight": 1.0}],
                }
            },
            reward_details_present=True,
        ),
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid]["grade_status"] == "complete"
    assert len(session.rewards[tid]) == 1
    assert len(session.criteria[tid]) == 1

    withheld_payload = _team_payload(trial_id=tid)
    withheld_payload["verifier_result"] = {
        "rewards": {"reward": 0.0},
        "reward_valid": False,
    }
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        withheld_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(
            reward_errors={
                "judge": {
                    "status": "errored",
                    "error": "judge refused",
                    "kind": "judge",
                }
            },
            reward_details_present=False,
        ),
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid]["grade_status"] == "withheld"
    assert session.criteria.get(tid, []) == []
    assert len(session.rewards[tid]) == 1
    assert session.rewards[tid][0]["status"] == "errored"
    assert session.rewards[tid][0]["dimension"] == "judge"

    # Top-level trial_result.reward_valid=False also withholds cleanly.
    tid_top = uuid4()
    top_payload = _team_payload(trial_id=tid_top)
    top_payload["reward_valid"] = False
    top_payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        top_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(),
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid_top]["grade_status"] == "withheld"
    assert session.rewards.get(tid_top, []) == []

    # Genuine reward=0.0 stays grade_status="complete" with scored 0.0 reward row.
    tid_zero = uuid4()
    zero_payload = _team_payload(trial_id=tid_zero)
    zero_payload["verifier_result"] = {"rewards": {"reward": 0.0}}
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        zero_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(),
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid_zero]["grade_status"] == "complete"
    assert session.rewards[tid_zero][0]["status"] == "scored"
    assert session.rewards[tid_zero][0]["value"] == 0.0

    # Empty reward map -> incomplete; errored reward without score -> errored.
    tid_inc = uuid4()
    inc_payload = _team_payload(trial_id=tid_inc)
    inc_payload["verifier_result"] = {"rewards": {}}
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        inc_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(),
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid_inc]["grade_status"] == "incomplete"

    tid_err = uuid4()
    err_payload = _team_payload(trial_id=tid_err)
    err_payload["verifier_result"] = {"rewards": {}}
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        err_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(
            reward_errors={
                "reward": {"status": "errored", "error": "boom", "kind": "judge"}
            }
        ),
        **_direct_ingest_kwargs(),
    )
    assert session.trials[tid_err]["grade_status"] == "errored"


async def test_a_team_run_out_of_time_with_no_reward_scores_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STA-1572: the `reward_valid: false` Harbor writes there withholds nothing."""
    session = _MockIngestSession()
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())
    tid = uuid4()
    phase = {"started_at": "2026-12-22T04:56:00Z", "finished_at": FINISHED.isoformat()}
    payload = _team_payload(trial_id=tid) | {
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "agent_execution": phase,
        "verifier": phase,
        "verifier_result": {"rewards": {}},
        "reward_valid": False,
    }

    await results.ingest_trial_result(
        cast(AsyncSession, session),
        payload,
        job_id=uuid4(),
        _evidence=results._TrialEvidence(),
        **_direct_ingest_kwargs(),
    )

    assert session.trials[tid]["grade_status"] == "complete"
    assert [(r["dimension"], r["value"]) for r in session.rewards[tid]] == [
        ("reward", 0.0)
    ]


async def test_team_member_scrubbing_and_collision_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member string fields scrub cleanly and colliding scrubbed seats fail closed."""
    from ge_core.harbor.team_evidence import TeamMemberEvidence

    session = _MockIngestSession()
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    def fake_scrub(text: str) -> str:
        """Mask synthetic test tokens to verify scrubbing and collision checks."""
        return text.replace("SECRET_A", "[redacted]").replace("SECRET_B", "[redacted]")

    tid = uuid4()
    payload = _team_payload(trial_id=tid)
    payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        payload,
        job_id=uuid4(),
        scrub=fake_scrub,
        _evidence=results._TrialEvidence(
            team_members=(
                TeamMemberEvidence(
                    seat_name="agent1",
                    role="worker-SECRET_A",
                    planned_cli="codex",
                    planned_model="gpt-SECRET_A",
                    observed_cli="codex",
                    observed_model="gpt-SECRET_A",
                    lifecycle_status="startup_failed",
                    assigned=False,
                    assignment_count=0,
                    startup_error="failed with SECRET_A",
                    trajectory_path="agent/SECRET_A/trajectory.json",
                    trace_digest=DIGEST_V1,
                ),
            ),
            team_evidence_authoritative=True,
        ),
        **_direct_ingest_kwargs(),
    )
    [row] = session.team_members[tid]
    assert row["role"] == "worker-[redacted]"
    assert row["startup_error"] == "failed with [redacted]"
    assert row["trajectory_path"] == "agent/[redacted]/trajectory.json"
    assert row["trace_digest"] == DIGEST_V1
    deletes_before = session.team_member_deletes

    # Colliding scrubbed seat names fail closed BEFORE deleting existing rows.
    with pytest.raises(ValueError, match="collide after credential redaction") as exc:
        await results.ingest_trial_result(
            cast(AsyncSession, session),
            payload,
            job_id=uuid4(),
            scrub=fake_scrub,
            _evidence=results._TrialEvidence(
                team_members=(
                    TeamMemberEvidence(
                        seat_name="seat-SECRET_A", lifecycle_status="completed"
                    ),
                    TeamMemberEvidence(
                        seat_name="seat-SECRET_B", lifecycle_status="completed"
                    ),
                ),
                team_evidence_authoritative=True,
            ),
            **_direct_ingest_kwargs(),
        )
    assert results._quarantine_reason(exc.value) == "team-member-collision"
    assert session.team_member_deletes == deletes_before
    assert len(session.team_members[tid]) == 1


async def test_frozen_job_team_seats_wired_in_ingest_and_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ingest and backfill use frozen JobTeamSeat rows (honoring job_id predicate)."""
    job_id = uuid4()
    other_job_id = uuid4()
    trial_id = uuid4()
    frozen = [
        JobTeamSeat(
            job_id=job_id,
            seat_name="orchestrator",
            role="lead",
            cli="claude",
            model="claude-opus-5-5",
            reasoning="high",
            harness_version=None,
            options={},
            is_scripted=False,
            is_override=False,
        ),
        JobTeamSeat(
            job_id=job_id,
            seat_name="agent1",
            role="worker",
            cli="codex",
            model="gpt-6.3-astra",
            reasoning="high",
            harness_version=None,
            options={},
            is_scripted=False,
            is_override=False,
        ),
    ]
    other_seats = [
        JobTeamSeat(
            job_id=other_job_id,
            seat_name="orchestrator",
            role="lead",
            cli="claude",
            model="claude-haiku-5-5",
            reasoning="low",
            harness_version=None,
            options={},
            is_scripted=False,
            is_override=False,
        )
    ]
    # Artifact result.json tries to spoof another model; frozen seats must win.
    spoofed_payload = _team_payload(
        trial_id=trial_id,
        seats={"orchestrator": {"cli": "claude", "model": "spoofed-model"}},
    )
    spoofed_payload["verifier_result"] = {"rewards": {"reward": 1.0}}

    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    labelled = AsyncMock(return_value=False)
    monkeypatch.setattr(results, "record_default_efforts", labelled)
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    # Wrong job_id in DB -> fails closed with NO_MODEL_INFO.
    wrong_session = _MockIngestSession(job_seats=other_seats)
    await results.ingest_trial_result(
        cast(AsyncSession, wrong_session),
        spoofed_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(),
        **_direct_ingest_kwargs(),
    )
    assert wrong_session.trials[trial_id]["evaluation_config"] is None
    assert (
        wrong_session.trials[trial_id]["evaluation_config_unrecorded"]
        == UnrecordedReason.NO_MODEL_INFO.value
    )

    # Matching job_id in DB -> projects evaluation_config from frozen seats only.
    good_session = _MockIngestSession(job_seats=[*frozen, *other_seats])
    await results.ingest_trial_result(
        cast(AsyncSession, good_session),
        spoofed_payload,
        job_id=job_id,
        _evidence=results._TrialEvidence(),
        **_direct_ingest_kwargs(),
    )
    # A plan alone labels no leaderboard or board row: only a log's level does.
    assert labelled.await_args is not None
    assert labelled.await_args.args[-1] == ()
    expected = evaluate_configuration(
        spoofed_payload,
        credential_source=CredentialSource.OWNER_KEYS,
        judge_env={},
        team_seats={
            "orchestrator": {
                "cli": "claude",
                "model": "claude-opus-5-5",
                "reasoning": "high",
                "harness_version": None,
                "is_scripted": False,
                "options": {},
            },
            "agent1": {
                "cli": "codex",
                "model": "gpt-6.3-astra",
                "reasoning": "high",
                "harness_version": None,
                "is_scripted": False,
                "options": {},
            },
        },
    )
    assert not isinstance(expected, UnrecordedReason)
    assert good_session.trials[trial_id]["evaluation_config"] == expected[0]
    assert good_session.trials[trial_id]["evaluation_config_digest"] == expected[1]

    # Backfill path (evaluation_config_backfill.py:302) for direct + regrade + missing.
    regrade_job_id = uuid4()
    missing_job_id = uuid4()
    t_direct = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="t-direct",
        task_name="rex/roll-call",
        agent_name=TEAM_HARNESS,
        credential_source=CredentialSource.OWNER_KEYS,
        harbor_payload=spoofed_payload,
    )
    t_regrade = Trial(
        trial_id=uuid4(),
        job_id=regrade_job_id,
        trial_name="t-regrade",
        task_name="rex/roll-call",
        agent_name=TEAM_HARNESS,
        credential_source=CredentialSource.OWNER_KEYS,
        harbor_payload=spoofed_payload,
    )
    t_missing = Trial(
        trial_id=uuid4(),
        job_id=missing_job_id,
        trial_name="t-missing",
        task_name="rex/roll-call",
        agent_name=TEAM_HARNESS,
        credential_source=CredentialSource.OWNER_KEYS,
        harbor_payload=spoofed_payload,
    )
    job_rows = [
        (job_id, None, None, "gcp_batch", FINISHED, {}),
        (regrade_job_id, t_direct.trial_id, job_id, "gcp_batch", FINISHED, {}),
        (missing_job_id, None, None, "gcp_batch", FINISHED, {}),
    ]
    source_rows = [(job_id, None, None, CredentialSource.OWNER_KEYS)]
    backfill_seat_queries = 0

    async def bf_scalars(stmt: Any) -> list[Any]:
        """Serve trials and frozen JobTeamSeat queries for backfill dry_run."""
        nonlocal backfill_seat_queries
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        if "FROM job_team_seats" in sql:
            backfill_seat_queries += 1
            compiled = stmt.compile(dialect=postgresql.dialect())
            wanted = {
                v
                for val in compiled.params.values()
                for v in (val if isinstance(val, (list, tuple, set)) else [val])
                if isinstance(v, UUID)
            }
            return [s for s in [*frozen, *other_seats] if s.job_id in wanted]
        return [t_direct, t_regrade, t_missing]

    async def bf_execute(stmt: Any) -> Any:
        """Serve lineage/env/route/credential reads for backfill dry_run."""
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        if "FROM job_submissions" in sql and "credential_source" in sql:
            return Rows(source_rows)
        if "FROM job_submissions" in sql and "harbor_job_config" in sql:
            return Rows(job_rows)
        return Rows([])

    monkeypatch.setattr(
        evaluation_config_backfill,
        "self_hosted_route_facts",
        AsyncMock(return_value={}),
    )
    bf_session = cast(
        AsyncSession, SimpleNamespace(scalars=bf_scalars, execute=bf_execute)
    )
    report = await evaluation_config_backfill.backfill_evaluation_configs(
        bf_session, dry_run=True
    )
    assert backfill_seat_queries == 1
    assert set(report.projected_trial_ids) == {t_direct.trial_id, t_regrade.trial_id}
    assert report.unresolved_trial_ids == [t_missing.trial_id]
    assert report.unresolved_reasons == {UnrecordedReason.NO_MODEL_INFO.value: 1}


async def test_a_replay_fills_agents_known_only_from_their_plan() -> None:
    """A run's own record replaces a bare plan, never the other way round."""
    session, trial_id = _MockIngestSession(), uuid4()
    planned = {"agent1": PlannedSeatSpec(cli="codex", reasoning="high")}
    result = {
        "agent_result": {
            "metadata": {"team": {"seats": {"agent1": {"cli": "codex", "exit": 0}}}}
        }
    }
    states = []
    for payload in ({}, result, {}):
        await results._ingest_team_members(
            cast(AsyncSession, session),
            trial_id,
            merge_team_member_evidence(
                (), planned_seats=planned, result_payload=payload
            ),
            authoritative=False,
            scrub=results.shape_scrub,
        )
        states += [row["lifecycle_status"] for row in session.team_members[trial_id]]

    assert states == ["unknown", "completed", "completed"]


@pytest.mark.parametrize("planned", [None, "xhigh"], ids=["unset", "planned"])
async def test_a_replay_leaves_a_lineups_logged_level_alone_in_its_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planned: str | None
) -> None:
    """The row only grows, so what a first read without the files knew must stay out."""
    job_id, trial_id = uuid4(), uuid4()
    seat = JobTeamSeat(
        job_id=job_id,
        seat_name="orchestrator",
        cli="codex",
        model="gpt-6.3-astra",
        reasoning=planned,
        options={},
        is_scripted=False,
        is_override=False,
    )
    session = _MockIngestSession(job_seats=[seat])
    row: set[str] = set()

    async def grow(_session: Any, _digest: str, efforts: Sequence[str]) -> bool:
        """Add to the configuration's row, as its union does."""
        row.update(efforts)
        return False

    monkeypatch.setattr(effective_effort, "record_observed_efforts", grow)
    for name in ("_intern_agent", "_intern_model", "notify_leaderboard_pages"):
        monkeypatch.setattr(results, name, AsyncMock(return_value=None))
    agent = tmp_path / "t1" / "agent" / "orchestrator"
    agent.mkdir(parents=True)
    payload = _team_payload(
        trial_id=trial_id, seats={"orchestrator": {"cli": "codex", "exit": 0}}
    )
    (tmp_path / "t1" / "result.json").write_text(json.dumps(payload))

    async def read() -> set[str]:
        """Ingest what the folder holds now, and return the row after it."""
        [found] = results._read_trial_results(tmp_path).candidates
        await results.ingest_trial_result(
            cast(AsyncSession, session),
            cast(dict[str, Any], found.result),
            job_id=job_id,
            _evidence=found.evidence,
            **_direct_ingest_kwargs(),
        )
        return set(row)

    assert await read() == set()
    log = {"type": "turn_context", "payload": {"effort": "high"}}
    (agent / "trajectory.json").write_text(
        json.dumps({"agent": {"name": "codex"}, "steps": []})
    )
    (agent / "sessions").mkdir()
    (agent / "sessions" / "one.jsonl").write_text(json.dumps(log))
    assert await read() == {"high"}


async def test_round1_malformed_trace_replay_hex_digest_and_authoritative_empty_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed traces stay non-authoritative, non-hex digests drop, empty clears."""
    session = _MockIngestSession()
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    # 1. Malformed trace on replay must not overwrite richer stored member rows.
    tid = uuid4()
    job_id = uuid4()
    good_dir = tmp_path / "good"
    gt = good_dir / "t1"
    (gt / "agent" / "orchestrator").mkdir(parents=True)
    payload = _team_payload(trial_id=tid)
    payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    (gt / "result.json").write_text(json.dumps(payload))
    (gt / "agent" / "orchestrator" / "trajectory.json").write_text(
        json.dumps(
            {
                "agent": {
                    "name": "claude-code",
                    "version": "2.1.0",
                    "model_name": "claude-opus-5-5",
                },
                "steps": [{"step_id": 1, "source": "agent", "message": "ok"}],
                "final_metrics": {
                    "total_prompt_tokens": 500,
                    "total_cached_tokens": 100,
                    "total_completion_tokens": 25,
                    "total_cost_usd": 0.15,
                },
            }
        )
    )
    [good_cand] = results._read_trial_results(good_dir).candidates
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], good_cand.result),
        job_id=job_id,
        _evidence=good_cand.evidence,
        **_direct_ingest_kwargs(),
    )
    stored_before = {r["seat_name"]: r for r in session.team_members[tid]}
    assert stored_before["orchestrator"]["trace_digest"] is not None
    deletes_before = session.team_member_deletes

    bad_dir = tmp_path / "bad_trace_replay"
    bt = bad_dir / "t1"
    (bt / "agent" / "orchestrator").mkdir(parents=True)
    (bt / "result.json").write_text(json.dumps(payload))
    (bt / "agent" / "orchestrator" / "trajectory.json").write_text("{corrupt")
    [bad_cand] = results._read_trial_results(bad_dir).candidates
    assert bad_cand.evidence.team_evidence_authoritative is False
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], bad_cand.result),
        job_id=job_id,
        _evidence=bad_cand.evidence,
        **_direct_ingest_kwargs(),
    )
    assert session.team_member_deletes == deletes_before
    stored_after = {r["seat_name"]: r for r in session.team_members[tid]}
    assert (
        stored_after["orchestrator"]["trace_digest"]
        == stored_before["orchestrator"]["trace_digest"]
    )

    # 2. Authoritative empty team evidence deletes stale TrialTeamMember rows.
    await results._ingest_team_members(
        cast(AsyncSession, session),
        tid,
        (),
        authoritative=True,
        scrub=results.shape_scrub,
    )
    assert session.team_member_deletes == deletes_before + 1
    assert session.team_members.get(tid, []) == []

    # 3. _digest rejects non-hex, uppercase hex, and trailing-newline digests.
    for bad_digest in (
        "sha256:" + "z" * 64,
        "sha256:" + "A" * 64,
        DIGEST_V1 + "\n",
    ):
        assert results._digest(bad_digest) is None
    bad_lock = tmp_path / "bad_lock.json"
    bad_lock.write_text(
        json.dumps(
            {
                "task": {"digest": "sha256:" + "g" * 64},
                "grader_task_digest": "sha256:" + "Z" * 64,
            }
        )
    )
    assert results._read_lock_metadata(bad_lock) == (None, None, None)


def test_absent_result_json_does_not_infer_team_from_agent_subfolders(
    tmp_path: Path,
) -> None:
    """Missing `result.json` must never infer a team solely from `agent/<name>` dirs."""
    trial_dir = tmp_path / "no_result__1"
    trace = trial_dir / "agent" / "scratch_pad" / "trajectory.json"
    trace.parent.mkdir(parents=True)
    trace.write_text(
        json.dumps(
            {
                "agent": {"name": "codex", "version": "0.1.0", "model_name": "m"},
                "steps": [{"step_id": 1, "source": "agent", "message": "hi"}],
                "final_metrics": {
                    "total_prompt_tokens": 500,
                    "total_completion_tokens": 50,
                },
            }
        )
    )
    assert retained_agent_metadata._agent_directories(trial_dir) == [
        trial_dir / "agent"
    ]
    summary = retained_agent_metadata.collect_retained_agent_metrics(trial_dir)
    assert summary is not None
    assert summary["observed_trajectories"] == 0
    assert [t["name"] for t in summary["trajectories"]] == ["no_result__1"]


async def test_custom_launcher_team_ingest_preserves_identity_and_rejects_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit team seats collect members/traces without inferring folders."""
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())
    job_id = uuid4()
    trial_id = uuid4()
    job_dir = tmp_path / "custom_team_job"
    tdir = job_dir / "t_custom"
    for step, seat, ptok, ctok, cost in (
        ("plan", "alpha", 1000, 100, 0.04),
        ("plan", "beta", 500, 50, 0.02),
        ("build", "alpha", 2000, 200, 0.08),
        ("build", "gamma", 400, 40, 0.02),
    ):
        tp = tdir / "steps" / step / "agent" / seat / "trajectory.json"
        tp.parent.mkdir(parents=True)
        tp.write_text(
            json.dumps(
                {
                    "schema_version": "ATIF-v1.2",
                    "agent": {
                        "name": "codex",
                        "version": "0.174.0",
                        "model_name": "gpt-6.3-astra",
                    },
                    "steps": [
                        {"step_id": 1, "source": "agent", "message": f"{step}:{seat}"}
                    ],
                    "final_metrics": {
                        "total_prompt_tokens": ptok,
                        "total_cached_tokens": 0,
                        "total_completion_tokens": ctok,
                        "total_cost_usd": cost,
                    },
                }
            )
        )
    payload = {
        "id": str(trial_id),
        "task_name": "acme/multi",
        "trial_name": "t_custom",
        "agent_info": {"name": "custom-swarm", "version": "2.3.4"},
        "agent_result": None,
        "step_results": [
            {
                "step_name": "plan",
                "agent_result": {
                    "metadata": {
                        "team": {
                            "seats": {
                                "alpha": {
                                    "cli": "codex",
                                    "trajectory": "alpha/trajectory.json",
                                },
                                "beta": {
                                    "cli": "codex",
                                    "trajectory": "beta/trajectory.json",
                                },
                            }
                        }
                    }
                },
            },
            {
                "step_name": "build",
                "agent_result": {
                    "metadata": {
                        "team": {
                            "seats": {
                                "alpha": {
                                    "cli": "codex",
                                    "trajectory": "alpha/trajectory.json",
                                },
                                "gamma": {
                                    "cli": "codex",
                                    "trajectory": "gamma/trajectory.json",
                                },
                            }
                        }
                    }
                },
            },
        ],
        "verifier_result": {"rewards": {"reward": 0.0}},
    }
    (tdir / "result.json").write_text(json.dumps(payload))

    [cand] = results._read_trial_results(job_dir).candidates
    assert cand.evidence.retained_metrics is not None
    assert cand.evidence.retained_metrics["observed_trajectories"] == 4
    assert [m.seat_name for m in cand.evidence.team_members] == [
        "alpha",
        "beta",
        "gamma",
    ]

    session = _MockIngestSession()
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        cast(dict[str, Any], cand.result),
        job_id=job_id,
        _evidence=cand.evidence,
        **_direct_ingest_kwargs(),
    )
    assert session.trials[trial_id]["agent_name"] == "custom-swarm"
    assert session.trials[trial_id]["agent_version"] == "2.3.4"
    assert session.trials[trial_id]["grade_status"] == "complete"
    assert session.rewards[trial_id] == [
        {
            "trial_id": trial_id,
            "dimension": "reward",
            "value": 0.0,
            "status": "scored",
            "error": None,
            "attempts": None,
            "kind": None,
        }
    ]
    by_seat = {r["seat_name"]: r for r in session.team_members[trial_id]}
    assert sorted(by_seat) == ["alpha", "beta", "gamma"]
    assert by_seat["alpha"]["n_input_tokens"] == 3000
    assert by_seat["alpha"]["n_output_tokens"] == 300
    assert (
        by_seat["alpha"]["trajectory_path"] == "steps/build/agent/alpha/trajectory.json"
    )

    # Non-team custom launcher with folder-only decoy must not infer a team.
    decoy_dir = tmp_path / "decoy_job"
    dt = decoy_dir / "t_decoy"
    (dt / "agent" / "scratch_pad").mkdir(parents=True)
    (dt / "agent" / "scratch_pad" / "trajectory.json").write_text(
        json.dumps(
            {
                "agent": {"name": "codex"},
                "steps": [],
                "final_metrics": {"total_prompt_tokens": 500},
            }
        )
    )
    (dt / "result.json").write_text(
        json.dumps(
            {
                "id": str(uuid4()),
                "task_name": "acme/plain",
                "trial_name": "t_decoy",
                "agent_info": {"name": "custom-swarm", "version": "2.3.4"},
                "agent_result": {"n_input_tokens": 100, "n_output_tokens": 20},
                "verifier_result": {"rewards": {"reward": 0.5}},
            }
        )
    )
    [decoy_cand] = results._read_trial_results(decoy_dir).candidates
    assert decoy_cand.evidence.team_members == ()
    assert decoy_cand.evidence.retained_metrics is not None
    assert [
        t["name"] for t in decoy_cand.evidence.retained_metrics["trajectories"]
    ] == ["t_decoy"]


async def test_custom_launcher_untrusted_sidecars_and_regrade_without_grader_seats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distrusted sidecars store zero members; regrades inherit `agent_record` seats."""
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    # 1. Sidecar distrust (`absent` and `invalid`): raw seats persist 0 members.
    for authority, reason in (
        ("absent", "trial_cancelled"),
        ("invalid", "batch_handle_missing"),
    ):
        untrusted_tid = uuid4()
        untrusted_payload = {
            "id": str(untrusted_tid),
            "task_name": "acme/team",
            "trial_name": f"t_{authority}",
            "agent_info": {"name": "custom-swarm", "version": "1.0.0"},
            "agent_result": {
                "metadata": {
                    "team": {
                        "seats": {
                            "alpha": {
                                "cli": "codex",
                                "trajectory": "alpha/trajectory.json",
                            }
                        }
                    }
                }
            },
            "verifier_result": {"rewards": {"reward": 1.0}},
        }
        session = _MockIngestSession()
        await results.ingest_trial_result(
            cast(AsyncSession, session),
            untrusted_payload,
            job_id=uuid4(),
            _evidence=results._TrialEvidence(authority=authority, reason=reason),
            **_direct_ingest_kwargs(),
        )
        assert session.team_members.get(untrusted_tid, []) == []

    # 2. Regrade omits `agent_result`, while `agent_record` carries seats.
    regrade_tid = uuid4()
    agent_record = {
        "id": str(uuid4()),
        "task_name": "acme/team",
        "trial_name": "t_src",
        "agent_info": {"name": "custom-swarm", "version": "1.0.0"},
        "agent_result": {
            "metadata": {
                "team": {
                    "seats": {
                        "alpha": {
                            "cli": "codex",
                            "model": "gpt-6.3-astra",
                            "status": "completed",
                        }
                    }
                }
            }
        },
    }
    grader_payload = {
        "id": str(regrade_tid),
        "task_name": "acme/team",
        "trial_name": "t_regrade",
        "agent_info": {"name": "custom-swarm", "version": "1.0.0"},
        "agent_result": None,
        "config": {"source_trial": {"path": "jobs/src/t_src"}},
        "verifier_result": {"rewards": {"reward": 0.0}},
    }
    src_evidence = results._TrialEvidence(
        authority="batch_attested",
        agent_record=agent_record,
        team_members=results.parse_team_evidence(None, agent_record).members,
        team_evidence_authoritative=False,
    )
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        grader_payload,
        job_id=uuid4(),
        _evidence=src_evidence,
        **_direct_ingest_kwargs(),
    )
    assert session.trials[regrade_tid]["agent_name"] == "custom-swarm"
    assert [r["seat_name"] for r in session.team_members[regrade_tid]] == ["alpha"]
    assert session.rewards[regrade_tid][0]["value"] == 0.0
