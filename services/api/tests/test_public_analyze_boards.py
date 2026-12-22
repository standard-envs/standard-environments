"""A published board can have one common answer only for publicly readable evidence."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from selected_reads_support import selected_rows
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    CustomBenchmark,
    LeaderboardModelSettings,
    PublicAnalyzeBoard,
    PublicAnalyzeInput,
    PublicAnalyzeState,
)
from ge_api.services import analyze_stats, board_keys
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.ports.identity import Role


def _status_inputs(
    monkeypatch: pytest.MonkeyPatch, board_id, reason="score"
) -> AsyncMock:
    """Return a held board with a stale projection and a single public grade."""
    grades = AsyncMock(
        return_value=[
            SimpleNamespace(run_trial_id=uuid4(), reward=1.0, status="scored")
        ]
    )
    monkeypatch.setattr(analyze_stats, "visible_grades", grades)
    monkeypatch.setattr(
        analyze_stats, "built_boards", AsyncMock(return_value={board_id})
    )
    monkeypatch.setattr(
        analyze_stats, "marks_of", AsyncMock(return_value={board_id: ("mark", reason)})
    )
    monkeypatch.setattr(
        analyze_stats, "scores_state", AsyncMock(return_value=(False, True))
    )
    monkeypatch.setattr(
        analyze_stats, "board_judging", AsyncMock(return_value={"configs": []})
    )
    monkeypatch.setattr(
        analyze_stats, "board_invented_claims", AsyncMock(return_value={"configs": []})
    )
    return grades


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "public",
        "private",
        "archived",
        "deleting",
        "hidden",
        "history",
        "denied",
        "removed setup",
    ],
)
async def test_model_board_grants_only_the_readable_public_setup(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A contributor with no personal rights must pass both checks before sharing."""
    now = datetime.now(UTC)
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id="owner",
        name="Comparison",
        visibility="private" if case == "private" else "public",
        published_at=None if case == "private" else now,
        archived_at=now if case == "archived" else None,
        deletion_started_at=now if case == "deleting" else None,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    trial, run = uuid4(), uuid4()
    model = AnalyzeModelStats(
        board_id=uuid4(),
        settings_id=uuid4(),
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[trial],
        run_group_ids=[run],
        task_ids=[uuid4()],
        page_trial_ids=[trial],
        named_run_group_ids=[run],
    )

    async def execute(statement: Any) -> list[tuple[Any, ...]]:
        """Evaluate the actual custom board joins against the published row."""
        if statement.column_descriptions[0]["name"] == "board_id":
            return [(model.board_id, "owner", Role.CONTRIBUTOR)]
        return selected_rows(statement, [benchmark, model])

    async def hidden(_session, principal, ids, benchmark_id=None):
        """Only the owner can see a hidden task name; an earlier version of a held
        task is named, to the owner too, once the read gives this benchmark."""
        if (
            case == "history"
            and benchmark_id != benchmark.benchmark_id
            and trial in ids
        ):
            return {"org/task": "hidden task 1"}, {}
        if case == "hidden" and principal.user_id != "owner" and trial in ids:
            return {"org/task": "hidden task 1"}, {}
        return {}, {}

    async def readable(_session, principal, _benchmark, trials, runs):
        """A private run is readable only through its owner's account."""
        return (
            principal.user_id == "owner"
            or principal.is_admin
            or (
                principal.role == Role.CONTRIBUTOR
                and case != "denied"
                and set(trials) == {trial}
                and set(runs) == {run}
            )
        )

    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = execute
    session.scalars.return_value = []
    monkeypatch.setattr(analyze_stats, "_hidden_tasks", hidden)
    monkeypatch.setattr(analyze_stats, "viewer_reads_all", readable)
    keys = await board_keys.board_keys(session, [model.board_id])
    expected = set() if case == "deleting" else {(model.board_id, "user:owner")}
    assert keys == expected
    setup = LeaderboardModelSettings(
        id=model.settings_id,
        custom_benchmark_id=benchmark.benchmark_id,
        kind="benchmark",
        definition={},
    )

    async def get(table, key):
        """The settings must still exist on this same benchmark."""
        if table is LeaderboardModelSettings and key == model.settings_id:
            return None if case == "removed setup" else setup
        if table is AnalyzeModelStats and key == model.settings_id:
            return model
        raise AssertionError(table)

    session.get.side_effect = get
    grades = _status_inputs(monkeypatch, model.board_id)
    answers, outcomes = await board_keys.public_answers(session, [model.board_id])
    if case in {"private", "archived", "deleting"}:
        assert not answers and not outcomes
        grades.assert_not_awaited()
        return
    if case not in {"public", "history"}:
        assert not answers and len(outcomes) == 1
        outcome = outcomes[0]
        assert (
            outcome.key,
            outcome.board_id,
            outcome.benchmark_id,
            outcome.settings_id,
            outcome.group_id,
            outcome.partition_id,
            outcome.is_default,
            outcome.waiting,
        ) == (
            SIGNED_IN_KEY,
            model.board_id,
            benchmark.benchmark_id,
            model.settings_id,
            None,
            None,
            False,
            False,
        )
        grades.assert_not_awaited()
        return
    assert len(answers) == 1 and not outcomes
    answer = answers[0]
    assert (answer.key, answer.board_id, answer.benchmark_id, answer.settings_id) == (
        SIGNED_IN_KEY,
        model.board_id,
        benchmark.benchmark_id,
        model.settings_id,
    )
    assert answer.group_id is answer.judge_board_id is None
    expected_status: dict[str, Any] = {
        "board_id": str(model.board_id),
        "judge_board_id": None,
        "computed_at": now.isoformat(),
        "building": False,
        "scores_stale": True,
        "scores_updating": True,
        "run_in_progress": True,
        "regrades": {"graded": 1, "regraded": 0},
        "judging": {"configs": []},
        "invented_claims": {"configs": []},
    }
    assert answer.status == expected_status
    grades.assert_awaited_once()
    assert grades.await_args is not None
    reader = grades.await_args.args[1]
    assert reader.role == Role.CONTRIBUTOR and reader.user_id.startswith("stand-in:")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "paired",
        "unreadable judge",
        "unreadable group",
        "hidden group",
        "orphan",
        "removed group",
        "hidden judge",
        "history group",
        "history judge",
        "held reason changed",
        "unbuilt partition",
        "empty partition fallback",
        "unbuilt no mark",
    ],
)
async def test_shared_standard_grants_only_what_every_reader_may_read(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A judge no reader may read is left out of the grant; a hidden task in either half
    or an unreadable group leaves no grant."""
    now = datetime.now(UTC)
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id="owner",
        name="Comparison",
        visibility="public",
        published_at=now,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    main = AnalyzeGroupStats(
        board_id=uuid4(),
        group_id=uuid4(),
        partition_id="v2" if case == "unbuilt partition" else "",
        is_default=case not in {"unbuilt partition", "empty partition fallback"},
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
        group_position=0,
    )
    other = AnalyzeGroupStats(
        board_id=uuid4(),
        group_id=main.group_id,
        partition_id="v1",
        is_default=True,
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
        group_position=0,
    )
    judge = AnalyzeJudgeStats(
        board_id=uuid4(),
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
    )
    stored = [benchmark, judge]
    if case != "orphan":
        stored.append(main)

    async def execute(statement: Any) -> list[tuple[Any, ...]]:
        """Only the two stand-ins have requests in this pass."""
        if statement.column_descriptions[0]["name"] == "board_id":
            return []
        return selected_rows(statement, stored)

    async def hidden(_session, _principal, ids, benchmark_id=None):
        """A hidden group task requires aliases, excluding the pair from Zero; an
        earlier version of a held task is named once the read gives this benchmark."""
        kind = case.split()[0]
        if benchmark_id == benchmark.benchmark_id and kind == "history":
            kind = "named"
        if kind in {"hidden", "history"} and (
            (case.endswith("group") and main.trial_ids[0] in ids)
            or (case.endswith("judge") and judge.trial_ids[0] in ids)
        ):
            return {"org/task": "hidden task 1"}, {}
        return {}, {}

    async def readable(_session, _principal, _benchmark, trials, runs):
        """A private run refuses each set it is in: the judge's, or the group's."""
        expected_main = (
            other if case in {"unbuilt partition", "empty partition fallback"} else main
        )
        alone = (set(expected_main.trial_ids), set(expected_main.run_group_ids))
        pair = (alone[0] | {*judge.trial_ids}, alone[1] | {*judge.run_group_ids})
        assert (set(trials), set(runs)) in (alone, pair)
        if case == "unreadable judge":
            return (set(trials), set(runs)) == alone
        return case != "unreadable group"

    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = execute
    session.scalars.return_value = []
    monkeypatch.setattr(analyze_stats, "_hidden_tasks", hidden)
    monkeypatch.setattr(analyze_stats, "viewer_reads_all", readable)
    keys = await board_keys.board_keys(session, [main.board_id, judge.board_id])
    assert not keys
    owner = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: owner)
    monkeypatch.setattr(
        analyze_stats,
        "saved_groups",
        lambda _: [] if case == "removed group" else [main],
    )
    monkeypatch.setattr(analyze_stats, "_saved_families", AsyncMock(return_value=set()))
    session.get.return_value = judge
    if case == "unbuilt partition":
        session.scalars.side_effect = [[], [other], [], [other]]
    elif case == "empty partition fallback":
        session.scalars.side_effect = [[other, main], [other, main]]
        monkeypatch.setattr(
            analyze_stats,
            "read_groups",
            AsyncMock(return_value={other.board_id: {"default": True}}),
        )
    elif case == "unbuilt no mark":
        session.scalars.side_effect = [[], [], [], []]
    else:
        session.scalars.return_value = [main]
    grades = _status_inputs(
        monkeypatch,
        other.board_id if case == "unbuilt partition" else main.board_id,
        "data" if case == "held reason changed" else "score",
    )
    answers, outcomes = await board_keys.public_answers(
        session, [main.board_id, judge.board_id]
    )
    if case == "orphan":
        assert not answers and not outcomes
        grades.assert_not_awaited()
        return
    if case not in {
        "paired",
        "unreadable judge",
        "held reason changed",
        "history group",
        "history judge",
    }:
        assert not answers and len(outcomes) == 1
        outcome = outcomes[0]
        assert (
            outcome.key,
            outcome.board_id,
            outcome.benchmark_id,
            outcome.settings_id,
            outcome.group_id,
            outcome.partition_id,
            outcome.is_default,
            outcome.waiting,
        ) == (
            SIGNED_IN_KEY,
            main.board_id,
            benchmark.benchmark_id,
            None,
            main.group_id,
            main.partition_id,
            case not in {"unbuilt partition", "empty partition fallback"},
            case == "unbuilt partition",
        )
        grades.assert_not_awaited()
        return
    assert len(answers) == 1 and not outcomes
    answer = answers[0]
    assert (
        answer.key,
        answer.board_id,
        answer.group_id,
        answer.partition_id,
        answer.is_default,
    ) == (SIGNED_IN_KEY, main.board_id, main.group_id, "", True)
    named = None if case == "unreadable judge" else judge
    assert (answer.judge_board_id, answer.judge_computed_at) == (
        (named.board_id, named.computed_at) if named else (None, None)
    )
    assert answer.status["judge_board_id"] == (str(named.board_id) if named else None)
    assert answer.status["run_in_progress"] is (case != "held reason changed")
    grades.assert_awaited_once()


@pytest.mark.parametrize(
    "case",
    [
        "publish",
        "still granted",
        "judge left out",
        "late",
        "already served",
        "replaced judge",
        "denied",
        "waiting",
        "not live",
        "new input",
        "pruned input",
        "failure",
    ],
)
async def test_drain_never_publishes_over_a_new_generation(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the observed generation and document pair may publish and acknowledge, and
    a line counts the boards whose withdrawn grant it put back."""
    from contextlib import asynccontextmanager

    import sqlalchemy as sa

    now = datetime.now(UTC)
    main, judge, source, new, obsolete = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    group_id = uuid4()
    answer = PublicAnalyzeBoard(
        board_id=main,
        judge_board_id=None if case == "judge left out" else judge,
        computed_at=now,
        judge_computed_at=None if case == "judge left out" else now,
        benchmark_id=source,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        key=SIGNED_IN_KEY,
        status={"building": False},
    )
    outcome = PublicAnalyzeState(
        board_id=main,
        key=SIGNED_IN_KEY,
        benchmark_id=source,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        waiting=case == "waiting",
    )
    events: list[str] = []
    writes: list[tuple[str, str, Any, Any]] = []
    snapshot = AsyncMock(spec=AsyncSession)
    publish = AsyncMock(spec=AsyncSession)

    @asynccontextmanager
    async def begin():
        """Model the independent read snapshot and final READ COMMITTED transaction."""
        if not events:
            events.append("read")
            yield snapshot
        else:
            events.append("write")
            yield publish

    async def read(statement, *_args):
        """The existing watch covers the old inputs and generation seven."""
        if isinstance(statement, sa.TextClause):
            assert "REPEATABLE READ" in str(statement)
            return []
        watched = [source, main, judge]
        if case == "pruned input":
            watched.append(obsolete)
        return [(main, 7, watched)]

    async def write(statement, *args):
        """Observe the lock order and supply the current grant inputs after waiting."""
        if statement.is_select:
            if "pg_advisory_xact_lock" in str(statement):
                events.append("locked")
                return []
            assert events[-1] == "locked"
            if "public_analyze_asks" in str(statement):
                return (
                    []
                    if case == "already served"
                    else [(main, 8 if case == "late" else 7)]
                )
            if "FROM public_analyze_boards" in str(statement):
                return [(main,)] if case == "still granted" else []
            stored = new if case == "replaced judge" else judge
            return _current(
                [main],
                [
                    AnalyzeGroupStats(
                        board_id=main, benchmark_id=source, computed_at=now
                    ),
                    AnalyzeJudgeStats(
                        board_id=stored, benchmark_id=source, computed_at=now
                    ),
                ],
            )
        assert events[-1] == "locked"
        writes.append(
            (
                statement.__visit_name__,
                statement.table.name,
                args[0] if args else None,
                statement,
            )
        )
        return []

    async def answers(session, ids):
        """Measure the calculation boundary and inject a transient read failure."""
        assert session is snapshot and events == ["read"] and set(ids) == {main}
        events.append("compute")
        if case == "failure":
            raise RuntimeError("transient")
        if case in {"denied", "waiting"}:
            return [], [outcome]
        return [answer], []

    snapshot.execute.side_effect = read
    publish.execute.side_effect = write
    monkeypatch.setattr(board_keys, "public_answers", answers)
    deps = {source, main, judge}
    if case == "new input":
        deps.add(new)
    live_inputs = {} if case == "not live" else {main: deps}
    monkeypatch.setattr(
        board_keys,
        "public_inputs",
        AsyncMock(return_value=live_inputs),
        raising=False,
    )
    factory = MagicMock(spec=async_sessionmaker, begin=begin)
    if case == "failure":
        with pytest.raises(RuntimeError, match="transient"):
            await board_keys.drain_public_asks(factory)
        assert events == ["read", "compute"]
        assert not writes
        return
    lines: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        board_keys,
        "_grant_line",
        SimpleNamespace(info=lambda *line: lines.append(line)),
    )
    await board_keys.drain_public_asks(factory)
    restored = case in {"publish", "judge left out", "pruned input"}
    assert lines == (
        [("public Analyze grants restored boards=%d", 1)] if restored else []
    )
    ops = [(op, table) for op, table, _, _ in writes]
    if case == "new input":
        assert events == ["read", "write", "locked"]
        assert ("insert", "public_analyze_inputs") in ops
        assert ("delete", "public_analyze_inputs") not in ops
        ins_stmt = next(
            stmt
            for op, table, _, stmt in writes
            if op == "insert" and table == "public_analyze_inputs"
        )
        params = list(ins_stmt.compile().params.values())
        assert params == [[new], [main]]
        assert ("update", "public_analyze_asks") in ops
        assert not any(
            table in {"public_analyze_boards", "public_analyze_states"}
            for _, table in ops
        )
    elif case == "not live":
        assert events == ["read", "write", "locked"]
        assert ("delete", "public_analyze_inputs") in ops
        assert ("insert", "public_analyze_inputs") not in ops
        assert ("delete", "public_analyze_boards") in ops
        assert ("delete", "public_analyze_states") in ops
        assert not any(
            op == "insert"
            and table in {"public_analyze_boards", "public_analyze_states"}
            for op, table in ops
        )
        assert ops[-1] == ("delete", "public_analyze_asks")
    else:
        assert events == ["read", "compute", "write", "locked"]
        if case in {"late", "already served", "replaced judge"}:
            assert not ops
        elif case in {"denied", "waiting"}:
            assert not any(table == "public_analyze_inputs" for _, table in ops)
            assert ("delete", "public_analyze_boards") in ops
            state_inserts = [
                rows
                for op, table, rows, _ in writes
                if op == "insert" and table == "public_analyze_states"
            ]
            assert len(state_inserts) == 1
            assert state_inserts[0][0]["waiting"] is (case == "waiting")
            assert state_inserts[0][0]["board_id"] == main
            assert ops[-1] == ("delete", "public_analyze_asks")
        elif case == "pruned input":
            assert ("delete", "public_analyze_inputs") in ops
            assert ("insert", "public_analyze_inputs") not in ops
            del_stmt = next(
                stmt
                for op, table, _, stmt in writes
                if op == "delete" and table == "public_analyze_inputs"
            )
            params = list(del_stmt.compile().params.values())
            assert params == [[obsolete], [main]]
            assert ("insert", "public_analyze_boards") in ops
            assert ("delete", "public_analyze_states") in ops
            assert ops[-1] == ("delete", "public_analyze_asks")
        else:
            assert not any(table == "public_analyze_inputs" for _, table in ops)
            assert ("insert", "public_analyze_boards") in ops
            assert ("delete", "public_analyze_states") in ops
            assert not any(
                op == "insert" and table == "public_analyze_states" for op, table in ops
            )
            assert ops[-1] == ("delete", "public_analyze_asks")


