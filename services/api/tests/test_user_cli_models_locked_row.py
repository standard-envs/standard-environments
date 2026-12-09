"""`user_cli_models._locked_row`, through which every writer locks a user's CLI row, and
`read_listing`, its plain read, against a fake table that answers as PostgreSQL does."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any, cast

import pytest
import sqlalchemy as sa
from selected_reads_support import passes
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql.selectable import ForUpdateArg

from ge_api.db.tables import UserCliModels
from ge_api.services.user_cli_models import _entry, _locked_row, read_listing

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
PRIMARY_KEY = UserCliModels.__table__.primary_key
KEY = tuple(column.name for column in PRIMARY_KEY.columns)
#: What an INSERT stores in the columns it leaves out: the table's server defaults.
DEFAULTS: dict[str, Any] = {"versions": {}, "requested": [], "updated_at": NOW}
USER, HARNESS = "lister", "codex"
HERE = (USER, HARNESS)
#: A codex row once a listing landed and another was asked for, as the service writes.
LISTED: dict[str, Any] = {
    "versions": {
        "0.159.2": {
            "api_key": _entry(
                models=[{"id": "gpt-6-astra"}],
                reason=None,
                reported_version="0.159.2",
                listed_at=NOW,
            )
        }
    },
    "requested": [
        {
            "kind": "oauth_subscription",
            "asked": ["51d63db1-0000-4000-8000-00000000000a"],
            "version": "0.159.2",
            "requested_at": NOW.isoformat(),
            "claimed_until": None,
            "attempts": 0,
        }
    ],
}


def _stored(
    user_id: str = USER, harness: str = HARNESS, **values: Any
) -> dict[str, Any]:
    """A committed row as the table holds it, defaults filling what *values* omit."""
    row = {**DEFAULTS, "user_id": user_id, "harness": harness, **values}
    return copy.deepcopy(row)


def _lock_mode(lock: ForUpdateArg) -> str:
    """The row lock a `FOR ...` clause takes, as PostgreSQL spells it."""
    mode = (
        ("FOR KEY SHARE" if lock.key_share else "FOR SHARE")
        if lock.read
        else ("FOR NO KEY UPDATE" if lock.key_share else "FOR UPDATE")
    )
    return (
        mode
        + (" NOWAIT" if lock.nowait else "")
        + (" SKIP LOCKED" if lock.skip_locked else "")
    )


class CliRows:
    """The `user_cli_models` table behind one session: an INSERT keeps the primary key
    unique, and a read filters by its WHERE and takes the row lock it asks for."""

    def __init__(self, stored: dict[tuple[str, ...], dict[str, Any]]) -> None:
        """Answer from *stored*, the committed rows, which other sessions may share."""
        self.stored = stored
        self.loaded: dict[tuple[str, ...], UserCliModels] = {}
        #: Each row a read locked, with the lock it took, in order.
        self.locked: list[tuple[tuple[str, ...], str]] = []
        #: The key of each row an INSERT added.
        self.inserted: list[tuple[str, ...]] = []

    @property
    def session(self) -> AsyncSession:
        """This table as the session `_locked_row` takes."""
        return cast(AsyncSession, self)

    async def execute(self, statement: Any) -> None:
        """Insert the row unless its key is taken; an ON CONFLICT target other than the
        key, or a taken key with no ON CONFLICT, fails as PostgreSQL fails it."""
        assert isinstance(statement, postgresql.Insert), statement
        assert statement.entity_description["entity"] is UserCliModels
        values = statement.compile(dialect=postgresql.dialect()).params
        key = tuple(values[column] for column in KEY)
        conflict = statement._post_values_clause
        if conflict is not None:
            assert isinstance(conflict, postgresql.dml.OnConflictDoNothing), conflict
            elements = conflict.inferred_target_elements or ()
            columns = {str(getattr(c, "name", c)) for c in elements}
            target = conflict.constraint_target
            if (target and target != PRIMARY_KEY.name) or (
                columns and columns != set(KEY)
            ):
                raise sa.exc.ProgrammingError(
                    str(statement),
                    values,
                    Exception("no unique constraint matches the ON CONFLICT target"),
                )
        if key in self.stored:
            if conflict is None:
                raise sa.exc.IntegrityError(
                    str(statement), values, Exception("duplicate key value")
                )
            return
        self.stored[key] = copy.deepcopy({**DEFAULTS, **values})
        self.inserted.append(key)

    async def scalar(self, statement: Any) -> UserCliModels | None:
        """The first row the WHERE keeps, each kept row locked as asked, read as fresh
        copies; an object already loaded is reread only under `populate_existing`."""
        assert isinstance(statement, sa.Select), statement
        assert [c["entity"] for c in statement.column_descriptions] == [UserCliModels]
        found = [
            key
            for key, values in self.stored.items()
            if passes(UserCliModels(**values), statement)
        ]
        if statement._for_update_arg is not None:
            mode = _lock_mode(statement._for_update_arg)
            self.locked.extend((key, mode) for key in found)
        if not found:
            return None
        key = found[0]
        read = copy.deepcopy(self.stored[key])
        if key not in self.loaded:
            self.loaded[key] = UserCliModels(**read)
        elif statement.get_execution_options().get("populate_existing"):
            for column, value in read.items():
                set_committed_value(self.loaded[key], column, value)
        return self.loaded[key]


async def test_create_inserts_an_empty_row_and_returns_it_locked() -> None:
    """A user's first write to a CLI starts from an empty row it holds `FOR UPDATE`."""
    rows = CliRows({})
    row = await _locked_row(rows.session, user_id=USER, harness=HARNESS, create=True)
    assert rows.inserted == [HERE]
    assert rows.stored == {HERE: _stored()}
    assert row is not None
    assert (row.user_id, row.harness, row.versions, row.requested) == (
        USER,
        HARNESS,
        {},
        [],
    )
    assert rows.locked == [(HERE, "FOR UPDATE")]


