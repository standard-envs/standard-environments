"""One read of the grades a viewer may see feeds both the regrade counts and judging."""

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.schemas import JudgeSelectorsRead
from ge_api.services import analyze_judging, analyze_stats
from ge_api.services.analyze_judging import board_judging, visible_grades
from ge_core.ports.identity import Principal, Role

HAIKU, LUNA = "anthropic/claude-haiku-5-5", "openai/gpt-6-luna"
CONTRIBUTOR = Principal(user_id="user-contrib", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="user-admin", role=Role.ADMIN)


def _grade(run, grade_trial, job, reward, **extra: Any) -> SimpleNamespace:
    """One row as the grade read returns it, with production's 13 columns."""
    return SimpleNamespace(
        run_trial_id=run,
        grade_trial_id=grade_trial,
        grading_job_id=job,
        reward=reward,
        status=extra.get("status", "scored" if reward is not None else "errored"),
        task_id=extra.get("task_id"),
        task_digest=None,
        task_version=extra.get("task_version", 1),
        task_row_digest=None,
        retry_of_trial_id=extra.get("retry_of_trial_id"),
        source_agent_job_id=extra.get("source_agent_job_id"),
        retained_output_ref=None,
        source_evidence_digest=None,
    )


class _Result:
    """A result whose rows are *rows*."""

    def __init__(self, rows: list[Any]) -> None:
        """Hold *rows*."""
        self.rows = rows

    def all(self) -> list[Any]:
        """Every row."""
        return self.rows

    def __iter__(self):
        """Iterate the rows."""
        return iter(self.rows)


class _Session:
    """Records every statement, compiled for PostgreSQL, and answers the grade read."""

    def __init__(self, grades: list[Any]) -> None:
        """Answer a `trial_grades` read with *grades*."""
        self.grades = grades
        self.sql: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def execute(self, stmt: Any, *_: Any) -> _Result:
        """Run one statement against the recorded rows."""
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.sql.append(sql)
        self.params.append(dict(compiled.params))
        return _Result(self.grades if "FROM trial_grades" in sql else [])

    async def scalars(self, stmt: Any, *_: Any) -> _Result:
        """Run one scalars statement: the status's task ids, then no config keys."""
        self.sql.append(str(stmt.compile(dialect=postgresql.dialect())))
        return _Result([])


@pytest.mark.asyncio
@pytest.mark.parametrize("principal", [ADMIN, CONTRIBUTOR], ids=["admin", "contrib"])
async def test_a_status_reads_the_viewers_grades_in_one_statement(
    monkeypatch: pytest.MonkeyPatch, principal: Principal
) -> None:
    """`_status` reads `trial_grades` once, after its placeholder check, and both stats
    come from those rows."""
    run_a, run_b, job = uuid4(), uuid4(), uuid4()
    grades = [
        _grade(run_a, run_a, job, 0.5),
        _grade(run_a, uuid4(), job, 0.7, retry_of_trial_id=run_a),
        _grade(run_b, run_b, job, None),
    ]
    session = _Session(grades)

    async def building(*_: Any) -> bool:
        """The build check, recorded among the statements in the order it ran."""
        session.sql.append("_building")
        return False

    for name, value in (
        ("scores_state", (False, False)),
        ("marks_of", {}),
        ("board_invented_claims", {}),
    ):
        monkeypatch.setattr(analyze_stats, name, AsyncMock(return_value=value))
    monkeypatch.setattr(analyze_stats, "_building", building)
    monkeypatch.setattr(
        analyze_judging, "judge_selectors_for_jobs", AsyncMock(return_value={})
    )
    stored = SimpleNamespace(
        board_id=uuid4(),
        computed_at=datetime(2026, 12, 13, tzinfo=UTC),
        trial_ids=[run_a, run_b],
    )
    status = await analyze_stats._status(
        session, principal, stored, None, sa.select(sa.literal(uuid4())), False
    )
    [grade_read] = [
        i for i, sql in enumerate(session.sql) if "FROM trial_grades" in sql
    ]
    # The placeholder check runs before the grade read, as a build can finish during it.
    assert session.sql.index("_building") < grade_read
    assert status["regrades"] == {"regraded": 1, "graded": 1}
    assert [(j["judge"], j["grades"]) for j in status["judging"]["judges"]] == [
        ("no judge", 2)
    ]


