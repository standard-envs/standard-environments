"""Single-pass analysis_facts reuse, dead filter removal and batch fact merging."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import Analysis, AnalysisJob
from ge_api.deps import get_current_user, get_session
from ge_api.routers import analyses as analyses_router
from ge_api.services import analyses as analyses_service
from ge_api.services.analyses import (
    AnalysisFacts,
    AnalysisTargetSpec,
    list_analyses,
)
from ge_core.ports.identity import Principal, Role


def _row(
    target_kind: str,
    *,
    index: int = 0,
    round_id: UUID | None = None,
    round_revision: int | None = None,
    group_id: UUID | None = None,
    status: AnalysisStatus = AnalysisStatus.READY,
    submitted_by: str = "other-user",
) -> Analysis:
    """Build one Analysis row with deterministic newest-first timestamps."""
    return Analysis(
        analysis_id=uuid4(),
        target_kind=target_kind,
        round_id=round_id,
        round_revision=round_revision,
        group_id=group_id,
        status=status,
        public_inputs=True,
        owner_only=False,
        submitted_by=submitted_by,
        producer="run-analysis@0.4.0",
        created_at=datetime(2026, 12, 22, 12, 0, tzinfo=UTC) - timedelta(seconds=index),
    )


def _app(session: object, principal: Principal | None = None) -> FastAPI:
    """Mount the analyses router with a contributor principal and mocked session."""
    viewer = principal or Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    application = FastAPI()
    application.include_router(analyses_router.router)
    application.dependency_overrides[get_current_user] = lambda: viewer
    application.dependency_overrides[get_session] = lambda: session
    return application


class _BatchSession:
    """Mock session serving prebuilt pages for `list_analyses`."""

    def __init__(self, batches: list[list[tuple[Analysis, str | None]]]) -> None:
        self._batches = list(batches)
        self.statements: list[sa.Executable] = []

    async def execute(self, statement: sa.Executable) -> MagicMock:
        """Record *statement* and return the next batch of rows."""
        self.statements.append(statement)
        rows = self._batches.pop(0) if self._batches else []
        result = MagicMock()
        result.all.return_value = rows
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize("param", ["custom_benchmark_id", "dataset_id"])
async def test_benchmark_history_route_runs_analysis_facts_once(
    monkeypatch: pytest.MonkeyPatch, param: str
) -> None:
    """Benchmark history computes `analysis_facts` once per request, not twice."""
    round_id = uuid4()
    row = _row(
        "round", round_id=round_id, round_revision=1, status=AnalysisStatus.QUEUED
    )
    job_id, trial_id = uuid4(), uuid4()
    facts = AnalysisFacts(
        job_ids={row.analysis_id: [job_id]},
        trial_ids={row.analysis_id: [trial_id]},
        current_revisions={round_id: 2},
        readable=frozenset({row.analysis_id}),
        cancellable=frozenset({row.analysis_id}),
        deletable=frozenset(),
        stale=frozenset({row.analysis_id}),
        source_ids={},
    )
    calls: list[list[UUID]] = []

    async def spy_facts(session, rows, principal):
        """Record each facts call and return *facts*."""
        calls.append([r.analysis_id for r in rows])
        return facts

    monkeypatch.setattr(analyses_service, "analysis_facts", spy_facts)
    monkeypatch.setattr(analyses_router, "analysis_facts", spy_facts)
    monkeypatch.setattr(
        analyses_router, "_require_benchmark_read", AsyncMock(return_value=None)
    )
    session = _BatchSession([[(row, "Alice")]])
    app = _app(session)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/analyses", params={param: str(uuid4())})

    assert response.status_code == 200
    assert len(calls) == 1
    [item] = response.json()
    assert item["analysis_id"] == str(row.analysis_id)
    assert item["job_ids"] == [str(job_id)]
    assert item["trial_ids"] == [str(trial_id)]
    assert item["current_revision"] == 2
    assert item["stale"] is True
    assert item["can_cancel"] is True
    assert item["can_delete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["group_get", "jobs_post"])
async def test_target_history_routes_run_analysis_facts_once(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """`readable_analyses` reuses `list_analyses`'s facts for GET and POST routes."""
    group_id = uuid4()
    row = _row("run_group", group_id=group_id)
    job_id = uuid4()
    facts = AnalysisFacts(
        job_ids={row.analysis_id: [job_id]},
        trial_ids={},
        current_revisions={},
        readable=frozenset({row.analysis_id}),
        cancellable=frozenset(),
        deletable=frozenset({row.analysis_id}),
        stale=frozenset(),
        source_ids={},
    )
    calls: list[list[UUID]] = []

    async def spy_facts(session, rows, principal):
        """Record each facts call and return *facts*."""
        calls.append([r.analysis_id for r in rows])
        return facts

    monkeypatch.setattr(analyses_service, "analysis_facts", spy_facts)
    monkeypatch.setattr(analyses_router, "analysis_facts", spy_facts)
    monkeypatch.setattr(
        analyses_router, "_target", AsyncMock(return_value=SimpleNamespace())
    )
    session = _BatchSession([[(row, "Bob")]])
    app = _app(session)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        if route == "group_get":
            response = await client.get("/analyses", params={"group_id": str(group_id)})
        else:
            response = await client.post(
                "/analyses/by-jobs", json={"job_ids": [str(job_id)]}
            )

    assert response.status_code == 200
    assert len(calls) == 1
    [item] = response.json()
    assert item["analysis_id"] == str(row.analysis_id)
    assert item["job_ids"] == [str(job_id)]
    assert item["can_delete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "comparisons"),
    [
        ("custom_benchmark", False),
        ("dataset", False),
        ("round", False),
        ("run_group", False),
        ("run_group", True),
        ("jobs", False),
        ("jobs", True),
    ],
)
async def test_list_analyses_drops_dead_shared_analysis_arm_and_keeps_jobs_filter(
    monkeypatch: pytest.MonkeyPatch, mode: str, comparisons: bool
) -> None:
    """`list_analyses` omits sharing in its outer query and keeps
    `shared_analysis_job`."""
    from ge_api.services import run_group_visibility

    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    job_share_calls: list[sa.Select] = []

    assert not hasattr(run_group_visibility, "shared_analysis")
    assert not hasattr(run_group_visibility, "group_trial_evidence_readable_to")

    async def forbid_grants(*args, **kwargs):
        """Fail if `list_analyses` invokes `shared_analysis_grants` on empty pages."""
        raise AssertionError("list_analyses must not call shared_analysis_grants")

    original_shared_analysis_job = analyses_service.shared_analysis_job

    def record_shared_job(caller, job_id):
        """Record `shared_analysis_job` invocations while preserving the real SQL."""
        job_share_calls.append(sa.select(AnalysisJob.job_id))
        return original_shared_analysis_job(caller, job_id)

    monkeypatch.setattr(analyses_service, "shared_analysis_grants", forbid_grants)
    monkeypatch.setattr(analyses_service, "shared_analysis_job", record_shared_job)

    session = _BatchSession([[]])
    spec: AnalysisTargetSpec | None = None
    kwargs: dict[str, object] = {"limit": 26, "comparisons": comparisons}
    if mode == "custom_benchmark":
        kwargs["custom_benchmark_id"] = uuid4()
    elif mode == "dataset":
        kwargs["dataset_id"] = uuid4()
    elif mode == "round":
        spec = AnalysisTargetSpec(kind=AnalysisTarget.ROUND, round_id=uuid4())
    elif mode == "run_group":
        spec = AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=uuid4())
    else:
        spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=(uuid4(),))

    listed, facts = await list_analyses(session, spec, principal, **kwargs)  # type: ignore[arg-type]

    assert listed == []
    assert facts == AnalysisFacts(
        job_ids={}, current_revisions={}, readable=frozenset()
    )
    [stmt] = session.statements
    sql = " ".join(
        str(
            stmt.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).split()
    )
    assert "analyses.public_inputs OR analyses.submitted_by = 'viewer'" in sql
    if mode == "jobs":
        assert len(job_share_calls) == 1
    else:
        assert job_share_calls == []


