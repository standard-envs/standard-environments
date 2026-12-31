"""Snapshot projections preserve only admitted, viewer-safe trial data."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import JobSubmission, Trial
from ge_api.schemas import TrialDetail
from ge_api.services import observability
from ge_api.services.evaluation_config import UnrecordedReason
from ge_api.services.observability import (
    _project_trial,
    trial_set,
)
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.trial_projection import trial_read
from ge_api.services.visibility import trial_visible_to
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayUsage
from ge_core.ports.identity import Principal, Role
from ge_core.reward_map import RewardMapRow

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
FINISHED = datetime(2026, 12, 1, tzinfo=UTC)


def _trial(**fields: Any) -> Trial:
    """A transient trial shaped as ingest stores it, owned by `OWNER`."""
    return Trial(
        **{
            "trial_id": uuid4(),
            "job_id": uuid4(),
            "trial_name": "task__abc",
            "trial_uri": "file:///Users/op/jobs/task__abc",
            "task_id": None,
            "task_name": "task",
            "agent_name": "codex",
            "model_name": "gpt-6",
            "credential_source": CredentialSource.UNKNOWN,
            "submitted_by": OWNER.user_id,
            "owner_only": False,
            "finished_at": FINISHED,
            "harbor_payload": {"agent_result": {"n_output_tokens": 3}},
            "evaluation_config_digest": None,
            "evaluation_config_unrecorded": UnrecordedReason.NO_MODEL_INFO,
            **fields,
        }
    )


def _project(
    trial: Trial,
    *,
    principal: Principal = OWNER,
    job: JobSubmission | None = None,
    job_trial_count: int = 1,
) -> dict[str, Any]:
    """Run the production snapshot projection with empty score and judge rows."""
    return _project_trial(
        trial,
        RewardMapRow(),
        principal,
        job,
        [],
        [],
        None,
        job_trial_count,
        False,
    )


def _failed_payload(phase: str, code: str) -> dict[str, Any]:
    """A failed attempt's payload as ingest stores it, its agent window started."""
    record = {"phase": phase, "code": code, "message": None, "retryable": True}
    return {
        ATTEMPT_OUTCOME_KEY: "failed",
        ATTEMPT_FAILURE_KEY: record,
        "agent_execution": {"started_at": "2026-12-22T00:00:00Z", "finished_at": None},
    }


@pytest.mark.parametrize(
    ("phase", "code", "output", "regrade", "expected"),
    [
        ("verifier", "verifier_not_scored", 9, False, "grader"),
        ("agent", "agent_environment_error", 9, False, "agent"),
        ("agent", "agent_environment_error", 0, False, "system"),
        ("agent", "task_image_build_failed", None, False, "system"),
        ("verifier", "capacity_unavailable", 9, False, "system"),
        ("agent", "agent_environment_error", 9, True, "grader"),
    ],
)
def test_a_failed_trial_names_whose_failure_it_was(
    phase: str, code: str, output: int | None, regrade: bool, expected: str
) -> None:
    """The class reads the attempt's own record, output and regrade link."""
    trial = _trial(harbor_payload=_failed_payload(phase, code), n_output_tokens=output)
    job = JobSubmission(
        job_id=trial.job_id,
        purged_at=None,
        failure_reason=code,
        retry_of_trial_id=uuid4() if regrade else None,
    )

    assert _project(trial, job=job)["failure_class"] == expected
    # A viewer who does not own the trial reads the same class.
    assert _project(trial, job=job, principal=STRANGER)["failure_class"] == expected


def test_a_failed_trial_with_no_job_is_classed_by_its_own_record() -> None:
    """An imported trial has no job reason or regrade link to read."""
    trial = _trial(
        job_id=None, harbor_payload=_failed_payload("verifier", "verifier_not_scored")
    )

    assert _project(trial)["failure_class"] == "grader"


@pytest.mark.parametrize("exception", [None, "VerifierTimeoutError"])
def test_a_trial_with_no_failed_attempt_has_a_null_failure_class(
    exception: str | None,
) -> None:
    """A scored or void trial says so with null; the standalone read omits the field."""
    trial = _trial(exception_type=exception)
    projected = _project(trial)

    assert "failure_class" in projected and projected["failure_class"] is None
    standalone = TrialDetail.model_validate(trial_read(trial, OWNER, scored=False))
    assert "failure_class" not in standalone.model_dump(mode="json")