@pytest.mark.asyncio
async def test_a_null_reward_counts_in_neither_grader_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A null reward is in no regrade count and nowhere in judging: no label, no
    selector lookup, no root source, no contract and no count."""
    task = uuid4()
    run_a, run_b, run_c = uuid4(), uuid4(), uuid4()
    luna_a, haiku_a, agy_b, agy_c, luna_c, haiku_c = (uuid4() for _ in range(6))
    src_a, src_c, src_from_null_root = uuid4(), uuid4(), uuid4()
    grades = [
        # Run A: two judges, both rewarded.
        _grade(run_a, run_a, luna_a, 0.9, task_id=task, source_agent_job_id=src_a),
        _grade(
            run_a,
            uuid4(),
            haiku_a,
            0.4,
            task_id=task,
            retry_of_trial_id=run_a,
            source_agent_job_id=src_a,
        ),
        # Run B: one grade, its reward null.
        _grade(run_b, run_b, agy_b, None, task_id=task),
        # Run C: a null-reward root grade and two legacy regrades with rewards.
        _grade(
            run_c,
            run_c,
            agy_c,
            None,
            task_id=task,
            source_agent_job_id=src_from_null_root,
        ),
        _grade(run_c, uuid4(), luna_c, 0.8, task_id=task, retry_of_trial_id=run_c),
        _grade(
            run_c,
            uuid4(),
            haiku_c,
            0.7,
            task_id=task,
            retry_of_trial_id=run_c,
            task_version=2,
        ),
    ]
    selectors = AsyncMock(
        return_value={
            luna_a: JudgeSelectorsRead(backend="codex", model="gpt-6-luna"),
            luna_c: JudgeSelectorsRead(backend="codex", model="gpt-6-luna"),
            haiku_a: JudgeSelectorsRead(
                backend="claude-code", model="claude-haiku-5-5"
            ),
            haiku_c: JudgeSelectorsRead(
                backend="claude-code", model="claude-haiku-5-5"
            ),
        }
    )
    legacy = AsyncMock(return_value={run_c: src_c})
    contracts = AsyncMock(return_value={})
    monkeypatch.setattr(analyze_judging, "judge_selectors_for_jobs", selectors)
    monkeypatch.setattr(analyze_judging, "_legacy_root_source_jobs", legacy)
    monkeypatch.setattr(analyze_judging, "reward_rows", contracts)
    monkeypatch.setattr(
        analyze_judging,
        "run_configs",
        AsyncMock(return_value={run_a: {"cA"}, run_b: {"cB"}, run_c: {"cC"}}),
    )
    session = SimpleNamespace()

    assert analyze_stats._regrades(grades) == {"regraded": 2, "graded": 2}
    out = await board_judging(session, uuid4(), grades)

    assert out["judges"] == [
        {"judge": HAIKU, "grades": 2, "runs": 2},
        {"judge": LUNA, "grades": 2, "runs": 2},
    ]
    assert out["groups"] == [{"config": "cA", "runs": 1}, {"config": "cC", "runs": 1}]
    selectors.assert_awaited_once_with(session, {luna_a, haiku_a, luna_c, haiku_c})
    # Run C's root grade has no reward, so its source comes from the legacy lookup.
    legacy.assert_awaited_once_with(session, {run_c})
    contracts.assert_awaited_once_with(session, {task})


@pytest.mark.asyncio
async def test_the_grade_read_keeps_both_visibility_predicates_and_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One statement: distinct roots joined to grades, lateral visibility fences,
    aliased outer task join, every reward, in submission order."""
    seen: list[Any] = []

    def marker(name: str):
        """A predicate stand-in that records the viewer it was built for."""

        def build(
            principal: Principal, *, candidate_job_ids: Any = None
        ) -> sa.ColumnElement[bool]:
            """A marker clause for *principal*."""
            seen.append((name, principal, candidate_job_ids))
            return sa.literal_column(name, sa.Boolean)

        return build

    monkeypatch.setattr(analyze_judging, "job_visible_to", marker("job_marker"))
    monkeypatch.setattr(analyze_judging, "trial_visible_to", marker("trial_marker"))
    session = _Session([])
    trial_ids = [uuid4(), uuid4()]

    assert await visible_grades(session, CONTRIBUTOR, trial_ids) == []

    [sql] = session.sql
    [params] = session.params
    flat = " ".join(sql.split())
    assert len(seen) == 2
    assert {n: p for n, p, _ in seen} == {
        "trial_marker": CONTRIBUTOR,
        "job_marker": CONTRIBUTOR,
    }
    assert all(c is not None for _, _, c in seen)
    assert "ANY (array(" not in flat
    roots_match = re.search(
        r"WITH grade_roots AS \(SELECT DISTINCT "
        r"trial_outcomes\.root_trial_id(?: AS root_trial_id)? "
        r"FROM trial_outcomes WHERE trial_outcomes\.trial_id = ANY "
        r"\(%\((\w+)\)s::UUID\[\]\) AND "
        r"\(trial_outcomes\.eligible OR trial_outcomes\.ungraded\)\)",
        flat,
    )
    assert roots_match is not None
    assert params[roots_match.group(1)] == trial_ids
    assert (
        "FROM trial_grades JOIN grade_roots ON "
        "grade_roots.root_trial_id = trial_grades.run_trial_id" in flat
    )
    trial_match = re.search(
        r"JOIN LATERAL \(SELECT trials\.task_id(?: AS task_id)?, "
        r"trials\.task_digest(?: AS task_digest)? FROM trials WHERE "
        r"trials\.trial_id = trial_grades\.grade_trial_id AND trial_marker "
        r"LIMIT ALL OFFSET %\((\w+)\)s\) AS visible_trial ON true",
        flat,
    )
    assert trial_match is not None
    assert params[trial_match.group(1)] == 0
    job_match = re.search(
        r"JOIN LATERAL \(SELECT job_submissions\.retry_of_trial_id"
        r"(?: AS retry_of_trial_id)?, job_submissions\.source_agent_job_id"
        r"(?: AS source_agent_job_id)?, job_submissions\.retained_output_ref"
        r"(?: AS retained_output_ref)?, job_submissions\.source_evidence_digest"
        r"(?: AS source_evidence_digest)? FROM job_submissions WHERE "
        r"job_submissions\.job_id = trial_grades\.grading_job_id AND job_marker "
        r"LIMIT ALL OFFSET %\((\w+)\)s\) AS visible_job ON true",
        flat,
    )
    assert job_match is not None
    assert params[job_match.group(1)] == 0
    assert re.search(
        r"LEFT OUTER JOIN tasks AS tasks_1 "
        r"ON tasks_1\.task_id = visible_trial\.task_id",
        flat,
    )
    assert "reward IS NOT NULL" not in flat
    assert flat.endswith(
        "ORDER BY trial_grades.submitted_at ASC NULLS LAST, trial_grades.grade_trial_id"
    )


