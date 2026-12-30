"""A metric re-read leaves a dataset's stored rounds alone only when nothing they are
built from moved and they already store every trial it could show (STA-1537)."""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import visitors

from ge_api.db.tables import JobOutcome, TrialGrade, TrialMetricValue, TrialOutcome
from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    canonical_task_counts,
    completed_rounds,
    leaderboard_totals,
    publication_ranking,
    stored_dataset_rounds,
)
from ge_api.services import score_projection as sp

FAMILY = ("acme", "task")
JOB, SHOWN, ERRORED = uuid4(), uuid4(), uuid4()
VALUES, OUTCOMES = TrialMetricValue.__tablename__, TrialOutcome.__tablename__
#: What the drain decides for a job that holds a trial.
HOLDS: dict[str, Any] = {"holds": True, "marks": {FAMILY}}


async def test_the_rounds_builder_reads_only_what_the_registry_names() -> None:
    """Check the round and enrichment statements against the field registry."""
    from test_stored_dataset_leaderboard_read import _result, _stored_row

    dataset = uuid4()
    row = {
        **stored_dataset_rounds.stored_round(_stored_row(dataset, covered_tasks=1)),
        "member_ids": [uuid4()],
        "member_ordinals": [1],
        "members": 1,
        "complete": True,
        "dependencies": [SHOWN],
        "missing_ordinals": None,
        "counted": {str(SHOWN): str(SHOWN)},
    }
    session = Mock(
        execute=AsyncMock(
            side_effect=[
                _result([row], mappings=True),
                _result([], mappings=True),
                _result([]),
            ]
        )
    )
    await stored_dataset_rounds.dataset_rounds_for_store(session, dataset)

    read: dict[str, set[str]] = defaultdict(set)
    for call in session.execute.await_args_list:
        for node in visitors.iterate(call.args[0]):
            assert not isinstance(node, sa.TextClause) or "." not in node.text
            table = getattr(node, "table", None)
            source = table.element if isinstance(table, sa.Alias) else table
            if isinstance(node, sa.TableClause):
                read[node.name] |= set()
            elif isinstance(source, sa.TableClause):
                assert isinstance(node, sa.ColumnClause)
                read[source.name].add(node.name)

    projected = stored_dataset_rounds.ROUND_PROJECTED
    fields = {t: columns for t, columns in read.items() if t not in projected}
    assert fields == stored_dataset_rounds.ROUND_FIELDS
    assert projected <= set(read)
    # A table the projection writes cannot be listed as plain fields: the drain compares
    # the names it moved with `ROUND_PROJECTED` alone.
    written = {m.__tablename__ for m in (TrialGrade, JobOutcome, TrialMetricValue)}
    assert not written & set(fields)


def _row(**given: Any) -> SimpleNamespace:
    """A queued re-read of JOB, or another row by the fields *given*."""
    return SimpleNamespace(
        **{
            "queue_id": 1,
            "job_id": JOB,
            "drain_only": True,
            "queued_at": sp.REREADS_FLAGGED_AT,
        }
        | given
    )


#: The last moment whose rows the migration flagged by their time.
BY_TIME = sp.REREADS_FLAGGED_AT - timedelta(microseconds=1)


async def _marked(
    monkeypatch, rows: list[Any], moved: set[str], **decided: Any
) -> list[Any]:
    """The *settled* trials each board mark got when *rows* drain, their projection
    having moved a row in each of the *moved* tables."""
    outcome = {"evaluation_config_digest": "d1"}
    projection = sp.FamilyProjection(
        {SHOWN: outcome | {"eligible": True}, ERRORED: outcome | {"eligible": False}},
        {},
        {},
        {},
        moved=frozenset(moved),
    )
    mark = AsyncMock(return_value={})
    for module, name, double in (
        (sp, "project_changes", AsyncMock(return_value={FAMILY: projection})),
        (sp, "_note_projection", Mock()),
        (sp, "_dequeue", AsyncMock()),
        (completed_rounds, "mark_round_registry", AsyncMock()),
        (publication_ranking, "refresh_publication_run_counts", AsyncMock()),
        (canonical_task_counts, "refresh_canonical_task_counts", AsyncMock()),
        (leaderboard_totals, "store_task_totals", AsyncMock()),
        (analyze_rebuild, "request_rebuilds", Mock()),
        (analyze_rebuild, "note_held_scores", Mock()),
        (analyze_stats, "mark_family_boards", mark),
    ):
        monkeypatch.setattr(module, name, double)
    plan = sp._Plan(rows, {JOB}, **(HOLDS | decided))
    await sp._project_and_mark(
        SimpleNamespace(sync_session=None),  # type: ignore[arg-type]
        *FAMILY,
        plan,
        SimpleNamespace(laps={}, line=None),  # type: ignore[arg-type]
    )
    return [call.kwargs.get("settled") for call in mark.await_args_list]


@pytest.mark.parametrize("going", [False, True], ids=["run over", "run going"])
@pytest.mark.parametrize("moved", [set(), {VALUES}], ids=["nothing", "metric value"])
async def test_a_quiet_reread_hands_its_eligible_trials_to_the_mark(
    monkeypatch, moved, going
) -> None:
    """Rounds read no metric value, so such a re-read names the trials they must store
    to be left alone; an errored trial counts in no round, so it is not one of them."""
    assert await _marked(monkeypatch, [_row()], moved, going=going) == [[SHOWN]]