def test_job_scoped_gateway_usage_is_retained_only_for_a_single_trial() -> None:
    """A job's totals belong to its sole trial and are omitted for siblings."""
    usage = GatewayUsage(
        requests=2,
        prompt_tokens=10,
        completion_tokens=5,
        spend_usd=1.25,
        failed_requests=1,
    ).projection()
    trial = _trial(harbor_payload={"_ge_gateway_usage": usage})
    job = JobSubmission(job_id=trial.job_id, purged_at=None)

    single = _project(trial, job=job, job_trial_count=1)
    several = _project(trial, job=job, job_trial_count=2)

    assert single["harbor_payload"]["_ge_gateway_usage"] == {
        "requests": 2,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "spend_usd": 1.25,
        "failed_requests": 1,
        "scope": "job",
    }
    assert "_ge_gateway_usage" not in several["harbor_payload"]


def test_trial_scoped_gateway_usage_remains_on_a_multi_trial_job() -> None:
    """A per-trial counter stays attributable when sibling trials share the job."""
    usage = {"scope": "trial", "requests": 40, "failed_requests": 2}
    trial = _trial(harbor_payload={"_ge_gateway_usage": usage})
    job = JobSubmission(job_id=trial.job_id, purged_at=None)

    projected = _project(trial, job=job, job_trial_count=2)

    assert projected["harbor_payload"].get("_ge_gateway_usage") == usage


def test_snapshot_keeps_only_chart_payload_fields_and_step_fields() -> None:
    """Owner charts keep timing fields and drop full results and configuration."""
    payload = {
        "agent_execution": {"started_at": "a", "finished_at": "b"},
        "agent_setup": {"started_at": "c"},
        "environment_setup": {"started_at": "d"},
        "verifier": {"started_at": "e"},
        "_ge_gateway_usage": {"scope": "trial", "requests": 40, "failed_requests": 2},
        "agent_result": {"n_output_tokens": 3},
        "config": {"agent": {"api_key": "private"}},
        "step_results": [
            {
                "step_name": "solve",
                "agent_execution": {"finished_at": "f"},
                "agent_result": {"n_output_tokens": 3},
                "verifier_result": {"reward": 1},
                "secret": "drop",
            }
        ],
    }
    trial = _trial(harbor_payload=payload)
    job = JobSubmission(job_id=trial.job_id, purged_at=None)

    projected = _project(trial, job=job)

    assert projected["harbor_payload"] == {
        "agent_execution": {"started_at": "a", "finished_at": "b"},
        "agent_setup": {"started_at": "c"},
        "environment_setup": {"started_at": "d"},
        "verifier": {"started_at": "e"},
        "_ge_gateway_usage": {"scope": "trial", "requests": 40, "failed_requests": 2},
        "step_results": [
            {
                "step_name": "solve",
                "agent_execution": {"finished_at": "f"},
                "agent_result": {"n_output_tokens": 3},
                "verifier_result": {"reward": 1},
            }
        ],
    }


def test_a_steps_snapshot_rewards_leave_out_declared_seat_scores() -> None:
    """The charts and the export list a step's rewards as the team's dimensions."""
    seats = {"seat_scores_v1": 1, "seat_scores/lead": 0.5, "seat_not_used/dev": 1}
    undeclared = {"rewards": {"reward": 1, "seat_scores/lead": 0.5}}
    steps = [
        {
            "verifier_result": {
                "rewards": {"reward": 0.25, **seats},
                "reward_valid": True,
            }
        },
        {"verifier_result": undeclared},
        {"verifier_result": {"rewards": None}},
        {"verifier_result": None},
    ]
    trial = _trial(harbor_payload={"step_results": steps})
    job = JobSubmission(job_id=trial.job_id, purged_at=None)

    projected = _project(trial, job=job)["harbor_payload"]["step_results"]

    assert projected == [
        {"verifier_result": {"rewards": {"reward": 0.25}, "reward_valid": True}},
        *steps[1:],
    ]


