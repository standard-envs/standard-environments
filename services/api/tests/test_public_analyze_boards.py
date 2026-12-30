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
    AnalyzeBoardGrant,
    AnalyzeBoardState,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    CustomBenchmark,
    LeaderboardModelSettings,
    PublicAnalyzeAccess,
    PublicAnalyzeArchive,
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
        "figures moved",
        "access moved",
        "first number",
        "no number yet",
        "already served",
        "replaced judge",
        "denied",
        "waiting",
        "waiting after a loss",
        "not live",
        "new input",
        "new input, access moved",
        "pruned input",
        "failure",
    ],
)
async def test_drain_never_publishes_over_a_new_generation(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an answer whose access has not moved is published, and only the observed
    generation is acknowledged; a line counts each board granted that held no grant."""
    from contextlib import asynccontextmanager

    import sqlalchemy as sa

    now = datetime.now(UTC)
    main, judge, source, new, obsolete = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    group_id = uuid4()
    access = None if case in {"first number", "no number yet"} else 3
    lost = case in {"access moved", "first number", "new input, access moved"}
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
        waiting=case.startswith("waiting"),
    )
    events: list[str] = []
    writes: list[tuple[str, str, Any, Any]] = []
    snapshot = AsyncMock(spec=AsyncSession)
    publish = AsyncMock(spec=AsyncSession)
    watched = [source, main, judge]
    if case in {"pruned input", "waiting", "figures moved"}:
        watched.append(obsolete)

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
        assert "LEFT OUTER JOIN public_analyze_access" in str(statement)
        return [(main, 7, access, watched)]

    async def write(statement, *args):
        """Observe the lock order and supply the current grant inputs after waiting."""
        if statement.is_select:
            if "pg_advisory_xact_lock" in str(statement):
                events.append("locked")
                return []
            assert events[-1] == "locked"
            if "public_analyze_asks" in str(statement):
                # An ask from before the numbers has none and still needs its answer.
                assert "LEFT OUTER JOIN public_analyze_access" in str(statement)
                if case == "already served":
                    return []
                moved = lost or case == "figures moved"
                return [(main, 8 if moved else 7, 4 if lost else access)]
            if "FROM public_analyze_states" in str(statement):
                assert "FROM public_analyze_boards" in str(statement)
                assert "public_analyze_states.waiting" in str(statement)
                return [(main,)] if case == "waiting" else []
            if "FROM public_analyze_boards" in str(statement):
                return [(main,)] if case == "still granted" else []
            if "FROM analyze_board_grants" in str(
                statement
            ) or "FROM analyze_board_states" in str(statement):
                return []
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
        if case in {"denied", "waiting", "waiting after a loss"}:
            return [], [outcome]
        return [answer], []

    snapshot.execute.side_effect = read
    publish.execute.side_effect = write
    monkeypatch.setattr(board_keys, "public_answers", answers)
    deps = {source, main, judge}
    if case.startswith("new input"):
        deps.add(new)
    live_inputs = {} if case == "not live" else {main: deps}
    watched_grants = {main} if case in {"denied", "waiting after a loss"} else set()
    monkeypatch.setattr(
        board_keys,
        "board_inputs",
        AsyncMock(return_value=(live_inputs, watched_grants)),
    )
    monkeypatch.setattr(
        board_keys, "authorized_answers", AsyncMock(return_value=([], []))
    )
    factory = MagicMock(spec=async_sessionmaker, begin=begin)
    if case == "failure":
        with pytest.raises(RuntimeError, match="transient"):
            await board_keys.drain_public_asks(factory)
        assert events == ["read", "compute"]
        assert not writes
        return
    lines: list[tuple[Any, ...]] = []
    passes: list[tuple[Any, ...]] = []
    for name, kept in (("_grant_line", lines), ("_pass_line", passes)):
        monkeypatch.setattr(
            board_keys,
            name,
            SimpleNamespace(info=lambda *line, kept=kept: kept.append(line)),
        )
    await board_keys.drain_public_asks(factory)
    restored = case in {
        "publish",
        "judge left out",
        "pruned input",
        "figures moved",
        "no number yet",
    }
    assert lines == ([("public Analyze grants added boards=%d", 1)] if restored else [])
    ((text, ms, *counts),) = passes
    assert text == "public Analyze pass ms=%d stored=%d dropped=%d put_off=%d"
    assert 0 <= ms < 1000
    put_off = case.startswith("new input")
    assert counts == [
        restored or case == "still granted",
        lost and not put_off,
        put_off,
    ]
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
    elif case == "new input, access moved":
        assert events == ["read", "write", "locked"] and not ops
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
        if lost or case in {"already served", "replaced judge"}:
            assert not ops
        elif case == "figures moved":
            # The newer ask stays, and with it every watch a slower worker relies on.
            assert ("insert", "public_analyze_boards") in ops
            assert ("delete", "public_analyze_states") in ops
            assert not {t for _, t in ops} & {
                "public_analyze_asks",
                "public_analyze_inputs",
            }
        elif case in {"denied", "waiting", "waiting after a loss"}:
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
    ids = [*(row.board_id for row in groups), setup.board_id]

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


#: What a change to each captured table does to a stored answer. A public regrade's or
#: re-run's rows and a rebuild keep the charts; a table not sorted here must hide them.
_CAPTURED = {
    "rerun": {
        "job_submissions",
        "run_group_attempt_executions",
        "trial_rewards",
        "trials",
    },
    "rebuild": {
        "analyze_board_parts",
        "analyze_group_stats",
        "analyze_judge_stats",
        "analyze_model_stats",
    },
    "asks": {
        "analysis_attempts",
        "analyze_board_configs",
        "analyze_board_trials",
        "canonical_dataset_publications",
        "canonical_dataset_tasks",
        "dataset_pipeline_definitions",
        "dataset_pipeline_runs",
        "job_env",
        "score_refresh_queue",
        "trial_grades",
        "trial_outcomes",
    },
    "hides": {
        "analyses",
        "analysis_jobs",
        "custom_benchmark_tasks",
        "draft_revision_runs",
        "leaderboard_groups",
        "leaderboard_model_settings",
        "organization_members",
        "organizations",
        "run_group_jobs",
        "run_group_task_revisions",
        "run_group_tasks",
        "run_groups",
        "task_run_returns",
        "task_shares",
        "tasks",
        "users",
    },
    "archive": {
        "custom_benchmarks",
    },
    "split": {
        "custom_benchmark_shares",
    },
}


def _installed(monkeypatch: pytest.MonkeyPatch, step: str = "") -> dict[str, str]:
    """The public Analyze functions every migration leaves installed, by name; *step*
    names a revision file to take back down again."""
    import re
    from pathlib import Path
    from runpy import run_path

    from alembic import op

    ran: list[str] = []
    monkeypatch.setattr(op, "execute", ran.append)
    for name in ("create_table", "create_index", "drop_table"):
        monkeypatch.setattr(op, name, MagicMock())
    versions = Path(__file__).parents[1] / "migrations/versions"
    for path in sorted(versions.glob("*.py")):
        if "public_analyze_pending" in path.read_text():
            revision = run_path(str(path))
            revision["upgrade"]()
            if path.name == step:
                revision["downgrade"]()
    functions: dict[str, str] = {}
    for ddl in ran:
        if found := re.match(r"CREATE (?:OR REPLACE )?FUNCTION (\w+)\(\)", ddl):
            functions[found[1]] = ddl.replace("OR REPLACE ", "", 1)
        elif found := re.match(r"DROP FUNCTION (\w+)\(\)", ddl):
            functions.pop(found[1], None)
    return functions


def _records(body: str) -> dict[str, list[tuple[str, str]]]:
    """Per event, each write of a capture: the bit it records, or "rebuild"/"archive",
    and the rows it compares."""
    import re

    events = dict(
        zip(
            ("INSERT", "DELETE", "UPDATE"),
            re.split(r"ELSIF TG_OP = 'DELETE' THEN|\n    ELSE ", body),
            strict=True,
        )
    )
    write = re.compile(
        r"INSERT INTO public_analyze_(pending|rebuilds|archives) .*?"
        r"SELECT DISTINCT txid_current\(\), changed\.id(.*?) FROM "
        r"\((SELECT .*?|\(SELECT .*?\))\) delta",
        re.S,
    )
    kind_map = {"rebuilds": "rebuild", "archives": "archive"}
    return {
        event: [
            (kind_map.get(into, bit.removeprefix(", ")), rows)
            for into, bit, rows in write.findall(text)
        ]
        for event, text in events.items()
    }


def test_every_captured_table_is_sorted_and_an_unlisted_one_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A table captured by any migration is in exactly one list, and its installed
    function records what that list says for every event."""
    functions = _installed(monkeypatch)
    captured = {name.removeprefix("pa_") for name in functions if name[:3] == "pa_"}
    listed = [table for tables in _CAPTURED.values() for table in tables]
    assert sorted(listed) == sorted(captured - {"truncate"})
    for kind, bit in (("hides", "true"), ("asks", "false"), ("rebuild", "rebuild")):
        for table in _CAPTURED[kind]:
            for event, writes in _records(functions[f"pa_{table}"]).items():
                bits = [
                    bit
                    for bit, rows in writes
                    if """WHERE part = '["stale"]'""" not in rows
                ]
                assert bits == [bit], (table, event)
    bench_records = _records(functions["pa_custom_benchmarks"])
    assert [bit for bit, _ in bench_records["INSERT"]] == ["true"]
    assert [bit for bit, _ in bench_records["DELETE"]] == ["true"]
    assert [bit for bit, _ in bench_records["UPDATE"]] == ["true", "archive"]
    share_records = _records(functions["pa_custom_benchmark_shares"])
    for event in ("INSERT", "DELETE", "UPDATE"):
        assert [bit for bit, _ in share_records[event]] == ["true", "false"]
    mark = [
        [bit for bit, rows in writes if """WHERE part = '["stale"]'""" in rows]
        for writes in _records(functions["pa_analyze_board_parts"]).values()
    ]
    assert mark == [["false"]] * 3


def test_only_a_public_regrade_or_re_run_keeps_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A regrade's or run-group re-run's rows, saved or stepping status, record no
    withdrawal. A first attempt's, or a private, owner-only or purged job's, do."""
    functions = _installed(monkeypatch)
    records = {
        table: _records(functions[f"pa_{table}"]) for table in _CAPTURED["rerun"]
    }
    conditional = {
        (table, event)
        for table, events in records.items()
        for event, writes in events.items()
        if any(bit != "true" for bit, _ in writes)
    }
    assert conditional == {
        ("job_submissions", "INSERT"),
        ("job_submissions", "UPDATE"),
        ("run_group_attempt_executions", "INSERT"),
        ("trials", "INSERT"),
        ("trial_rewards", "INSERT"),
        ("trial_rewards", "UPDATE"),
        ("trial_rewards", "DELETE"),
    }
    for table, event in conditional:
        bit = " ".join(records[table][event][0][0].split())
        assert bit.startswith("(NOT EXISTS ( SELECT 1 FROM job_submissions j")
        assert (
            "AND (j.retry_of_trial_id IS NOT NULL OR EXISTS ( "
            "SELECT 1 FROM run_group_attempt_executions e "
            "WHERE e.job_id = j.job_id AND e.attempt_number > 0)) "
            "AND j.purged_at IS NULL AND NOT coalesce("
        ) in bit
        assert bit.count("AND NOT coalesce((j.harbor_job_config->") == 2
        assert ") OR EXISTS ( SELECT 1 FROM trials o WHERE o.job_id = " in bit
        assert bit.endswith(" AND o.owner_only))")
    (_, every), (always, access) = records["job_submissions"]["UPDATE"]
    assert always == "true"
    fields = [
        {
            part.strip()
            for part in rows.split(" FROM ")[0].split("SELECT ")[1].split(",")
        }
        for rows in (every, access)
    ]
    assert fields[0] - fields[1] == {
        "submitted_at",
        "status",
        "source_evidence_digest",
        "retained_output_ref",
    }
    assert fields[1] < fields[0]


@pytest.mark.parametrize(
    ("loss", "table", "event", "field", "expected_bit"),
    [
        ("unpublished", "custom_benchmarks", "UPDATE", "visibility", "true"),
        ("archived", "custom_benchmarks", "UPDATE", "archived_at", "archive"),
        ("deleting", "custom_benchmarks", "UPDATE", "deletion_started_at", "true"),
        ("owner changed", "custom_benchmarks", "UPDATE", "owner_id", "true"),
        ("org changed", "custom_benchmarks", "UPDATE", "organization_id", "true"),
        ("task made private", "tasks", "UPDATE", "visibility", "true"),
        ("task withdrawn", "tasks", "UPDATE", "state", "true"),
        ("task org changed", "tasks", "UPDATE", "organization_id", "true"),
        ("task removed", "custom_benchmark_tasks", "DELETE", "task_id", "true"),
        ("run purged", "job_submissions", "UPDATE", "purged_at", "true"),
        ("job made owner-only", "job_submissions", "UPDATE", "AS private", "true"),
        ("trial made owner-only", "trials", "UPDATE", "owner_only", "true"),
        ("run made owner-only", "run_groups", "UPDATE", "owner_only", "true"),
        ("task share revoked", "task_shares", "DELETE", "user_id", "true"),
        ("org member removed", "organization_members", "DELETE", "user_id", "true"),
        ("org kind changed", "organizations", "UPDATE", "kind", "true"),
        ("user role changed", "users", "UPDATE", "role", "true"),
        ("user deactivated", "users", "UPDATE", "is_active", "true"),
    ],
)
def test_access_lost_while_a_rebuild_waits_removes_the_waiting_outcome(
    loss: str,
    table: str,
    event: str,
    field: str,
    expected_bit: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The change records a withdrawal (or selective archive), and pass five deletes
    the grant and waiting outcome in that commit and leaves no new one."""
    functions = _installed(monkeypatch)
    assert any(
        bit == expected_bit and field in rows
        for bit, rows in _records(functions[f"pa_{table}"])[event]
    ), loss
    settle = " ".join(functions["settle_public_analyze"].split())
    # The worker stores under this lock too, so its answer cannot miss the loss.
    assert settle.index("PERFORM pg_advisory_xact_lock(1034, 1);") < settle.index(
        "WITH affected AS"
    )
    assert (
        "bool_or(withdraw) AS withdraw, bool_or(rebuilt) AS rebuilt, "
        "bool_or(archived) AS archived"
    ) in settle
    assert (
        "DELETE FROM public_analyze_boards b USING targets t "
        "WHERE b.board_id = t.board_id AND (t.withdraw OR t.archived OR t.rebuilt)"
    ) in settle
    assert (
        "DELETE FROM public_analyze_states s USING targets t "
        "WHERE s.board_id = t.board_id AND (t.withdraw OR t.archived OR NOT s.waiting)"
    ) in settle
    waits = settle[settle.index("INSERT INTO public_analyze_states") :]
    assert waits.index("FROM closed WHERE NOT withdraw") < waits.index(
        "INSERT INTO public_analyze_asks"
    )
    assert "DELETE FROM analyze_board_grants g USING targets t" in settle
    assert "DELETE FROM analyze_board_states s USING targets t" in settle
    assert "INSERT INTO analyze_board_states" in settle


def test_a_kept_job_made_private_later_withdraws_through_its_run_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-run or regrade keeps the charts before its board watches the new job, so
    losing access to that job withdraws through ids the board already watches."""
    import re

    functions = _installed(monkeypatch)
    lost = re.compile(
        r"INSERT INTO public_analyze_pending \(txid, source_id, withdraw\) "
        r"SELECT DISTINCT txid_current\(\), reached\.id, true FROM \((.*?)\) delta "
        r"CROSS JOIN LATERAL \( SELECT r\.retry_of_trial_id FROM job_submissions r "
        r"WHERE r\.job_id = delta\.job_id UNION ALL "
        r"SELECT e\.group_id FROM run_group_attempt_executions e "
        r"WHERE e\.job_id = delta\.job_id AND e\.attempt_number > 0 \) reached\(id\) "
        r"WHERE reached\.id IS NOT NULL AND (.*?) ON CONFLICT DO NOTHING; "
        r"IF FOUND THEN INSERT INTO public_analyze_markers"
    )
    found = {
        table: lost.findall(" ".join(functions[f"pa_{table}"].split()))
        for table in _CAPTURED["rerun"]
    }
    assert {table: len(writes) for table, writes in found.items()} == {
        "job_submissions": 1,
        "trials": 2,
        "trial_rewards": 0,
        "run_group_attempt_executions": 0,
    }
    ((access, hidden),) = found["job_submissions"]
    # Its status steps alone never reach the run group again.
    assert "AS private" in access and "AS skill_private" in access
    assert "purged_at" in access and " status" not in access
    assert hidden.startswith("(NOT EXISTS (") and "o.owner_only" in hidden
    for rows, turned in found["trials"]:
        assert "owner_only" in rows
        assert turned.startswith("delta.owner_only AND EXISTS ( SELECT 1 FROM job_s")


def test_only_a_figures_only_change_to_a_standing_ask_leaves_access_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass five moves a board's `access` for each withdrawal and rebuild, and for each
    new ask, as a slower worker may hold an answer read for the one before it."""
    settle = " ".join(_installed(monkeypatch)["settle_public_analyze"].split())
    asks = settle[settle.index("), asked AS (") :]
    # Bare `old` and `new` name the marker's own row inside this trigger function.
    assert asks == (
        "), asked AS ( INSERT INTO public_analyze_asks (board_id) "
        "SELECT board_id FROM targets "
        "ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation "
        "RETURNING WITH (OLD AS was) board_id, was.board_id IS NULL AS added ) "
        "INSERT INTO public_analyze_access (board_id) "
        "SELECT t.board_id FROM targets t JOIN asked a USING (board_id) "
        "WHERE t.withdraw OR t.rebuilt OR t.archived OR a.added "
        "ON CONFLICT (board_id) DO UPDATE SET access = excluded.access; "
        "RETURN NULL; END $$"
    )
    numbers = PublicAnalyzeAccess.__table__.c
    assert [c.name for c in numbers] == ["board_id", "access"]
    assert numbers.access.identity is not None and not numbers.board_id.foreign_keys


@pytest.mark.parametrize(
    "name",
    [
        "20261224_public_analyze_rebuild_waits.py",
        "20261224_public_analyze_settle_access.py",
        "20261230_authorized_analyze_board_grants.py",
    ],
)
def test_a_settlement_downgrade_restores_each_installed_body(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taking a revision down leaves the functions the earlier ones installed."""
    from pathlib import Path

    glob = Path.glob
    chain = (
        "20261224_public_analyze_rebuild_waits.py",
        "20261224_public_analyze_settle_access.py",
        "20261230_authorized_analyze_board_grants.py",
    )
    # A revision is taken down only once those after it are.
    hidden = set(chain[chain.index(name) + 1 :])
    monkeypatch.setattr(
        Path,
        "glob",
        lambda path, at: [p for p in glob(path, at) if p.name not in hidden],
    )
    down = _installed(monkeypatch, step=name)
    hidden.add(name)
    assert down == _installed(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "private",
        "archived",
        "public_proof_failed",
        "owner_only_trial",
        "owner_only_judge",
        "hidden_task",
        "inactive_owner",
        "skip_public",
    ],
)
async def test_authorized_answers_grants_owner_and_admin_sharing_intrinsic_status(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner (priority 1) and admin (priority 2) grants share intrinsic status reads
    when their `(main, judge, pending)` matches and isolate owner-only evidence."""
    from ge_api.db.tables import User
    from ge_api.services.run_visibility import EVIDENCE_KEY

    assert hasattr(board_keys, "authorized_answers"), "authorized_answers missing"
    now = datetime.now(UTC)
    owner = User(
        user_id="owner",
        role=Role.CONTRIBUTOR,
        is_active=case != "inactive_owner",
    )
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=owner.user_id,
        name="Private bench",
        visibility="public"
        if case in {"public_proof_failed", "skip_public"}
        else "private",
        published_at=now if case in {"public_proof_failed", "skip_public"} else None,
        archived_at=now if case == "archived" else None,
        deletion_started_at=None,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    main = AnalyzeGroupStats(
        board_id=uuid4(),
        group_id=uuid4(),
        partition_id="",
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

    async def execute(statement: Any) -> list[tuple[Any, ...]]:
        """Return matching custom group/benchmark/user tuples."""
        text = str(statement)
        if "analyze_model_stats" in text:
            return []
        return [(main, benchmark, owner)]

    async def hidden(_session, principal, ids, benchmark_id=None):
        """Hide one task for non-admin owner when testing hidden-task refusal."""
        if (
            case == "hidden_task"
            and not principal.is_admin
            and main.trial_ids[0] in ids
        ):
            return {"org/secret": "hidden task 1"}, {}
        return {}, {}

    async def readable(_session, principal, _benchmark, trials, _runs):
        """Owner reads owner-only runs and judge; admin is refused owner-only rows."""
        if principal.user_id == owner.user_id:
            return True
        if case == "owner_only_trial":
            return False
        if case == "owner_only_judge":
            return judge.trial_ids[0] not in trials
        return True

    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = execute
    session.get.return_value = judge
    session.scalars.return_value = [main]
    owner_stub = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: owner_stub)
    monkeypatch.setattr(analyze_stats, "saved_groups", lambda _: [main])
    monkeypatch.setattr(analyze_stats, "_saved_families", AsyncMock(return_value=set()))
    monkeypatch.setattr(analyze_stats, "_hidden_tasks", hidden)
    monkeypatch.setattr(analyze_stats, "viewer_reads_all", readable)
    grades = _status_inputs(monkeypatch, main.board_id)
    scores_mock = analyze_stats.scores_state
    marks_mock = analyze_stats.marks_of
    built_mock = analyze_stats.built_boards
    assert isinstance(scores_mock, AsyncMock)
    assert isinstance(marks_mock, AsyncMock)
    assert isinstance(built_mock, AsyncMock)

    skip = {main.board_id} if case == "skip_public" else frozenset()
    grants, states = await board_keys.authorized_answers(
        session, [main.board_id], skip_boards=skip
    )

    if case == "skip_public":
        assert not grants and not states
        grades.assert_not_awaited()
        return

    by_key = {row.key: row for row in grants}
    state_by_key = {row.key: row for row in states}
    if case in {"private", "archived", "public_proof_failed"}:
        assert set(by_key) == {"user:owner", EVIDENCE_KEY} and not state_by_key
        assert by_key["user:owner"].priority == 1
        assert by_key[EVIDENCE_KEY].priority == 2
        assert by_key["user:owner"].owner_kind == "benchmark"
        assert by_key["user:owner"].owner_id == benchmark.benchmark_id
        assert by_key["user:owner"].judge_board_id == judge.board_id
        assert by_key[EVIDENCE_KEY].judge_board_id == judge.board_id
        # Shared intrinsic status: scores_state/marks_of/built_boards called once.
        assert scores_mock.await_count == 1
        assert marks_mock.await_count == 1
        assert built_mock.await_count == 1
        assert grades.await_count == 2
    elif case == "owner_only_trial":
        assert set(by_key) == {"user:owner"}
        assert set(state_by_key) == {EVIDENCE_KEY}
        assert state_by_key[EVIDENCE_KEY].waiting is False
        assert state_by_key[EVIDENCE_KEY].priority == 2
    elif case == "owner_only_judge":
        assert set(by_key) == {"user:owner", EVIDENCE_KEY} and not state_by_key
        assert by_key["user:owner"].judge_board_id == judge.board_id
        assert by_key[EVIDENCE_KEY].judge_board_id is None
        # Different judge pairing -> intrinsic computed twice (with and without judge).
        assert scores_mock.await_count == 2
        assert marks_mock.await_count == 2
    elif case == "hidden_task":
        assert set(by_key) == {EVIDENCE_KEY}
        assert set(state_by_key) == {"user:owner"}
        assert state_by_key["user:owner"].waiting is False
        assert state_by_key["user:owner"].priority == 1
    elif case == "inactive_owner":
        assert set(by_key) == {EVIDENCE_KEY}
        assert not state_by_key


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["model", "pending_partition", "removed_setup"])
async def test_authorized_answers_model_board_and_pending_partition(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Model setups grant both audiences; pending partitions and removed setups write
    waiting or denied `AnalyzeBoardState` rows."""
    from ge_api.db.tables import User
    from ge_api.services.run_visibility import EVIDENCE_KEY

    now = datetime.now(UTC)
    owner = User(user_id="owner", role=Role.ADMIN, is_active=True)
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=owner.user_id,
        name="Model bench",
        visibility="private",
        published_at=None,
        archived_at=None,
        deletion_started_at=None,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    model = AnalyzeModelStats(
        board_id=uuid4(),
        settings_id=uuid4(),
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
        task_ids=[uuid4()],
        page_trial_ids=[uuid4()],
        named_run_group_ids=[uuid4()],
    )
    requested = AnalyzeGroupStats(
        board_id=uuid4(),
        group_id=uuid4(),
        partition_id="v2",
        is_default=False,
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
        group_position=0,
    )
    fallback = AnalyzeGroupStats(
        board_id=uuid4(),
        group_id=requested.group_id,
        partition_id="v1",
        is_default=True,
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
        group_position=0,
    )
    setup = LeaderboardModelSettings(
        id=model.settings_id,
        custom_benchmark_id=benchmark.benchmark_id,
        kind="benchmark",
        definition={},
    )

    async def execute(statement: Any) -> list[tuple[Any, ...]]:
        """Return group or model row tuples matching the parameterized case."""
        is_model = "analyze_model_stats" in str(statement)
        if case == "pending_partition":
            return [] if is_model else [(requested, benchmark, owner)]
        return [(model, benchmark, owner)] if is_model else []

    async def get(table: Any, key: Any) -> Any:
        """Supply setup/model rows for model cases and None for removed setup."""
        if table is LeaderboardModelSettings and key == model.settings_id:
            return None if case == "removed_setup" else setup
        if table is AnalyzeModelStats and key == model.settings_id:
            return model
        return None

    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = execute
    session.get.side_effect = get
    monkeypatch.setattr(
        analyze_stats, "_hidden_tasks", AsyncMock(return_value=({}, {}))
    )
    monkeypatch.setattr(analyze_stats, "viewer_reads_all", AsyncMock(return_value=True))
    _status_inputs(
        monkeypatch,
        model.board_id if case != "pending_partition" else fallback.board_id,
    )

    if case == "pending_partition":
        owner_stub = SimpleNamespace(definitions=AsyncMock(return_value=[]))
        monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: owner_stub)
        monkeypatch.setattr(analyze_stats, "saved_groups", lambda _: [requested])
        monkeypatch.setattr(
            analyze_stats, "_saved_families", AsyncMock(return_value=set())
        )
        session.scalars.side_effect = [[], [fallback], [], [fallback], [], [fallback]]
        grants, states = await board_keys.authorized_answers(
            session, [requested.board_id]
        )
        assert not grants
        assert {(s.key, s.priority, s.waiting, s.is_default) for s in states} == {
            ("user:owner", 1, True, False),
            (EVIDENCE_KEY, 2, True, False),
        }
        return

    grants, states = await board_keys.authorized_answers(session, [model.board_id])
    if case == "removed_setup":
        assert not grants
        assert {(s.key, s.priority, s.waiting) for s in states} == {
            ("user:owner", 1, False),
            (EVIDENCE_KEY, 2, False),
        }
        return
    assert not states
    assert {(g.key, g.priority, g.settings_id, g.judge_board_id) for g in grants} == {
        ("user:owner", 1, model.settings_id, None),
        (EVIDENCE_KEY, 2, model.settings_id, None),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "private_publish",
        "private_to_public_cleanup",
        "public_proof_failed_reasks_for_watches",
        "owner_changed_prunes_old_key",
        "standing_wait_clamped_per_key",
        "version_mismatch_drops_grant",
        "deleting_cleans_up",
    ],
)
async def test_drain_authorized_grants_lifecycle(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`drain_public_asks` publishes, prunes, clamps waits per `(board_id, key)`, and
    registers owner/org watches before granting proof-failed public boards."""
    from contextlib import asynccontextmanager

    import sqlalchemy as sa

    from ge_api.services.run_visibility import EVIDENCE_KEY

    now = datetime.now(UTC)
    main, benchmark_id, group_id = uuid4(), uuid4(), uuid4()
    owner_grant = AnalyzeBoardGrant(
        board_id=main,
        key="user:owner",
        priority=1,
        owner_kind="benchmark",
        owner_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        computed_at=now,
        judge_board_id=None,
        judge_computed_at=None,
        status={"building": False},
    )
    admin_grant = AnalyzeBoardGrant(
        board_id=main,
        key=EVIDENCE_KEY,
        priority=2,
        owner_kind="benchmark",
        owner_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        computed_at=now,
        judge_board_id=None,
        judge_computed_at=None,
        status={"building": False},
    )
    pub_answer = PublicAnalyzeBoard(
        board_id=main,
        key=SIGNED_IN_KEY,
        benchmark_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        computed_at=now,
        judge_board_id=None,
        judge_computed_at=None,
        status={"building": False},
    )
    pub_denied = PublicAnalyzeState(
        board_id=main,
        key=SIGNED_IN_KEY,
        benchmark_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        waiting=False,
    )
    wait_states = [
        AnalyzeBoardState(
            board_id=main,
            key="user:owner",
            priority=1,
            owner_kind="benchmark",
            owner_id=benchmark_id,
            settings_id=None,
            group_id=group_id,
            partition_id="v1",
            is_default=True,
            waiting=True,
        ),
        AnalyzeBoardState(
            board_id=main,
            key=EVIDENCE_KEY,
            priority=2,
            owner_kind="benchmark",
            owner_id=benchmark_id,
            settings_id=None,
            group_id=group_id,
            partition_id="v1",
            is_default=True,
            waiting=True,
        ),
    ]
    events: list[str] = []
    writes: list[tuple[str, str, Any, Any]] = []
    snapshot = AsyncMock(spec=AsyncSession)
    publish = AsyncMock(spec=AsyncSession)

    @asynccontextmanager
    async def begin():
        """Yield the read snapshot then the locked writer session."""
        if not events:
            events.append("read")
            yield snapshot
        else:
            events.append("write")
            yield publish

    async def read(statement, *_args):
        """Return one standing ask with watched deps."""
        if isinstance(statement, sa.TextClause):
            return []
        return [(main, 5, 2, [main, benchmark_id])]

    async def write(statement, *args):
        """Simulate the locked publish checks and record every write."""
        if statement.is_select:
            text = str(statement)
            if "pg_advisory_xact_lock" in text:
                events.append("locked")
                return []
            if "public_analyze_asks" in text:
                return [(main, 5, 2)]
            if "FROM public_analyze_boards" in text and "UNION ALL" not in text:
                return []
            if (
                "FROM analyze_board_grants" in text
                and "FROM analyze_board_states" in text
            ):
                # Only user:owner held a standing grant; admin did not.
                return [(main, "user:owner")]
            if "FROM analyze_board_grants" in text:
                if case == "private_to_public_cleanup":
                    return [(main, "user:owner"), (main, EVIDENCE_KEY)]
                if case == "owner_changed_prunes_old_key":
                    return [(main, "user:old_owner"), (main, EVIDENCE_KEY)]
                if case == "deleting_cleans_up":
                    return [(main, "user:owner")]
                return []
            if "FROM analyze_board_states" in text:
                if case == "deleting_cleans_up":
                    return [(main, EVIDENCE_KEY)]
                return []
            stored_ts = (
                datetime(2026, 12, 30, 1, tzinfo=UTC)
                if case == "version_mismatch_drops_grant"
                else now
            )
            return _current(
                [main],
                [
                    AnalyzeGroupStats(
                        board_id=main, benchmark_id=benchmark_id, computed_at=stored_ts
                    )
                ],
            )
        writes.append(
            (
                statement.__visit_name__,
                statement.table.name,
                args[0] if args else None,
                statement,
            )
        )
        return []

    snapshot.execute.side_effect = read
    publish.execute.side_effect = write
    deps = {} if case == "deleting_cleans_up" else {main: {main, benchmark_id}}
    watched = (
        set()
        if case in {"public_proof_failed_reasks_for_watches", "deleting_cleans_up"}
        else {main}
    )
    monkeypatch.setattr(
        board_keys, "board_inputs", AsyncMock(return_value=(deps, watched))
    )
    if case == "private_to_public_cleanup":
        monkeypatch.setattr(
            board_keys, "public_answers", AsyncMock(return_value=([pub_answer], []))
        )
    elif case == "public_proof_failed_reasks_for_watches":
        monkeypatch.setattr(
            board_keys, "public_answers", AsyncMock(return_value=([], [pub_denied]))
        )
    else:
        monkeypatch.setattr(
            board_keys, "public_answers", AsyncMock(return_value=([], []))
        )
    auth_mock = AsyncMock(
        return_value=([], wait_states)
        if case == "standing_wait_clamped_per_key"
        else ([owner_grant, admin_grant], [])
    )
    monkeypatch.setattr(board_keys, "authorized_answers", auth_mock)
    monkeypatch.setattr(
        board_keys, "_grant_line", SimpleNamespace(info=lambda *_args: None)
    )
    passes: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        board_keys, "_pass_line", SimpleNamespace(info=lambda *a: passes.append(a))
    )
    factory = MagicMock(spec=async_sessionmaker, begin=begin)
    await board_keys.drain_public_asks(factory)

    ops = [(op, table) for op, table, _, _ in writes]
    if case == "private_publish":
        grant_inserts = [
            rows
            for op, t, rows, _ in writes
            if op == "insert" and t == "analyze_board_grants"
        ]
        assert len(grant_inserts) == 1
        assert {(r["key"], r["priority"]) for r in grant_inserts[0]} == {
            ("user:owner", 1),
            (EVIDENCE_KEY, 2),
        }
        assert ops[-1] == ("delete", "public_analyze_asks")
        assert passes[0][2] == 1
    elif case == "private_to_public_cleanup":
        auth_mock.assert_not_awaited()
        assert ("insert", "public_analyze_boards") in ops
        assert ("delete", "analyze_board_grants") in ops
        assert ops[-1] == ("delete", "public_analyze_asks")
    elif case == "public_proof_failed_reasks_for_watches":
        auth_mock.assert_not_awaited()
        assert ("insert", "public_analyze_states") in ops
        assert ("update", "public_analyze_asks") in ops
        assert ("delete", "public_analyze_asks") not in ops
        assert not any(
            t in {"analyze_board_grants", "analyze_board_states"} for _, t in ops
        )
    elif case == "owner_changed_prunes_old_key":
        del_stmt = next(
            stmt
            for op, t, _, stmt in writes
            if op == "delete" and t == "analyze_board_grants"
        )
        assert list(del_stmt.compile().params.values()) == [[main], ["user:old_owner"]]
        assert ("insert", "analyze_board_grants") in ops
    elif case == "standing_wait_clamped_per_key":
        state_inserts = [
            rows
            for op, t, rows, _ in writes
            if op == "insert" and t == "analyze_board_states"
        ]
        assert len(state_inserts) == 1
        assert {r["key"]: r["waiting"] for r in state_inserts[0]} == {
            "user:owner": True,
            EVIDENCE_KEY: False,
        }
    elif case == "version_mismatch_drops_grant":
        assert not ops
    elif case == "deleting_cleans_up":
        assert ("delete", "public_analyze_inputs") in ops
        assert ("delete", "analyze_board_grants") in ops
        assert ("delete", "analyze_board_states") in ops
        assert ops[-1] == ("delete", "public_analyze_asks")


def test_authorized_grants_tables_and_migration_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ORM tables match the migration's zero-FK composite-PK schema, and the migration
    manages triggers on all five access tables and filters deleting boards."""
    from pathlib import Path
    from runpy import run_path

    import sqlalchemy as sa
    from alembic import op

    for model, expected_cols, expected_pk, expected_indexes in (
        (
            AnalyzeBoardGrant,
            [
                "board_id",
                "key",
                "priority",
                "owner_kind",
                "owner_id",
                "settings_id",
                "group_id",
                "partition_id",
                "is_default",
                "computed_at",
                "judge_board_id",
                "judge_computed_at",
                "status",
            ],
            ["board_id", "key"],
            {"ix_analyze_board_grants_selection"},
        ),
        (
            AnalyzeBoardState,
            [
                "board_id",
                "key",
                "priority",
                "owner_kind",
                "owner_id",
                "settings_id",
                "group_id",
                "partition_id",
                "is_default",
                "waiting",
            ],
            ["board_id", "key"],
            {"ix_analyze_board_states_selection"},
        ),
        (
            PublicAnalyzeArchive,
            ["txid", "source_id"],
            ["txid", "source_id"],
            set(),
        ),
    ):
        table = model.__table__
        assert isinstance(table, sa.Table)
        assert [c.name for c in table.columns] == expected_cols
        assert [c.name for c in table.primary_key.columns] == expected_pk
        assert not table.foreign_keys
        assert {idx.name for idx in table.indexes} == expected_indexes

    migration = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261230_authorized_analyze_board_grants.py"
        )
    )
    executed: list[str] = []
    created_tables: list[str] = []
    dropped_tables: list[str] = []
    monkeypatch.setattr(op, "execute", executed.append)
    monkeypatch.setattr(
        op, "create_table", lambda name, *_a, **_kw: created_tables.append(name)
    )
    monkeypatch.setattr(op, "create_index", MagicMock())
    monkeypatch.setattr(op, "drop_table", dropped_tables.append)

    migration["upgrade"]()
    upgrade_sql = "\n".join(executed)
    assert created_tables == [
        "analyze_board_grants",
        "analyze_board_states",
        "public_analyze_archives",
    ]
    for new_table in (
        "task_shares",
        "custom_benchmark_shares",
        "organization_members",
        "organizations",
        "users",
    ):
        for event in ("INSERT", "UPDATE", "DELETE"):
            expected_trigger = (
                f"CREATE TRIGGER pa_{event.lower()}_{new_table} "
                f"AFTER {event} ON {new_table}"
            )
            assert expected_trigger in upgrade_sql
        assert (
            f"CREATE TRIGGER pa_truncate_{new_table} AFTER TRUNCATE ON {new_table}"
            in upgrade_sql
        )
    settle = " ".join(migration["_SETTLE_AFTER"].split())
    assert settle.count("WHERE cb.deletion_started_at IS NULL") == 2
    assert "g.key LIKE 'member:%'" in settle
    assert "s.key LIKE 'member:%'" in settle
    assert "g.owner_kind = 'benchmark' AND g.owner_id = ANY(archived_ids)" in settle

    executed.clear()
    migration["downgrade"]()
    downgrade_sql = "\n".join(executed)
    assert dropped_tables == [
        "public_analyze_archives",
        "analyze_board_states",
        "analyze_board_grants",
    ]
    for new_table in (
        "task_shares",
        "custom_benchmark_shares",
        "organization_members",
        "organizations",
        "users",
    ):
        for event in ("insert", "update", "delete", "truncate"):
            assert (
                f"DROP TRIGGER pa_{event}_{new_table} ON {new_table}" in downgrade_sql
            )
        assert f"DROP FUNCTION pa_{new_table}()" in downgrade_sql