@pytest.mark.asyncio
async def test_list_analyses_merges_facts_across_two_batches_and_isolates_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Facts merge across 50-row batches and cut-off rows never alter kept ones."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    round_a, round_b, round_c = uuid4(), uuid4(), uuid4()

    b1_round = _row("round", index=0, round_id=round_a, round_revision=2)
    b1_jobs = _row("jobs", index=1, status=AnalysisStatus.QUEUED)
    b1_cmp = _row("comparison", index=2)
    b1_unreadable = [_row("jobs", index=3 + i) for i in range(47)]
    batch1 = [(b1_round, "A"), (b1_jobs, "B"), (b1_cmp, "C")] + [
        (r, "X") for r in b1_unreadable
    ]

    b2_jobs = _row("jobs", index=50)
    b2_round = _row("round", index=51, round_id=round_b, round_revision=4)
    b2_cutoff_shared_round = _row("round", index=52, round_id=round_a, round_revision=1)
    b2_cutoff_new_round = _row("round", index=53, round_id=round_c, round_revision=1)
    b2_unreadable = [_row("jobs", index=54 + i) for i in range(46)]
    batch2 = [
        (b2_jobs, "D"),
        (b2_round, "E"),
        (b2_cutoff_shared_round, "Cut1"),
        (b2_cutoff_new_round, "Cut2"),
    ] + [(r, "Y") for r in b2_unreadable]

    j1, j2, j_cut = uuid4(), uuid4(), uuid4()
    t1, t2, t_cut = uuid4(), uuid4(), uuid4()
    s1, s_cut = uuid4(), uuid4()
    batch_facts = [
        AnalysisFacts(
            job_ids={b1_jobs.analysis_id: [j1], b1_unreadable[0].analysis_id: [j_cut]},
            trial_ids={
                b1_jobs.analysis_id: [t1],
                b1_unreadable[0].analysis_id: [t_cut],
            },
            source_ids={b1_cmp.analysis_id: [s1]},
            current_revisions={round_a: 2},
            readable=frozenset(
                {b1_round.analysis_id, b1_jobs.analysis_id, b1_cmp.analysis_id}
            ),
            cancellable=frozenset({b1_jobs.analysis_id, b1_unreadable[0].analysis_id}),
            deletable=frozenset({b1_cmp.analysis_id, b1_unreadable[0].analysis_id}),
            stale=frozenset({b1_cmp.analysis_id, b1_unreadable[0].analysis_id}),
        ),
        AnalysisFacts(
            job_ids={
                b2_jobs.analysis_id: [j2],
                b2_cutoff_shared_round.analysis_id: [j_cut],
            },
            trial_ids={
                b2_jobs.analysis_id: [t2],
                b2_cutoff_shared_round.analysis_id: [t_cut],
            },
            source_ids={b2_cutoff_shared_round.analysis_id: [s_cut]},
            current_revisions={round_b: 5, round_a: 9, round_c: 7},
            readable=frozenset(
                {
                    b2_jobs.analysis_id,
                    b2_round.analysis_id,
                    b2_cutoff_shared_round.analysis_id,
                    b2_cutoff_new_round.analysis_id,
                }
            ),
            cancellable=frozenset({b2_cutoff_shared_round.analysis_id}),
            deletable=frozenset(
                {b2_jobs.analysis_id, b2_cutoff_shared_round.analysis_id}
            ),
            stale=frozenset(
                {
                    b2_round.analysis_id,
                    b2_cutoff_shared_round.analysis_id,
                    b2_cutoff_new_round.analysis_id,
                }
            ),
        ),
    ]

    async def fake_facts(session, rows, caller):
        """Return prebuilt batch facts for each 50-row slice."""
        return batch_facts.pop(0)

    monkeypatch.setattr(analyses_service, "analysis_facts", fake_facts)
    session = _BatchSession([batch1, batch2])

    listed, facts = await list_analyses(
        session, None, principal, limit=5, custom_benchmark_id=uuid4()
    )

    kept_ids = [
        b1_round.analysis_id,
        b1_jobs.analysis_id,
        b1_cmp.analysis_id,
        b2_jobs.analysis_id,
        b2_round.analysis_id,
    ]
    assert [row.analysis_id for row, _ in listed] == kept_ids
    assert facts.readable == frozenset(kept_ids)
    assert facts.job_ids == {b1_jobs.analysis_id: [j1], b2_jobs.analysis_id: [j2]}
    assert facts.trial_ids == {b1_jobs.analysis_id: [t1], b2_jobs.analysis_id: [t2]}
    assert facts.source_ids == {b1_cmp.analysis_id: [s1]}
    assert facts.cancellable == frozenset({b1_jobs.analysis_id})
    assert facts.deletable == frozenset({b1_cmp.analysis_id, b2_jobs.analysis_id})
    assert facts.stale == frozenset({b1_cmp.analysis_id, b2_round.analysis_id})
    # Cut-off rows in batch 2 must neither inject round_c nor overwrite round_a's 2.
    assert facts.current_revisions == {round_a: 2, round_b: 5}


