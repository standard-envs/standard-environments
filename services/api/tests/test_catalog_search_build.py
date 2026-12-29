"""One catalog snapshot becomes one index version: what goes in and how it is stored."""

from __future__ import annotations

import importlib.util
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
import sqlglot
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import visitors
from sqlglot import exp

from ge_api.db.tables import CatalogSearchChange, Task
from ge_api.services import catalog_search_build
from ge_api.services.catalog_search_build import (
    build_owed,
    current_publications,
    index_builder,
    member_texts,
    publish_catalog_index,
    task_rows,
)
from ge_api.services.task_catalog_search import (
    CatalogFilters,
    search_catalog,
)


async def _names(session, filters: CatalogFilters) -> set[str]:
    """The task names a search returns."""
    page = await search_catalog(session, filters, seed="s", limit=100, offset=0)
    return {row.task.name for row in page.rows}


_VERSIONS = Path(__file__).parents[1] / "migrations/versions"


def _recorded(path: Path) -> Any:
    """The migration at *path* with its Alembic calls recorded, not run."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    setattr(module, "op", MagicMock())  # noqa: B010
    return module


def _triggers() -> dict[tuple[str, str], exp.TriggerProperties]:
    """Each catalog notice trigger by table and name, as every migration leaves it; a
    statement on one that is not a plain `op.execute` CREATE or DROP fails."""
    left: dict[tuple[str, str], exp.TriggerProperties] = {}
    for path in sorted(_VERSIONS.glob("*.py")):
        if "catalog_search" not in path.read_text():
            continue
        migration = _recorded(path)
        migration.upgrade()
        for name, args, _ in migration.op.mock_calls:
            sql = " ".join(str(arg) for arg in args)
            if "catalog_search" not in sql or "trigger" not in sql.lower():
                continue
            assert name == "execute", (path.name, name, sql)
            for statement in sqlglot.parse(sql, read="postgres"):
                if isinstance(statement, exp.Command) and statement.this == "CREATE":
                    # sqlglot leaves a PL/pgSQL function unparsed; all else must parse.
                    words = statement.expression.upper().split()
                    if "FUNCTION" in (words[0], words[2]):
                        continue
                assert isinstance(statement, exp.Create | exp.Drop), (path.name, sql)
                assert statement.args["kind"] == "TRIGGER", (path.name, sql)
                if isinstance(statement, exp.Drop):
                    [dropped] = statement.args["tables"]
                    del left[statement.args["cluster"].this.name, dropped.name]
                    continue
                [made] = statement.find_all(exp.TriggerProperties)
                runs = made.args["execute"].this.name
                assert runs.startswith("notify_catalog_search"), (path.name, sql)
                left[made.args["table"].name, statement.this.name] = made
    return left


def test_every_column_the_index_reads_notifies() -> None:
    """No start rebuilds a missed change, so each update trigger names every column read
    from its table, for a public task and for a published member."""
    read: dict[str, set[str]] = {}
    for query in (task_rows(), member_texts(), current_publications()):
        for element in visitors.iterate(query):
            if isinstance(element, sa.Column) and isinstance(element.table, sa.Table):
                key = element.name in element.table.primary_key.columns
                read.setdefault(element.table.name, set()).update(
                    () if key else {element.name}
                )
    # In D1 the mark mirrors its origin, whose retained trigger still announces it.
    read["tasks"].remove("generated_origin")
    triggers = _triggers()
    assert "skill2env_task_origins" in {table for table, _ in triggers}
    for table, columns in read.items():
        events = [
            event
            for (name, _), trigger in triggers.items()
            if name == table
            for event in trigger.args["events"]
        ]
        assert {event.name for event in events} == {
            "INSERT",
            "UPDATE",
            "DELETE",
            "TRUNCATE",
        }, table
        updates = [event for event in events if event.name == "UPDATE"]
        # Public tasks and published members each have their own `tasks` trigger.
        assert len(updates) == (2 if table == "tasks" else 1), table
        for update in updates:
            named = {column.name for column in update.args.get("columns") or ()}
            assert not named or columns <= named, (table, columns - named)


def _functions(migration: Any) -> dict[str, str]:
    """Each trigger function the recorded calls replaced, by name."""
    ran = [call.args[0] for call in migration.op.execute.call_args_list]
    return {
        sql.split("FUNCTION ")[1].split("(")[0]: " ".join(sql.split())
        for sql in ran
        if "CREATE OR REPLACE FUNCTION" in sql
    }


def test_each_notice_leaves_a_mark_under_the_same_condition() -> None:
    """A change whose notice nobody hears is still owed, and nothing else is."""
    migration = _recorded(_VERSIONS / "20261229_catalog_search_changes.py")
    migration.upgrade()
    marked = _functions(migration)
    migration.op.reset_mock()
    migration.downgrade()
    plain = _functions(migration)
    mark = (
        "INSERT INTO catalog_search_changes (txid) VALUES (pg_current_xact_id())"
        " ON CONFLICT DO NOTHING; "
    )
    notice = "PERFORM pg_notify('catalog_search_changed', '');"
    assert set(marked) == {
        "notify_catalog_search_changed",
        "notify_catalog_search_row_changed",
        "notify_catalog_search_member_changed",
    }
    assert plain == {
        name: sql.replace(mark + notice, notice) for name, sql in marked.items()
    }
    assert all(sql.count(mark + notice) == 1 for sql in marked.values())


class _Owing:
    """A sessionmaker and session answering what is stored about builds."""

    def __init__(self, marked: bool, builder: str | None) -> None:
        """*marked* says a change is owed; *builder* made the newest version."""
        self.marked = marked
        self.builder = builder

    def __call__(self) -> _Owing:
        """Open a session."""
        return self

    async def __aenter__(self) -> _Owing:
        """Enter the session."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Leave the session."""

    async def scalar(self, statement: sa.Select) -> object:
        """Answer the mark read or the newest version's builder."""
        sql = str(statement.compile(dialect=postgresql.dialect()))
        if "catalog_search_changes" in sql:
            return self.marked
        assert "ORDER BY catalog_search_indexes.built_at DESC" in sql
        return self.builder