def _current(board_ids: Any, rows: list[Any]) -> set[tuple[Any, ...]]:
    """The document versions `_versions` lists over the stored *rows*."""
    return set(selected_rows(board_keys._versions(board_ids), rows))


def test_a_current_answer_may_leave_out_the_stored_judge() -> None:
    """A stored judge is current beside its group, and so is the group without it; a
    group with no judge and a setup are only ever listed alone."""
    built, paired = datetime(2026, 12, 22, 9), datetime(2026, 12, 22, 10)
    judged, plain = uuid4(), uuid4()
    judge = AnalyzeJudgeStats(board_id=uuid4(), benchmark_id=judged, computed_at=paired)
    groups = [
        AnalyzeGroupStats(
            board_id=uuid4(), group_id=uuid4(), benchmark_id=b, computed_at=built
        )
        for b in (judged, plain)
    ]
    setup = AnalyzeModelStats(
        board_id=uuid4(), settings_id=uuid4(), benchmark_id=judged, computed_at=built
    )
    ids = [row.board_id for row in (*groups, setup)]

    assert _current(ids, [judge, *groups, setup]) == {
        (groups[0].board_id, built, judge.board_id, paired),
        *((board_id, built, None, None) for board_id in ids),
    }


def test_public_capture_follows_board_access_and_status_inputs() -> None:
    """A new source addition must preserve both old and new affected sets."""
    from pathlib import Path
    from runpy import run_path

    migration = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261217_public_analyze_status.py"
        )
    )
    expected = {
        "custom_benchmarks",
        "custom_benchmark_tasks",
        "leaderboard_groups",
        "leaderboard_model_settings",
        "analyze_board_parts",
        "analyze_group_stats",
        "analyze_model_stats",
        "analyze_judge_stats",
        "analyze_board_trials",
        "analyze_board_configs",
        "trials",
        "trial_outcomes",
        "trial_grades",
        "trial_rewards",
        "job_env",
        "job_submissions",
        "draft_revision_runs",
        "run_groups",
        "run_group_tasks",
        "run_group_task_revisions",
        "run_group_jobs",
        "run_group_attempt_executions",
        "tasks",
        "task_run_returns",
        "score_refresh_queue",
        "analysis_attempts",
        "analysis_jobs",
        "analyses",
        "canonical_dataset_tasks",
        "canonical_dataset_publications",
        "dataset_pipeline_runs",
        "dataset_pipeline_definitions",
    }
    ddl = "\n".join(migration["triggers"]())
    for table in expected:
        for event, transition in (
            ("INSERT", "NEW TABLE"),
            ("UPDATE", "OLD TABLE"),
            ("DELETE", "OLD TABLE"),
        ):
            assert f"AFTER {event} ON {table} REFERENCING {transition}" in ddl
    assert "NEW.stage < 5" in ddl
    import sqlalchemy as sa

    assert ddl.index("pg_advisory_xact_lock") < ddl.index(
        "DELETE FROM public_analyze_boards"
    )
    assert "public_analyze_states" not in ddl
    assert "unnest(i.ids)" not in ddl
    assert "unnest(changed, withdrawals)" not in ddl
    assert "FILTER (WHERE withdraw)" in ddl
    assert "WHERE i.source_id = ANY(changed)" in ddl
    assert (
        "SELECT DISTINCT txid_current(), board_id, true FROM public_analyze_inputs"
        in ddl
    )
    input_table = PublicAnalyzeInput.__table__
    assert isinstance(input_table, sa.Table)
    assert [c.name for c in input_table.columns] == ["source_id", "board_id"]
    assert [c.name for c in input_table.primary_key.columns] == [
        "source_id",
        "board_id",
    ]
    assert {idx.name for idx in input_table.indexes} == {
        "ix_public_analyze_inputs_board"
    }
    state_table = PublicAnalyzeState.__table__
    assert isinstance(state_table, sa.Table)
    assert [c.name for c in state_table.columns] == [
        "board_id",
        "key",
        "benchmark_id",
        "settings_id",
        "group_id",
        "partition_id",
        "is_default",
        "waiting",
    ]
    assert {idx.name for idx in state_table.indexes} == {
        "ix_public_analyze_state_selection"
    }