def test_a_stranger_gets_no_snapshot_payload_or_operator_path() -> None:
    """Public trial fields do not expose the owner's path or retained payload."""
    trial = _trial(
        harbor_payload={
            "agent_execution": {"finished_at": "done"},
            "_ge_gateway_usage": {
                "scope": "trial",
                "requests": 40,
                "failed_requests": 2,
            },
        }
    )
    job = JobSubmission(job_id=trial.job_id, purged_at=None)

    projected = _project(trial, principal=STRANGER, job=job)

    assert projected["redacted"] is True
    assert (projected["trial_uri"], projected["submitted_by"]) == (None, None)
    assert projected["harbor_payload"] == {}


def test_a_purged_job_has_no_snapshot_payload_for_its_owner() -> None:
    """Purging a job's files removes its chart payload from the snapshot."""
    trial = _trial(harbor_payload={"agent_execution": {"finished_at": "done"}})
    job = JobSubmission(job_id=trial.job_id, purged_at=FINISHED)

    projected = _project(trial, job=job)

    assert projected["redacted"] is False
    assert projected["harbor_payload"] == {}


def test_snapshot_entry_limit_counts_repeated_trial_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The posted-list cap applies before duplicate ids collapse into a set."""
    monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", 2)
    trial_id = uuid4()
    with pytest.raises(HTTPException) as refused:
        trial_set([trial_id] * 3)

    assert refused.value.status_code == 413
    assert refused.value.detail == "Comparison exceeds the snapshot size limit"


def _literal_sql(statement: Any, values: Any = None) -> str:
    """Compile a captured query with its caller and trial IDs visible."""
    return str(
        statement.params(values or {}).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


async def test_plainly_visible_members_skip_the_lineage_read() -> None:
    """Trial sets admitted by the plain visibility query need no lineage lookup."""
    trial_id = uuid4()
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = []
    session.scalar.return_value = False

    assert await observability.trial_set_readable(session, OWNER, frozenset({trial_id}))

    plain = _literal_sql(*session.scalars.await_args.args)
    assert f"'{trial_id}'" in plain
    assert re.search(
        r"AS (anon_\d+) WHERE NOT \(EXISTS \(SELECT \* FROM trials "
        r"WHERE trials\.trial_id = \1\.trial_id",
        " ".join(plain.split()),
    )
    assert "trials.submitted_by = 'owner'" in plain
    assert "job_submissions.purged_at IS NOT NULL" in plain
    session.scalar.assert_not_awaited()


async def test_trial_set_refuses_a_member_invisible_after_lineage_check() -> None:
    """Only pending members need the second visibility check to admit the set."""
    plain_id, pending_id = uuid4(), uuid4()
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = [pending_id]
    session.scalar.return_value = True

    with pytest.raises(HTTPException) as refused:
        await observability.authorize_trial_set(
            session, OWNER, frozenset({plain_id, pending_id})
        )

    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "Trials unavailable",
    )
    remaining = _literal_sql(*session.scalar.await_args.args)
    assert f"'{pending_id}'" in remaining
    assert f"'{plain_id}'" not in remaining
    assert re.search(
        r"AS (anon_\d+) WHERE NOT \(EXISTS \(SELECT \* FROM trials "
        r"WHERE trials\.trial_id = \1\.trial_id",
        " ".join(remaining.split()),
    )


async def test_trial_set_lineage_check_scopes_candidates_with_positive_exists() -> None:
    """The second trial-set pass anchors shared-job lineage to pending trials' jobs
    using an aliased subquery and positive EXISTS inside the enclosing EXISTS."""
    pending_id = uuid4()
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = [pending_id]
    session.scalar.return_value = False

    assert await observability.trial_set_readable(
        session, OWNER, frozenset({pending_id})
    )

    stmt, values = session.scalar.await_args.args
    compiled = stmt.params(values).compile(dialect=postgresql.dialect())
    flat = " ".join(str(compiled).split())
    assert [pending_id] in compiled.params.values()
    assert re.search(
        r"FROM trials AS candidate_trial WHERE "
        r"candidate_trial\.trial_id = ANY \(%\(\w+\)s::UUID\[\]\) "
        r"AND candidate_trial\.job_id IS NOT NULL",
        flat,
    )
    assert re.search(
        r"EXISTS \(SELECT 1 FROM (anon_\d+) WHERE \1\.job_id = trials\.job_id\)",
        flat,
    )


def test_shared_job_exists_uses_exists_and_keeps_parents_unconstrained() -> None:
    """Positive-membership helper compiles to EXISTS while keeping shared_job IN and
    leaving recursive parents and shared_all unconstrained by candidates."""
    from ge_api.services.benchmark_access import (
        _shared_job_ids,
        shared_job,
        shared_job_exists,
    )

    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    cand_trial = aliased(Trial, name="cand_trial")
    trial_id = uuid4()
    candidates = (
        sa.select(cand_trial.job_id)
        .where(cand_trial.trial_id == trial_id, cand_trial.job_id.is_not(None))
        .distinct()
    )

    exists_clause = shared_job_exists(viewer, Trial.job_id, candidates)
    in_clause = shared_job(viewer, Trial.job_id, candidate_job_ids=candidates)

    assert isinstance(exists_clause, sa.Exists)
    assert isinstance(in_clause, sa.sql.elements.BinaryExpression)
    assert in_clause.operator is sa.sql.operators.in_op

    compiled_exists = (
        sa.select(Trial.trial_id)
        .where(exists_clause)
        .compile(dialect=postgresql.dialect())
    )
    sql_exists = " ".join(str(compiled_exists).split())
    assert "EXISTS (SELECT 1 FROM " in sql_exists
    assert "AS cand_trial WHERE cand_trial.trial_id =" in sql_exists
    assert trial_id in compiled_exists.params.values()

    # Recursive term, direct_jobs, and shared_all must stay unconstrained.
    ids = _shared_job_ids(viewer, candidate_job_ids=candidates)
    direct_jobs, _ = ids.selects
    assert "cand_trial" not in str(direct_jobs.compile(dialect=postgresql.dialect()))
    sql_ids = " ".join(str(ids.compile(dialect=postgresql.dialect())).split())
    assert sql_ids.count("AS cand_trial") == 1
    before_step, after_step = sql_ids.split("shared_source_trial", 1)
    assert before_step.count("AS cand_trial") == 1
    assert "cand_trial" not in after_step
    assert "cand_trial" in str(
        sa.select(Trial.trial_id).where(in_clause).compile(dialect=postgresql.dialect())
    )


def test_only_shared_job_limits_its_sets_to_the_candidates() -> None:
    """`shared_job` builds the candidates' memberships only; an EXISTS caller, whose
    direct set may hold a job outside its candidates, keeps the whole set."""
    from ge_api.services.benchmark_access import shared_job, shared_job_exists

    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    wanted = uuid4()

    def sql(clause: sa.ColumnElement[bool]) -> str:
        """The rule as literal SQL on one line."""
        return " ".join(_literal_sql(sa.select(Trial.trial_id).where(clause)).split())

    limited = sql(shared_job(viewer, Trial.job_id, candidate_job_ids=(wanted,)))
    slot_version = "job_version.task_id = run_group_attempt_executions.task_id"
    assert limited.count(slot_version) == 2
    for table in ("run_group_jobs", "run_group_attempt_executions"):
        only = f"{table}.job_id IN ('{wanted}')"
        assert limited.count(only) == 1
        assert only not in sql(shared_job_exists(viewer, Trial.job_id, (wanted,)))
        assert f"{table}.job_id IN" not in sql(shared_job(viewer, Trial.job_id))


def test_job_and_trial_rules_limit_the_organization_set_to_the_candidates() -> None:
    """A keyed check builds only the candidates' organization runs; without candidates
    the whole set stays."""
    viewer, wanted = Principal(user_id="viewer", role=Role.CONTRIBUTOR), uuid4()
    # Only the organization rule reads `job_submissions` unaliased by job id.
    only = f"job_submissions.job_id IN ('{wanted}')"
    for rule in (job_visible_to, trial_visible_to):
        limited = _literal_sql(sa.select(rule(viewer, candidate_job_ids=(wanted,))))
        assert limited.count(only) == 4
        assert str(wanted) not in _literal_sql(sa.select(rule(viewer)))
        assert "job_submissions.job_id IN ('" not in _literal_sql(
            sa.select(rule(viewer))
        )


def test_trial_readable_builds_evidence_clause_once_per_call() -> None:
    """Build trial evidence once; candidates limit the lineage seed, and for a
    `shared_job` read its two shared and four organization reads, never the step."""
    from ge_api.services import visibility

    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    admin = Principal(user_id="admin", role=Role.ADMIN)
    cands = (uuid4(),)

    # (call, must_have, must_not_have, reads the candidates limit)
    cases: list[tuple[Any, list[str], list[str], int | None]] = [
        (
            lambda: visibility.trial_readable_to(viewer),
            ["trials.job_id IN (SELECT", "organization_members"],
            ["purged_at IS NOT NULL"],
            0,
        ),
        (
            lambda: visibility.trial_readable_to(viewer, candidate_job_ids=cands),
            ["trials.job_id IN (SELECT", "organization_members"],
            ["purged_at IS NOT NULL"],
            7,
        ),
        (
            lambda: visibility.trial_readable_to(admin),
            [],
            ["run_groups", "purged_at IS NOT NULL"],
            None,
        ),
        (
            lambda: visibility.trial_readable_to(None),
            ["tasks.visibility"],
            ["run_groups"],
            None,
        ),
        (
            lambda: visibility.trial_readable_to(None, benchmark_id=uuid4()),
            ["trials.job_id IN (SELECT", "custom_benchmarks"],
            ["organization_members"],
            0,
        ),
        (
            lambda: visibility.trial_visible_to_candidates(viewer, cands),
            [
                "purged_at IS NOT NULL",
                "EXISTS (SELECT 1 FROM",
                "organization_members",
            ],
            [],
            1,
        ),
        (
            lambda: visibility.trial_visible_to_candidates(admin, cands),
            [],
            ["run_groups", "purged_at IS NOT NULL"],
            None,
        ),
    ]
    for call, must_have, must_not_have, expect_cand in cases:
        with patch.object(
            visibility,
            "trial_evidence_allowed",
            wraps=visibility.trial_evidence_allowed,
        ) as spy:
            clause = call()
            assert spy.call_count == 1
        compiled = (
            sa.select(Trial.trial_id)
            .where(clause)
            .compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"render_postcompile": True},
            )
        )
        sql = " ".join(str(compiled).split())
        for needle in must_have:
            assert needle in sql
        for forbidden in must_not_have:
            assert forbidden not in sql
        if expect_cand:
            cand_keys = [k for k, v in compiled.params.items() if v == cands[0]]
            assert len(cand_keys) == expect_cand
            before_step, after_step = sql.split("shared_source_trial", 1)
            seeds = [
                key
                for key in cand_keys
                if re.search(
                    rf"job_submissions_\d+\.job_id IN \(%\({key}\)s::UUID\)",
                    before_step,
                )
            ]
            assert len(seeds) == 1
            # The recursive step ends where the next shared-run read starts.
            step = (
                after_step.split("run_group_jobs", 1)[0]
                if expect_cand > 1
                else after_step
            )
            assert not [key for key in cand_keys if f"%({key})s" in step]
        elif expect_cand == 0:
            assert cands[0] not in compiled.params.values()
            before_step, _ = sql.split("shared_source_trial", 1)
            assert not re.search(r"job_submissions_\d+\.job_id IN \(", before_step)


def test_snapshot_scores_a_custom_lineup_by_its_net_reward() -> None:
    """The chart keeps the team's failed aggregate even on a mapped task."""
    from row_shape_support import scored_reward

    from ge_api.schemas import TrialRewardRead

    trial = _trial(
        harbor_payload={
            "agent_result": {
                "metadata": {"team": {"seats": {"lead": {"cli": "claude"}}}}
            }
        }
    )
    rewards = [
        TrialRewardRead.model_validate(scored_reward(trial.trial_id, dimension, value))
        for dimension, value in [("quality", 1.0), ("reward", 0.0)]
    ]
    result = _project_trial(
        trial,
        RewardMapRow(score="quality", passed="quality"),
        OWNER,
        None,
        rewards,
        [],
        None,
        1,
        True,
    )
    assert (result["reward_dimension"], result["reward"], result["solved"]) == (
        "reward",
        0.0,
        False,
    )