@pytest.mark.asyncio
async def test_visible_grades_skips_database_on_empty_trial_ids() -> None:
    """An empty board trial list returns no grades without issuing SQL."""
    session = _Session([])
    assert await visible_grades(session, CONTRIBUTOR, []) == []
    assert session.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role", [Role.CONTRIBUTOR, Role.DEV, Role.ADMIN], ids=["contrib", "dev", "admin"]
)
async def test_visible_grades_compiles_real_visibility_predicates_for_every_role(
    role: Role,
) -> None:
    """Real job and trial visibility predicates compile cleanly inside the lateral
    joins with an aliased Task for contributor, dev, and admin viewers."""
    session = _Session([])
    principal = Principal(user_id="user-1", role=role)
    assert await visible_grades(session, principal, [uuid4(), uuid4()]) == []
    [sql] = session.sql
    flat = " ".join(sql.split())
    assert "ANY (array(" not in flat
    if principal.is_admin:
        assert (
            ") AS grade_roots ON grade_roots.root_trial_id = trial_grades.run_trial_id"
            in flat
        )
    else:
        assert (
            "JOIN grade_roots ON grade_roots.root_trial_id = trial_grades.run_trial_id"
            in flat
        )
    assert "JOIN LATERAL (" in flat
    assert ") AS visible_trial ON true" in flat
    assert ") AS visible_job ON true" in flat
    assert (
        "LEFT OUTER JOIN tasks AS tasks_1 ON tasks_1.task_id = visible_trial.task_id"
        in flat
    )