@pytest.mark.parametrize(
    ("marked", "builder", "owed"),
    [
        (False, "this code", False),
        (True, "this code", True),
        # No version stored and a version from before the column both read as None.
        (False, None, True),
        (False, "other code", True),
    ],
)
async def test_a_build_is_owed_for_a_mark_or_another_builder(
    monkeypatch: pytest.MonkeyPatch, marked: bool, builder: str | None, owed: bool
) -> None:
    """A start asks for a change, a first version or a version other code built."""
    monkeypatch.setattr(catalog_search_build, "index_builder", lambda: "this code")
    assert await build_owed(_Owing(marked, builder)) is owed  # type: ignore[arg-type]


def test_the_builder_changes_with_what_decides_the_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release that indexes the same rows differently must rebuild them."""
    same = index_builder()
    assert index_builder() == same
    registry = catalog_search_build.TAXONOMY_REGISTRY
    first, *others = registry.terms
    renamed = replace(registry, terms=(replace(first, label="Renamed"), *others))
    found = {same}
    for name, value in (
        ("TAXONOMY_REGISTRY", replace(registry, version="next")),
        ("TAXONOMY_REGISTRY", renamed),
        ("COMMUNITY_SUFFIX", " (Shared)"),
        ("task_rows", lambda: task_rows().where(Task.superseded_by_task_id.is_(None))),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(catalog_search_build, name, value)
            found.add(index_builder())
    assert len(found) == 5


class _Storage:
    """Stands in for the CAS, keeping digests and which were deleted."""

    def __init__(self, *, same_digest: bool = False) -> None:
        """Nothing stored yet; *same_digest* stands for byte-identical folders."""
        self.stored = 0
        self.deleted: list[str] = []
        self.same_digest = same_digest

    async def put_dir(self, source: Path):
        """Name each stored folder; the folder must be complete."""
        assert (source / "datasets.json").is_file()
        self.stored += 1
        number = 1 if self.same_digest else self.stored
        return type("Stored", (), {"digest": f"sha256:{number}"})()

    async def delete(self, digest: str) -> bool:
        """Record the deletion."""
        self.deleted.append(digest)
        return True


class _Publishing:
    """A sessionmaker and session that keeps statements and returns *stale* rows."""

    def __init__(self, stale: list[str], marks: tuple[int, ...] = ()) -> None:
        """No statement run yet; the build's snapshot sees *marks*."""
        self.stale = stale
        self.marks = marks
        self.statements: list[object] = []

    def __call__(self) -> _Publishing:
        """Every session is this one."""
        return self

    def begin(self) -> _Publishing:
        """The transaction is a no-op."""
        return self

    async def __aenter__(self) -> _Publishing:
        """Enter a session or its transaction."""
        return self

    async def __aexit__(self, *error: object) -> None:
        """Leave it, letting an error through."""

    async def execute(self, statement: object) -> None:
        """Keep the statement."""
        self.statements.append(statement)

    async def scalars(self, statement: sa.Select) -> list:
        """The snapshot's marks, or the digests past the versions kept."""
        if str(statement.get_final_froms()[0]) == CatalogSearchChange.__tablename__:
            # A mark that commits after the snapshot is not among these.
            marks, self.marks = list(self.marks), (*self.marks, 99)
            return marks
        return self.stale


