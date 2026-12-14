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
from ge_api.services import observability
from ge_api.services.evaluation_config import UnrecordedReason
from ge_api.services.observability import (
    _project_trial,
    trial_set,
)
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


def _literal_sql(statement: Any) -> str:
    """Compile a captured query with its caller and trial IDs visible."""
    return str(
        statement.compile(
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

    plain = _literal_sql(session.scalars.await_args.args[0])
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
    remaining = _literal_sql(session.scalar.await_args.args[0])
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

    stmt = session.scalar.await_args.args[0]
    compiled = stmt.compile(dialect=postgresql.dialect())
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


def test_trial_readable_builds_evidence_clause_once_per_call() -> None:
    """trial_readable_to and trial_visible_to_candidates build trial_evidence_allowed
    once per call, anchor candidate_job_ids strictly to the recursive seed, and keep
    unscoped, admin, and purge SQL shapes intact."""
    from ge_api.services import visibility

    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    admin = Principal(user_id="admin", role=Role.ADMIN)
    cands = (uuid4(),)

    # (call, must_have, must_not_have, expect_candidate_seed)
    cases: list[tuple[Any, list[str], list[str], bool | None]] = [
        (
            lambda: visibility.trial_readable_to(viewer),
            ["trials.job_id IN (SELECT", "organization_members"],
            ["purged_at IS NOT NULL"],
            False,
        ),
        (
            lambda: visibility.trial_readable_to(viewer, candidate_job_ids=cands),
            ["trials.job_id IN (SELECT", "organization_members"],
            ["purged_at IS NOT NULL"],
            True,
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
            False,
        ),
        (
            lambda: visibility.trial_visible_to_candidates(viewer, cands),
            [
                "purged_at IS NOT NULL",
                "EXISTS (SELECT 1 FROM",
                "organization_members",
            ],
            [],
            True,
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
        if expect_cand is True:
            cand_keys = [k for k, v in compiled.params.items() if v == cands[0]]
            assert len(cand_keys) == 1
            placeholder = f"%({cand_keys[0]})s"
            before_step, after_step = sql.split("shared_source_trial", 1)
            assert re.search(
                rf"job_submissions_\d+\.job_id IN \({re.escape(placeholder)}::UUID\)",
                before_step,
            )
            assert placeholder not in after_step
        elif expect_cand is False:
            assert cands[0] not in compiled.params.values()
            before_step, _ = sql.split("shared_source_trial", 1)
            assert not re.search(r"job_submissions_\d+\.job_id IN \(", before_step)