@pytest.mark.asyncio
async def test_visible_grades_scopes_candidates_with_both_job_ids_using_in() -> None:
    """visible_grades shares one grade_roots CTE, anchors shared_job to both
    grading_job_id and Trial.job_id via aliases, and keeps IN + STA-949 laterals."""
    session = _Session([])
    trial_ids = [uuid4(), uuid4()]
    assert await visible_grades(session, CONTRIBUTOR, trial_ids) == []

    [sql] = session.sql
    [params] = session.params
    flat = " ".join(sql.split())
    assert re.search(
        r"grade_roots AS \(SELECT DISTINCT trial_outcomes\.root_trial_id "
        r"AS root_trial_id FROM trial_outcomes WHERE trial_outcomes\.trial_id = ANY "
        r"\(%\((\w+)\)s::UUID\[\]\) AND "
        r"\(trial_outcomes\.eligible OR trial_outcomes\.ungraded\)\)",
        flat,
    )
    assert list(params.values()).count(trial_ids) == 1
    assert "FROM trial_grades AS candidate_grade JOIN grade_roots ON" in flat
    assert (
        "JOIN trials AS candidate_grade_trial ON "
        "candidate_grade_trial.trial_id = candidate_grade.grade_trial_id" in flat
    )
    assert "candidate_grade_trial.job_id IS NOT NULL" in flat
    assert "candidate_grade.grading_job_id AS job_id" in flat
    assert "SELECT candidate_grade_trial.job_id AS job_id" in flat
    assert "JOIN LATERAL (" in flat
    assert ") AS visible_trial ON true" in flat
    assert ") AS visible_job ON true" in flat
    # Keeps existing IN boundary (never switches to EXISTS on visible_grades).
    assert not re.search(
        r"EXISTS \(SELECT 1 FROM (anon_\d+) WHERE "
        r"\1\.job_id = (?:trials|job_submissions)\.job_id\)",
        flat,
    )
    assert re.search(r"trials\.job_id IN \(SELECT (anon_\d+)\.job_id FROM \1\)", flat)
    assert re.search(
        r"job_submissions\.job_id IN \(SELECT (anon_\d+)\.job_id FROM \1\)", flat
    )


@pytest.mark.asyncio
async def test_visible_grades_reads_its_candidate_jobs_once() -> None:
    """The candidate jobs are one CTE every access rule reads; inlined, PostgreSQL
    walked the board's grades again for each rule (STA-1351)."""
    session = _Session([])
    assert await visible_grades(session, CONTRIBUTOR, [uuid4()]) == []

    [sql] = session.sql
    flat = " ".join(sql.split())
    assert flat.count("grade_candidates AS (") == 1
    # The union's two branches, and no copy of them anywhere else.
    assert flat.count("trial_grades AS candidate_grade ") == 2


