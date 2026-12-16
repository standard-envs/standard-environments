"""Mocked unit tests for the public row Zero publishes beside each stored round."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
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
from ge_api.services import analyze_stats, stored_dataset_rounds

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
    """Public rows are REST's less read-time fields, with no argument text, uncredited
    user or complete row's stored digest; incomplete rows keep REST's digest and key."""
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


async def test_rows_are_upserted_with_their_public_row_and_registered_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer upserts each round on its key with its public row, a complete round's
    registered id and no ORM re-insert, then marks the header's rows public."""
    dataset_id, board_id, round_id = uuid4(), uuid4(), uuid4()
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
    registered = MagicMock()
    registered.tuples.return_value.all.return_value = [
        (round_id, complete.config_digest, complete.round_pool, complete.round_number),
        (uuid4(), incomplete.config_digest, incomplete.round_pool, 1),
    ]
    writer = MagicMock()
    writer.execute = AsyncMock(
        side_effect=lambda statement, *rest: (
            registered if "completed_rounds" in str(statement) else MagicMock()
        )
    )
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
    header = (
        writer.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    assert header.params["public_rows"] is True
    upserts = [
        call.args
        for call in writer.execute.call_args_list
        if len(call.args) == 2
        and "ON CONFLICT" in str(call.args[0].compile(dialect=postgresql.dialect()))
    ]
    assert len(upserts) == 1
    written = {row["config_digest"]: row for row in upserts[0][1]}
    assert written[complete.config_digest]["round_id"] == round_id
    assert written[incomplete.config_digest]["round_id"] is None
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

    result = await analyze_stats._rebuild_rounds_header(_sessions, dataset_id)
    assert result.failed is False
    assert written == [dataset_id]