@pytest.mark.parametrize("create", [True, False])
async def test_an_existing_row_comes_back_locked_and_unchanged(create: bool) -> None:
    """With or without `create`, a row already there is the one held, as stored."""
    rows = CliRows({HERE: _stored(**LISTED)})
    row = await _locked_row(rows.session, user_id=USER, harness=HARNESS, create=create)
    assert rows.inserted == []
    assert rows.stored == {HERE: _stored(**LISTED)}
    assert row is not None
    assert (row.versions, row.requested) == (LISTED["versions"], LISTED["requested"])
    assert rows.locked == [(HERE, "FOR UPDATE")]


async def test_two_first_writers_share_one_row() -> None:
    """A second first writer finds the first one's row instead of failing its INSERT."""
    stored: dict[tuple[str, ...], dict[str, Any]] = {}
    first, second = CliRows(stored), CliRows(stored)
    await _locked_row(first.session, user_id=USER, harness=HARNESS, create=True)
    row = await _locked_row(second.session, user_id=USER, harness=HARNESS, create=True)
    assert (first.inserted, second.inserted) == ([HERE], [])
    assert list(stored) == [HERE]
    assert row is not None and (row.user_id, row.harness) == HERE
    assert second.locked == [(HERE, "FOR UPDATE")]


async def test_without_create_a_missing_row_is_none_and_nothing_is_written() -> None:
    """A reader that may not create finds no row and writes and locks nothing."""
    rows = CliRows({})
    row = await _locked_row(rows.session, user_id=USER, harness=HARNESS, create=False)
    assert row is None
    assert (rows.stored, rows.inserted, rows.locked) == ({}, [], [])


async def test_only_the_users_row_for_the_harness_is_held() -> None:
    """The user's other CLI and another user's same CLI, stored first, stay unread."""
    rows = CliRows(
        {
            (USER, "claude-code"): _stored(harness="claude-code", **LISTED),
            ("other", HARNESS): _stored(user_id="other", **LISTED),
            HERE: _stored(),
        }
    )
    row = await _locked_row(rows.session, user_id=USER, harness=HARNESS, create=True)
    assert row is not None and (row.user_id, row.harness) == HERE
    assert rows.inserted == []
    assert rows.locked == [(HERE, "FOR UPDATE")]


async def test_a_row_the_session_already_holds_is_read_again() -> None:
    """Another transaction's commit since the session last read the row reaches it."""
    rows = CliRows({HERE: _stored()})
    held = await _locked_row(rows.session, user_id=USER, harness=HARNESS, create=False)
    rows.stored[HERE] = _stored(**LISTED)
    row = await _locked_row(rows.session, user_id=USER, harness=HARNESS, create=False)
    assert row is held is not None
    assert (row.versions, row.requested) == (LISTED["versions"], LISTED["requested"])


async def test_a_plain_read_returns_the_users_row_for_the_harness_unlocked() -> None:
    """The user's other CLI and another user's same CLI, stored first, stay unread."""
    rows = CliRows(
        {
            (USER, "claude-code"): _stored(harness="claude-code", **LISTED),
            ("other", HARNESS): _stored(user_id="other", **LISTED),
            HERE: _stored(),
        }
    )
    row = await read_listing(rows.session, user_id=USER, harness=HARNESS)
    assert row is not None and (row.user_id, row.harness) == HERE
    assert (row.versions, row.requested) == ({}, [])
    assert (rows.locked, rows.inserted) == ([], [])


async def test_a_plain_read_of_a_missing_row_is_none_and_writes_nothing() -> None:
    """A reader finds no row for a CLI never listed, and creates and locks none."""
    rows = CliRows({("other", HARNESS): _stored(user_id="other")})
    assert await read_listing(rows.session, user_id=USER, harness=HARNESS) is None
    assert (rows.inserted, rows.locked) == ([], [])


async def test_a_plain_read_of_a_row_the_session_holds_reads_it_again() -> None:
    """Another transaction's commit since the session last read the row reaches it."""
    rows = CliRows({HERE: _stored()})
    held = await read_listing(rows.session, user_id=USER, harness=HARNESS)
    rows.stored[HERE] = _stored(**LISTED)
    row = await read_listing(rows.session, user_id=USER, harness=HARNESS)
    assert row is not None and row is held
    assert (row.versions, row.requested) == (LISTED["versions"], LISTED["requested"])