@pytest.mark.parametrize(
    ("step", "fields"),
    [
        ("upgrade", "{before}, case_key"),
        ("downgrade", "{before}"),
    ],
)
def test_a_case_only_task_update_withdraws_at_commit(
    step: str, fields: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Revision 7fccea373e13 runs 1034ad5e001a's `pa_tasks()` with `case_key` among
    the compared fields, and its downgrade runs the original body again."""
    from pathlib import Path
    from runpy import run_path
    from types import FunctionType

    from alembic import op

    versions = Path(__file__).parents[1] / "migrations/versions"
    original = run_path(str(versions / "20261217_public_analyze_status.py"))
    revision = run_path(str(versions / "20261221_public_analyze_case_capture.py"))
    ran: list[str] = []
    monkeypatch.setattr(op, "execute", ran.append)
    revision[step]()
    capture = original["_capture"]
    before, ids = original["_SOURCES"]["tasks"]
    # The original generator over a copy of its globals, so the module keeps its own.
    sources = {**original["_SOURCES"], "tasks": (fields.format(before=before), ids)}
    built = FunctionType(capture.__code__, {**capture.__globals__, "_SOURCES": sources})
    expected = built("tasks").replace(
        "CREATE FUNCTION pa_tasks()", "CREATE OR REPLACE FUNCTION pa_tasks()", 1
    )
    assert ran == [expected]
    assert original["_SOURCES"]["tasks"] == (before, ids)


@pytest.mark.parametrize("step", ["upgrade", "downgrade"])
def test_pass_five_drops_stale_states_and_asks_denied_boards_once(
    step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Revision 1e2ab0933b2e deletes a target's state in pass five and re-asks each
    denied board once under lock (1034, 1); its downgrade restores the old body."""
    from pathlib import Path
    from runpy import run_path

    from alembic import op

    versions = Path(__file__).parents[1] / "migrations/versions"
    original = run_path(str(versions / "20261217_public_analyze_status.py"))
    revision = run_path(str(versions / "20261221_public_analyze_stale_states.py"))
    ran: list[str] = []
    monkeypatch.setattr(op, "execute", ran.append)
    revision[step]()
    before = original["_SETTLE"].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    )
    if step == "downgrade":
        assert ran == [before]
        return
    anchor = "AND t.withdraw\n    )\n"
    assert before.count(anchor) == 1
    stale = (
        "AND t.withdraw\n    ), stale AS (\n"
        "        DELETE FROM public_analyze_states s USING targets t\n"
        "        WHERE s.board_id = t.board_id\n    )\n"
    )
    settle, lock, reask = ran
    assert settle == before.replace(anchor, stale)
    assert settle.index("pg_advisory_xact_lock") < settle.index("public_analyze_states")
    assert lock == "SELECT pg_advisory_xact_lock(1034, 1)"
    assert " ".join(reask.split()) == (
        "WITH denied AS ( DELETE FROM public_analyze_states WHERE NOT waiting "
        "RETURNING board_id ) INSERT INTO public_analyze_asks (board_id) "
        "SELECT board_id FROM denied ON CONFLICT (board_id) "
        "DO UPDATE SET generation = excluded.generation"
    )
