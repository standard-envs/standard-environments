"""Mocked unit tests for the public row Zero publishes beside each stored round."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from test_stored_dataset_leaderboard_read import (
    DIGEST_C,
    SETTINGS,
    _config,
    _header,
    _ScriptedSession,
    _snapshot_rows,
    _stored_row,
    _wire_stored_read,
)

from ge_api.db.tables import StoredDatasetRoundRow, StoredDatasetRounds
from ge_api.routers import datasets as datasets_router
from ge_api.services import analyze_rebuild, analyze_stats, stored_dataset_rounds

#: What REST fills when it reads a row: names, the round registry and its analyses, and
#: the missing-task window and count it pages from public tasks.
READ_TIME = {
    "contributors",
    "round_id",
    "latest_analysis_id",
    "missing_tasks",
    "missing_task_total",
    "missing_task_limit",
    "missing_task_offset",
}
SECRET_ARGUMENT = "--api-key=sk-held-in-argument-text"
ROUTED_JUDGE = {
    "backend": "openai",
    "model": "gpt-5",
    "effort": "high",
    "credential_source": "platform",
    "credential_provider": "openai",
}


def _stored(row: StoredDatasetRoundRow) -> stored_dataset_rounds.StoredRound:
    """The build's round for a stored row, as `dataset_rounds_for_store` hands it on."""
    return stored_dataset_rounds.StoredRound(
        config_digest=row.config_digest,
        round_pool=row.round_pool,
        round_number=row.round_number,
        complete=row.complete,
        score=row.score,
        completed_at=row.completed_at,
        covered_tasks=row.covered_tasks,
        payload=row.payload,
        missing_ordinals=row.missing_ordinals,
    )


def _routed(row: StoredDatasetRoundRow) -> StoredDatasetRoundRow:
    """*row* judged on a funded route, with an uncredited share beside its own."""
    row.payload["judges"] = [{"judge": ROUTED_JUDGE, "trial_count": row.covered_tasks}]
    row.payload["credential_sources"] = ["platform"]
    row.payload["contributors"].append(
        {"user_id": "importer-1", "attributed": False, "task_count": 1}
    )
    return row


@pytest.mark.parametrize("incomplete_loaded", [False, True], ids=["plain", "loaded"])
async def test_public_row_is_rests_row_less_its_read_time_fields(
    monkeypatch: pytest.MonkeyPatch, incomplete_loaded: bool
) -> None:
    """Only the replica gets the enrichment marker. Shares omit uncredited users,
    and incomplete rounds keep the public digest and key."""
    dataset_id = uuid4()
    loaded = _config(load_settings={"llama_extra_args": [SECRET_ARGUMENT]})
    complete = _routed(_stored_row(dataset_id, config=loaded))
    incomplete = _routed(
        _stored_row(
            dataset_id,
            digest=DIGEST_C,
            complete=False,
            score=0.5,
            covered_tasks=2,
            missing_ordinals=[0, 2],
            config=loaded if incomplete_loaded else None,
        )
    )
    header = _header(dataset_id)
    for row in (complete, incomplete):
        row.payload.update(workflow_enriched=True, competitor_kind="single")
    _wire_stored_read(monkeypatch)
    served = (
        await datasets_router.get_dataset_leaderboard(
            principal=None,
            session=_ScriptedSession(
                header=header,
                scalars=[header.task_ids],
                executed=[
                    _snapshot_rows(
                        ranked=[(complete, uuid4(), uuid4())],
                        nearest=incomplete,
                        missing_tasks=[
                            {"task_id": uuid4(), "name": "t0", "task_version": 1}
                        ],
                    )
                ],
            ),
            settings=SETTINGS,
            dataset_id=dataset_id,
        )
    ).model_dump(mode="json")
    rest = [served["items"][0], served["nearest_incomplete_round"]]

    public = [
        stored_dataset_rounds.public_round(_stored(row), task_count=4, observed={})
        for row in (complete, incomplete)
    ]

    for mine, theirs, covered in zip(public, rest, (4, 2), strict=True):
        assert mine.get("workflow_enriched") is True
        assert "workflow_enriched" not in theirs
        mine.pop("workflow_enriched")
        shares = mine.pop("contributor_shares")
        assert mine == {k: v for k, v in theirs.items() if k not in READ_TIME}
        assert shares == [
            {"user_id": "user-1", "attributed": True, "task_count": covered},
            {"user_id": None, "attributed": False, "task_count": 1},
        ]
    text = json.dumps(public)
    for withheld in (SECRET_ARGUMENT, complete.config_digest, "importer-1"):
        assert withheld not in text
    assert "credential_source" not in json.dumps(public[0])
    assert public[1]["configuration"]["credential_source"] == "platform"
    assert public[1]["configuration"]["judges"][0]["credential_provider"] == "openai"
    assert public[1]["configuration"]["digest"] == rest[1]["configuration"]["digest"]
    assert public[1]["round_key"] == rest[1]["round_key"]
    assert (
        public[1]["round_key"]["config_digest"] == DIGEST_C
    ) is not incomplete_loaded