@pytest.mark.asyncio
async def test_visible_grades_admin_preserves_subquery_and_skips_candidates() -> None:
    """Admins keep the original grade_roots subquery and build no unused candidates."""
    session = _Session([])
    trial_ids = [uuid4(), uuid4()]
    assert await visible_grades(session, ADMIN, trial_ids) == []

    [sql] = session.sql
    [params] = session.params
    flat = " ".join(sql.split())
    assert not flat.startswith("WITH ")
    assert "grade_roots AS (" not in flat
    assert (
        ") AS grade_roots ON grade_roots.root_trial_id = trial_grades.run_trial_id"
        in flat
    )
    assert "candidate_grade" not in flat
    assert "candidate_grade_trial" not in flat
    assert list(params.values()).count(trial_ids) == 1
    assert "JOIN LATERAL (" in flat
    assert ") AS visible_trial ON true" in flat
    assert ") AS visible_job ON true" in flat


@pytest.mark.asyncio
async def test_both_grader_cards_count_one_judge_once_and_only_scored_grades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One model's CLI and API-key routes are one judge (principal, 2026-11-28), and a
    grade that gave no score (none, `errored` or `missing`) is in neither card."""
    run, unscored, errored, missing, by_cli, by_key = (uuid4() for _ in range(6))
    grades = [
        _grade(run, run, by_cli, 0.4),
        _grade(run, uuid4(), by_key, 0.6, retry_of_trial_id=run),
        _grade(unscored, unscored, by_cli, None),
        # A reward beside another status: one dimension errored, or none named `reward`.
        _grade(errored, errored, by_cli, 0.9, status="errored"),
        _grade(missing, missing, by_cli, 0.8, status="missing"),
    ]
    route = "openai/byok/anthropic/claude-haiku-5-5"
    selectors = {
        by_cli: JudgeSelectorsRead(
            backend="claude-code", model="claude-haiku-5-5", effort="medium"
        ),
        by_key: JudgeSelectorsRead(backend=route, model=route, effort="medium"),
    }
    for name, value in (
        ("judge_selectors_for_jobs", selectors),
        ("_legacy_root_source_jobs", {}),
        ("reward_rows", {}),
        ("run_configs", {}),
    ):
        monkeypatch.setattr(analyze_judging, name, AsyncMock(return_value=value))

    regrades = analyze_stats._regrades(grades)
    out = await board_judging(SimpleNamespace(), uuid4(), grades)

    assert regrades == {"regraded": 1, "graded": 1}
    assert out["judges"] == [
        {"judge": "anthropic/claude-haiku-5-5 medium", "grades": 2, "runs": 1}
    ]
    assert out["pairs"] == out["reference_agreement"] == []
    assert [(r["runs"], r["grades"]) for r in out["retest"]] == [(1, 2)]


API_HAIKU = "openai/byok/anthropic/claude-haiku-5-5"


@pytest.mark.parametrize(
    "backend,model,effort,counted",
    [
        ("claude-code", "claude-haiku-5-5", None, "anthropic/claude-haiku-5-5"),
        (API_HAIKU, None, None, "anthropic/claude-haiku-5-5"),
        (API_HAIKU, None, "medium", "anthropic/claude-haiku-5-5 medium"),
        (API_HAIKU, None, "high", "anthropic/claude-haiku-5-5 high"),
        ("codex", "gpt-6-luna", "low", "openai/gpt-6-luna low"),
        (
            "openai/byok/cheaperinference/gpt-5.5",
            None,
            "low",
            "cheaperinference/gpt-5.5 low",
        ),
        ("claude-code", None, "medium", "claude-code medium"),
        ("task_default", None, None, "task_default"),
    ],
)
def test_a_judge_is_counted_by_model_and_recorded_level(
    backend: str, model: str | None, effort: str | None, counted: str
) -> None:
    """No recorded level is not read as one, a reseller's judge keeps its own prefix and
    one the registry cannot resolve keeps its selectors as its name."""
    selectors = JudgeSelectorsRead(backend=backend, model=model, effort=effort)
    assert analyze_judging.counted_judge_label(selectors) == counted