@pytest.mark.parametrize(
    ("rows", "moved", "decided"),
    [
        pytest.param([_row()], {OUTCOMES, VALUES}, {}, id="an outcome moved"),
        pytest.param([_row()], {OUTCOMES}, {"going": True}, id="moved mid-run"),
        pytest.param([_row(drain_only=False)], set(), {}, id="a run's own row"),
        pytest.param(
            [_row(), _row(queue_id=2, drain_only=False)], set(), {}, id="both kinds"
        ),
        pytest.param([_row(queued_at=BY_TIME)], set(), {}, id="flagged by its time"),
        pytest.param(
            [_row(), _row(queue_id=2, queued_at=BY_TIME)],
            set(),
            {},
            id="one of two flagged by its time",
        ),
        pytest.param([_row()], set(), {"marks_family": True}, id="a removal"),
        pytest.param(
            [_row(job_id=None)], set(), {"marks_family": True}, id="an access row"
        ),
    ],
)
async def test_any_other_change_marks_the_rounds_as_before(
    monkeypatch, rows, moved, decided
) -> None:
    """A moved outcome, one row that is no proven re-read, or a removal names no settled
    trial, so every board the change reaches is marked."""
    found = await _marked(monkeypatch, rows, moved, **decided)
    assert found and set(found) == {None}


@pytest.mark.parametrize(
    ("settled", "same", "left"),
    [
        pytest.param([SHOWN], True, {"group", "stores"}, id="settled"),
        pytest.param([SHOWN], False, {"group", "stores", "header"}, id="not stored"),
        pytest.param(None, True, {"group", "stores", "header"}, id="any other change"),
    ],
)
async def test_only_a_settled_datasets_header_goes_unmarked(
    monkeypatch, settled, same, left
) -> None:
    """The header is dropped whichever way it was found, by its pool or by the trials it
    stores; the dataset's other boards and every benchmark board keep their mark."""
    dataset, benchmark = uuid4(), uuid4()
    boards = {name: uuid4() for name in ("group", "stores", "header", "benchmark")}

    def kind(name: str, owner: Any, found: list[str]) -> Any:
        """A board kind with one holder of the family, its boards *found*."""
        return SimpleNamespace(
            kind=name,
            holdings=AsyncMock(return_value={owner: {FAMILY}}),
            affected=AsyncMock(return_value={owner: [boards[b] for b in found]}),
        )

    async def storing(_session: Any, kind: Any, _owners: Any, _change: Any) -> Any:
        """The dataset's header and one more board already store a changed trial."""
        found = [boards["header"], boards["stores"]]
        return {dataset: found} if kind.kind == "dataset" else {}

    mark = AsyncMock()
    monkeypatch.setattr(
        analyze_stats,
        "BOARD_OWNERS",
        (
            kind("benchmark", benchmark, ["benchmark"]),
            kind("dataset", dataset, ["group", "header"]),
        ),
    )
    for name, double in (
        ("with_returned_parents", AsyncMock(side_effect=lambda _s, f: set(f))),
        ("lock_owners", AsyncMock()),
        ("_storing", storing),
        ("_rounds_owners", AsyncMock(return_value=set())),
        ("mark_model_settings_of", AsyncMock(return_value=set())),
        ("mark_boards", mark),
    ):
        monkeypatch.setattr(analyze_stats, name, double)
    monkeypatch.setattr(sp, "lineage_jobs", AsyncMock(return_value=[JOB]))
    session = Mock(scalars=AsyncMock(return_value=[boards["header"]] if same else []))

    owners = await analyze_stats.mark_family_boards(
        session, {FAMILY}, jobs=[JOB], settled=settled
    )

    assert session.scalars.await_count == (settled is not None), (
        "one read, datasets only"
    )
    marked = [set(call.args[1]) for call in mark.await_args_list]
    assert marked == [{boards["benchmark"]}, {boards[name] for name in left}]
    assert set(owners) == {("benchmark", benchmark), ("dataset", dataset)}


async def test_a_header_is_settled_only_published_unmarked_and_storing_every_trial():
    """A withdrawn header, one lacking a trial, and a marked one, whose running pass may
    store what it read earlier, all keep their mark: each is a condition of the read."""
    session = Mock(scalars=AsyncMock(return_value=[]))
    await analyze_stats._settled_headers(session, [uuid4()], [SHOWN])
    statement = session.scalars.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).split())
    for condition in (
        "stored_dataset_rounds.dataset_id = ANY",
        "AND stored_dataset_rounds.published AND",
        "AND stored_dataset_rounds.public_rows AND",
        "AND stored_dataset_rounds.trial_ids @> ",
        "AND NOT (EXISTS (SELECT * FROM analyze_board_parts WHERE "
        "analyze_board_parts.board_id = stored_dataset_rounds.board_id "
        "AND analyze_board_parts.part = %(part_1)s))",
    ):
        assert condition in sql, condition
    assert compiled.params["part_1"] == analyze_stats.MARK
    assert '["workflows"]' in compiled.params.values()
    # New members belong to a root, while new scores belong to the grade.
    assert "trial_team_members.trial_id = trial_outcomes.root_trial_id" in sql
    assert "trial_outcomes.trial_id = ANY" in sql
    assert "trial_rewards.trial_id = ANY" in sql
    assert "trial_rewards.status =" in sql and "scored" in compiled.params.values()
    assert "trial_rewards.dimension LIKE" in sql and "/" in compiled.params.values()
    # The last member or step may have disappeared since the previous build.
    assert "analyze_board_parts.value" in sql
    for key in ("counts", "team", "unresolved", "steps"):
        assert key in compiled.params.values()
    assert sql.count("NOT (EXISTS") >= 4
    for field in ("payload", "public_row"):
        assert f"stored_dataset_round_rows.{field}" in sql
    assert "workflow_enriched" in compiled.params.values()