async def test_rows_are_upserted_with_their_public_row_then_given_registered_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer upserts each round on its key with its public row and no ORM
    re-insert, then sets complete rows' registered ids, as a registration does."""
    dataset_id, board_id = uuid4(), uuid4()
    complete = _stored(_stored_row(dataset_id))
    incomplete = _stored(
        _stored_row(
            dataset_id,
            digest=DIGEST_C,
            complete=False,
            covered_tasks=2,
            missing_ordinals=[1],
        )
    )
    writer = MagicMock()
    writer.execute = AsyncMock(return_value=MagicMock())
    writer.scalars = AsyncMock(return_value=[])
    writer.scalar = AsyncMock(return_value=board_id)
    writer.flush = AsyncMock()
    writer.add_all = MagicMock()
    monkeypatch.setattr(stored_dataset_rounds, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(
        stored_dataset_rounds, "observed_efforts", AsyncMock(return_value={})
    )
    built = stored_dataset_rounds.StoredDatasetBuild(
        task_ids=[uuid4() for _ in range(4)],
        trial_ids=[],
        rounds=[complete, incomplete],
    )

    await stored_dataset_rounds._replace_rows(writer, dataset_id, built)

    writer.add_all.assert_not_called()
    sqls = [_sql(call.args[0]) for call in writer.execute.call_args_list]
    header = (
        writer.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    assert header.params["public_rows"] is True
    assert "task_modes=(SELECT CAST(array_remove(" in str(header)
    assert built.task_ids in header.params.values()
    upserts = [
        call.args
        for call in writer.execute.call_args_list
        if len(call.args) == 2 and "ON CONFLICT" in _sql(call.args[0])
    ]
    assert len(upserts) == 1
    written = {row["config_digest"]: row for row in upserts[0][1]}
    assert not any("round_id" in row for row in written.values())
    ids = next(i for i, sql in enumerate(sqls) if "SET round_id=" in sql)
    assert sqls.index(_sql(upserts[0][0])) < ids
    assert (
        "CASE WHEN stored_dataset_round_rows.complete THEN (SELECT "
        "completed_rounds.round_id"
    ) in sqls[ids]
    for stored in (complete, incomplete):
        shown = written[stored.config_digest]["public_row"]
        assert shown["round_number"] == 1
        assert shown["configuration"]["model_name"] == "gpt-5"
        assert shown["contributor_shares"][0]["user_id"] == "user-1"
        assert not {"config", "judges", "credential_sources"} & shown.keys()
    assert written[incomplete.config_digest]["public_row"]["covered_task_count"] == 2


async def test_a_header_whose_rows_lack_public_rows_is_owed_and_rebuilt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unmarked, published header written before rows carried `public_row` is owed
    by the start pass and rebuilt by `_rebuild_rounds_header`, with no mark."""
    dataset_id, board_id = uuid4(), uuid4()
    statements: list[Any] = []

    async def _scalars(statement: Any) -> list[Any]:
        """Record each owner query; only the header query names this dataset."""
        statements.append(statement)
        return (
            [dataset_id]
            if statement.column_descriptions[0]["entity"] is StoredDatasetRounds
            else []
        )

    session = MagicMock()
    session.scalars = AsyncMock(side_effect=_scalars)
    monkeypatch.setattr(
        analyze_stats, "marked_model_group_owners", AsyncMock(return_value=set())
    )
    await analyze_stats.marked_owners(session, owed=True)
    owed = [
        s
        for s in statements
        if s.column_descriptions[0]["entity"] is StoredDatasetRounds
    ][-1]
    where = str(
        owed.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "stored_dataset_rounds.public_rows IS false" in where

    written: list[UUID] = []
    built = stored_dataset_rounds.StoredDatasetBuild(
        task_ids=[uuid4()], trial_ids=[], rounds=[]
    )

    class _BuiltSession:
        """A session double with one published, unmarked header lacking public rows."""

        @asynccontextmanager
        async def begin(self) -> Any:
            """Yield self as an active transaction."""
            yield self

        async def get(self, model: Any, key: Any, **kwargs: Any) -> Any:
            """Answer the dataset's publication."""
            return SimpleNamespace(dataset_id=dataset_id)

        async def scalar(self, statement: Any) -> Any:
            """A `withdrawal_seq` that does not move."""
            return 7

        async def scalars(self, statement: Any) -> Any:
            """The header's board id."""
            return [board_id]

        async def execute(self, statement: Any) -> Any:
            """The header row: published, its rows written before `public_row`."""
            res = MagicMock()
            res.all.return_value = [
                SimpleNamespace(
                    dataset_id=dataset_id,
                    board_id=board_id,
                    published=True,
                    public_rows=False,
                )
            ]
            return res

    @asynccontextmanager
    async def _sessions() -> Any:
        """Yield a fresh session double."""
        yield _BuiltSession()

    monkeypatch.setattr(analyze_stats, "reading", lambda s: s)
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "scored_changes", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "_lock_dataset", AsyncMock())
    monkeypatch.setattr(analyze_stats, "_moved", AsyncMock(return_value=False))
    monkeypatch.setattr(analyze_stats, "_remarked", AsyncMock(return_value=False))
    monkeypatch.setattr(analyze_stats, "clear_mark", AsyncMock())
    monkeypatch.setattr(
        analyze_stats, "dataset_rounds_for_store", AsyncMock(return_value=built)
    )
    monkeypatch.setattr(
        analyze_stats,
        "write_dataset_rounds",
        AsyncMock(side_effect=lambda _w, did, _b, **kw: written.append(did)),
    )
    monkeypatch.setattr(analyze_stats, "_lock_header", AsyncMock(return_value=7))

    result = await analyze_stats._rebuild_rounds_header(_sessions, dataset_id)  # type: ignore[arg-type]
    assert result.failed is False
    assert written == [dataset_id]


@pytest.mark.parametrize("error", [None, RuntimeError("connection lost")])
async def test_an_unmarked_rebuild_refreshes_only_its_datasets_modes(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    """A re-indexed task leaves no mark, so the pass it asks for scores nothing and
    refreshes its own dataset's modes; an error fails this step, not the whole pass."""
    dataset_id = uuid4()
    header = SimpleNamespace(board_id=uuid4(), published=True, public_rows=True)
    session = MagicMock()
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock(return_value=None)

    @asynccontextmanager
    async def _sessions() -> Any:
        """Yield the one session double."""
        yield session

    monkeypatch.setattr(
        analyze_stats, "_owner_marks", AsyncMock(return_value=([header], {}))
    )
    build, refresh = AsyncMock(), AsyncMock(side_effect=error)
    monkeypatch.setattr(analyze_stats, "dataset_rounds_for_store", build)
    monkeypatch.setattr(analyze_stats, "refresh_task_modes", refresh)

    result = await analyze_stats._rebuild_rounds_header(_sessions, dataset_id)  # type: ignore[arg-type]

    assert result.failed is (error is not None)
    build.assert_not_awaited()
    assert refresh.await_args is not None
    which = refresh.await_args.args[1]
    assert which.compare(StoredDatasetRounds.dataset_id == dataset_id)


@pytest.mark.parametrize("moved", [True, False])
async def test_a_mode_refresh_writes_only_the_headers_it_holds(moved: bool) -> None:
    """It locks the headers whose modes differ, in id order, and updates those alone;
    with none it writes nothing, so Zero receives no change."""
    held = [uuid4()] if moved else []
    result = MagicMock()
    result.tuples.return_value.all.return_value = [(each, 4) for each in held]
    session = MagicMock(execute=AsyncMock(return_value=result))

    await stored_dataset_rounds.refresh_task_modes(session, sa.true())

    sent = [call.args[0] for call in session.execute.call_args_list]
    lock = " ".join(_sql(sent[0]).split())
    # The driver binds each mode as varchar, and `text[]` compares with no `varchar[]`.
    assert "task_modes IS DISTINCT FROM (SELECT CAST(array_remove(" in lock
    assert "AS TEXT[])" in lock
    assert lock.endswith("ORDER BY stored_dataset_rounds.dataset_id FOR NO KEY UPDATE")
    assert len(sent) == (2 if moved else 1)
    if moved:
        update = sent[1].compile(dialect=postgresql.dialect())
        assert "UPDATE stored_dataset_rounds SET task_modes=(SELECT" in str(update)
        assert held in update.params.values()


async def test_a_moved_task_asks_for_the_datasets_holding_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The re-index asks for the rebuild without locking a header itself, and reads
    nothing when no task moved."""
    task_id, dataset_id = uuid4(), uuid4()
    session = MagicMock(scalars=AsyncMock(return_value=[dataset_id]))
    asked = MagicMock()
    monkeypatch.setattr(analyze_rebuild, "request_rebuilds", asked)

    await stored_dataset_rounds.ask_task_modes(session, set())
    session.scalars.assert_not_awaited()
    asked.assert_not_called()

    await stored_dataset_rounds.ask_task_modes(session, {task_id})
    read = session.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "canonical_dataset_tasks.task_id = ANY" in str(read)
    assert "FOR " not in str(read)
    assert [task_id] in read.params.values()
    assert asked.call_args.args[1] == [("dataset", dataset_id)]


def _sql(statement: Any) -> str:
    """*statement* as PostgreSQL runs it."""
    return str(statement.compile(dialect=postgresql.dialect()))


def _locks_then(sqls: list[str], changed: str) -> list[int | None]:
    """Where the stored header lock and the *changed* row update fall in *sqls*."""
    lock = next(
        (
            i
            for i, sql in enumerate(sqls)
            if "FROM stored_dataset_rounds" in sql and "FOR NO KEY UPDATE" in sql
        ),
        None,
    )
    update = next(
        (
            i
            for i, sql in enumerate(sqls)
            if sql.startswith("UPDATE stored_dataset_round_rows") and changed in sql
        ),
        None,
    )
    return [lock, update]


async def test_registering_a_round_sets_its_stored_rows_round_id_in_that_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A round the registry inserts after a build gives the stored complete row its id
    in the registry's own transaction, after the header lock a rebuild also takes."""
    from ge_api.services import completed_rounds

    dataset_id = uuid4()
    executed: list[str] = []

    async def _execute(statement: Any, *rest: Any) -> Any:
        """Record each statement; the header lock finds the dataset's built header."""
        sql = _sql(statement) if hasattr(statement, "compile") else str(statement)
        executed.append(sql)
        result = MagicMock()
        result.all.return_value = [
            (DIGEST_C, "community", 1, [uuid4()], datetime(2026, 12, 16, tzinfo=UTC))
        ]
        result.tuples.return_value.all.return_value = [(dataset_id, 4)]
        return result

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)
    session.scalars = AsyncMock(return_value=[])
    session.flush = AsyncMock()
    monkeypatch.setattr(
        completed_rounds, "database_now", AsyncMock(return_value=datetime.now(UTC))
    )
    monkeypatch.setattr(completed_rounds, "_apply", AsyncMock(return_value=1))
    monkeypatch.setattr(completed_rounds, "notify_leaderboard_pages", AsyncMock())

    await completed_rounds._register_dataset(session, dataset_id, 4)

    lock, update = _locks_then(executed, "SET round_id=")
    assert lock is not None and update is not None and lock < update
    assert (
        "completed_rounds.round_number = stored_dataset_round_rows.round_number"
        in (executed[update])
    )


@pytest.mark.parametrize("complete", [True, False])
async def test_a_new_logged_level_relabels_its_digests_stored_rows_from_the_follow_ask(
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
) -> None:
    """Logging a level locks no stored header in the ingest; the follow ask it leaves
    relabels the digest's stored rows as REST would, and no explicit-level row."""
    from ge_api.services import campaign_follow_asks, effective_effort
    from ge_api.services.evaluation_config import PROVIDER_DEFAULT

    dataset_id = uuid4()
    defaulted = _stored_row(
        dataset_id,
        digest=DIGEST_C,
        complete=complete,
        covered_tasks=4 if complete else 3,
        missing_ordinals=None if complete else [3],
        config={**_config(), "reasoning_effort": PROVIDER_DEFAULT},
    )
    explicit = _stored_row(dataset_id, digest=DIGEST_C, score=0.5)
    for row in (defaulted, explicit):
        row.row_id = uuid4()
        row.public_row = stored_dataset_rounds.public_round(
            row, task_count=4, observed={}
        )
    assert defaulted.public_row["configuration"]["effective_reasoning_effort"] == (
        "default effort"
    )
    executed: list[tuple[str, Any]] = []
    ask = SimpleNamespace(comparison_configs=[DIGEST_C])

    async def _execute(statement: Any, *rest: Any) -> Any:
        """Record each statement and its rows; the ask read finds the ask, and the
        header lock finds one built header."""
        executed.append((_sql(statement), rest[0] if rest else None))
        result = MagicMock()
        result.one_or_none.return_value = (ask, None)
        result.tuples.return_value.all.return_value = [(dataset_id, 4)]
        return result

    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    session.execute = AsyncMock(side_effect=_execute)
    session.scalars = AsyncMock(return_value=[defaulted, explicit])
    session.delete = AsyncMock()
    monkeypatch.setattr(
        stored_dataset_rounds,
        "observed_efforts",
        AsyncMock(return_value={DIGEST_C: ("high",)}),
    )
    monkeypatch.setattr(campaign_follow_asks, "mark_campaign_comparisons", AsyncMock())

    assert await effective_effort.record_observed_efforts(session, DIGEST_C, ["high"])
    assert _locks_then([sql for sql, _ in executed], "SET public_row=") == [None, None]

    executed.clear()
    await campaign_follow_asks.finish_ask(session, 1)

    lock, update = _locks_then([sql for sql, _ in executed], "SET public_row=")
    assert lock is not None and update is not None and lock < update
    written = executed[update][1]
    assert [row["row"] for row in written] == [defaulted.row_id]
    assert written[0]["shown"]["configuration"]["effective_reasoning_effort"] == "high"
    assert "competitor_kind" not in written[0]["shown"]
    assert "workflow_enriched" not in written[0]["shown"]
    session.delete.assert_awaited_once_with(ask)