@pytest.fixture
def no_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Publish without reading a catalog or writing word sets."""

    async def read_catalog(_session: object, target: Path) -> int:
        """Write the one file the storage fake looks for."""
        target.mkdir()
        (target / "datasets.json").write_text("[]")
        return 1

    monkeypatch.setattr(catalog_search_build, "read_catalog_into", read_catalog)
    read_words = AsyncMock(return_value=(set(), {}))
    monkeypatch.setattr(catalog_search_build, "read_word_sets", read_words)
    monkeypatch.setattr(catalog_search_build, "write_word_sets", AsyncMock())


@pytest.mark.usefixtures("no_catalog")
async def test_publishing_drops_old_rows_and_leaves_their_files(tmp_path: Path) -> None:
    """A replaced version loses its row; its file stays in the store."""
    session, storage = _Publishing(["sha256:old"]), _Storage()

    await publish_catalog_index(session, storage, tmp_path)  # type: ignore[arg-type]

    dropped = [
        item
        for item in session.statements
        if isinstance(item, sa.Delete) and str(item.table) == "catalog_search_indexes"
    ]
    assert [item.compile().params for item in dropped] == [{"digest_1": ["sha256:old"]}]
    assert storage.deleted == []


@pytest.mark.usefixtures("no_catalog")
async def test_publishing_clears_only_the_marks_its_snapshot_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A change committed during a build stays owed; the version names its builder."""
    monkeypatch.setattr(catalog_search_build, "index_builder", lambda: "this code")
    session = _Publishing([], marks=(7, 8))

    await publish_catalog_index(session, _Storage(), tmp_path)  # type: ignore[arg-type]

    [cleared] = [
        item
        for item in session.statements
        if isinstance(item, sa.Delete) and str(item.table) == "catalog_search_changes"
    ]
    assert list(cleared.compile().params.values()) == [[7, 8]]
    [stored] = [item for item in session.statements if isinstance(item, sa.Insert)]
    params = stored.compile(dialect=postgresql.dialect()).params
    # Once for a new row and once for an empty catalog's repeated digest.
    assert [value for value in params.values() if value == "this code"] == (
        ["this code"] * 2
    )
