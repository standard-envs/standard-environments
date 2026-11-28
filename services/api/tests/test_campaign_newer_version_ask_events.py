"""Each table the migration registers asks the groups that store the banner's list on
every event it declares, and the next pass stores what the write changed."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_group_summary_support import _asked
from run_groups_api_support import USER
from sqlalchemy.orm import class_mapper
from test_campaign_newer_versions_stored import FIELD, _failed_with_a_fix, _summary
from test_campaigns_custom_api import _push_fix

from ge_api.db.tables import CampaignTask, CustomBenchmarkTask, RunGroup, Task

MIGRATION = Path(__file__).parents[1] / "migrations" / "versions"
EVENTS = ("INSERT", "DELETE", "UPDATE")


def _registry() -> dict[str, tuple]:
    """The migration's `ASK_TABLES` rows by table, read from the migration itself."""
    path = MIGRATION / "20261114_campaign_newer_version_asks.py"
    spec = importlib.util.spec_from_file_location("campaign_newer_version_asks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {row[0]: row for row in module.ASK_TABLES}


REGISTRY = _registry()
MODELS = {model.__tablename__: model for model in (CampaignTask, CustomBenchmarkTask)}


class _World(NamedTuple):
    """A group storing two newer versions, and the keys of the rows that name them."""

    group_id: UUID
    scope: dict[str, UUID]
    first: UUID
    second: UUID
    older: tuple[UUID, str]


async def _world(client, session, fake_catalogs, tmp_path) -> _World:
    """A Community campaign group whose first two tasks failed and were both fixed, its
    list stored as `[first, second]` and every ask answered."""
    started, group_id, _run, tasks, first = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    second = await _push_fix(client, session, tmp_path, tasks[1])
    group = await session.get(RunGroup, group_id)
    older = await session.get(Task, tasks[1])
    assert group is not None and older is not None
    assert (await _summary(session, group_id))[FIELD] == [str(first), str(second)]
    scope = {
        "campaign_id": UUID(started["campaign_id"]),
        "benchmark_id": group.custom_benchmark_id,
        "task_id": second,
    }
    return _World(group_id, scope, first, second, (older.task_id, older.digest))


def _update(table: str, world: _World) -> dict:
    """The values an update of the row naming `second` writes in *table*: the tile is
    claimed, the member moves back to the version that failed."""
    if table == "campaign_tasks":
        return {
            "state": "claimed",
            "contributor_user_id": USER,
            "claimed_at": sa.func.now(),
        }
    return {"task_id": world.older[0], "task_digest": world.older[1]}


def test_every_registered_table_has_a_model_here() -> None:
    """A table added to `ASK_TABLES` needs its cases below before the suite passes."""
    assert set(REGISTRY) == set(MODELS)


@pytest.mark.parametrize("table", REGISTRY)
async def test_a_registered_table_asks_on_exactly_the_events_driven_here(
    session, table
) -> None:
    """The migration's asks on *table* are the insert, delete and update asks tested."""
    declared = await session.scalars(
        sa.text(
            "SELECT event_manipulation FROM information_schema.triggers"
            " WHERE event_object_table = :table AND trigger_name LIKE 'run_group_ask_%'"
        ).bindparams(table=table)
    )

    assert set(declared) == set(EVENTS)


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("table", REGISTRY)
async def test_a_write_asks_the_group_once_and_the_next_pass_stores_it(
    client, session, users, fake_catalogs, tmp_path, table, event
) -> None:
    """After a group stores its list, one insert, delete or update of the row naming its
    second newer version asks it once, and the drained list shows the write."""
    world = await _world(client, session, fake_catalogs, tmp_path)
    model = MODELS[table]
    where = [getattr(model, name) == world.scope[name] for name in REGISTRY[table][4]]
    row = await session.scalar(sa.select(model).where(*where))
    assert row is not None
    columns = {c.key: getattr(row, c.key) for c in class_mapper(model).column_attrs}
    expected = [str(world.first)]

    if event == "INSERT":
        await session.execute(sa.delete(model).where(*where))
        assert (await _summary(session, world.group_id))[FIELD] == expected
        await session.execute(sa.insert(model).values(**columns))
        expected = [str(world.first), str(world.second)]
    elif event == "DELETE":
        await session.execute(sa.delete(model).where(*where))
    else:
        await session.execute(
            sa.update(model).where(*where).values(**_update(table, world))
        )

    assert await _asked(session, world.group_id) == 1
    assert (await _summary(session, world.group_id))[FIELD] == expected