@pytest.mark.asyncio
async def test_list_analyses_reconciles_round_revision_across_kept_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If two kept batches observe a bumped round revision, both stay consistent."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    round_a = uuid4()
    b1_kept = _row("round", index=0, round_id=round_a, round_revision=2)
    b1_pad = [_row("jobs", index=1 + i) for i in range(49)]
    b2_kept = _row("round", index=50, round_id=round_a, round_revision=2)

    batch_facts = [
        AnalysisFacts(
            job_ids={},
            current_revisions={round_a: 2},
            readable=frozenset({b1_kept.analysis_id}),
            stale=frozenset(),
        ),
        AnalysisFacts(
            job_ids={},
            current_revisions={round_a: 3},
            readable=frozenset({b2_kept.analysis_id}),
            stale=frozenset({b2_kept.analysis_id}),
        ),
    ]

    async def fake_facts(session, rows, caller):
        """Return prebuilt batch facts with an advancing round revision."""
        return batch_facts.pop(0)

    monkeypatch.setattr(analyses_service, "analysis_facts", fake_facts)
    session = _BatchSession(
        [[(b1_kept, "A")] + [(r, "X") for r in b1_pad], [(b2_kept, "B")]]
    )

    listed, facts = await list_analyses(
        session, None, principal, limit=2, dataset_id=uuid4()
    )

    assert [row.analysis_id for row, _ in listed] == [
        b1_kept.analysis_id,
        b2_kept.analysis_id,
    ]
    assert facts.current_revisions == {round_a: 3}
    assert facts.stale == frozenset({b1_kept.analysis_id, b2_kept.analysis_id})
