"""The Library's stored word sets: what one holds, which builds rewrite it, and the REST
rule that reads it, all against mocked sessions."""

from __future__ import annotations

from collections.abc import AsyncIterator
from itertools import pairwise
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import visitors

from ge_api.db.tables import Task
from ge_api.services import catalog_search_build, dataset_filters
from ge_api.services.catalog_search_build import (
    member_texts,
    read_word_sets,
    task_rows,
    write_word_sets,
)
from ge_api.services.dataset_filters import PublicationFilters, publication_conditions
from ge_api.services.publication_search import CHUNK_BYTES, chunks, matches, word_set


class _Result:
    """One awaited `execute` result: rows for `.all()` and `.tuples().all()`."""

    def __init__(self, rows: list[Any]) -> None:
        """Hold *rows*."""
        self.rows = rows

    def all(self) -> list[Any]:
        """Every row."""
        return self.rows

    def tuples(self) -> _Result:
        """The same rows, as SQLAlchemy's tuple view returns them."""
        return self

    def scalars(self) -> list[Any]:
        """The rows as single values."""
        return self.rows


class _Stream:
    """Member rows in database order, fetched in partitions."""

    def __init__(self, rows: list[Any]) -> None:
        """Hold *rows* for the member stream."""
        self.rows = rows

    async def partitions(self, size: int) -> AsyncIterator[list[Any]]:
        """Fetch member rows in groups of *size*."""
        for start in range(0, len(self.rows), size):
            yield self.rows[start : start + size]


class _Session:
    """Return queued results and record the executed and streamed statements."""

    def __init__(
        self, answers: list[list[Any]], members: list[Any] | None = None
    ) -> None:
        """Queue *answers* in call order and hold the streamed *members*."""
        self.answers = answers
        self.members = members or []
        self.statements: list[tuple[Any, Any]] = []
        self.streams: list[Any] = []

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        """Record *statement* and answer with the next rows."""
        self.statements.append((statement, params))
        return _Result(self.answers.pop(0) if self.answers else [])

    async def stream(self, statement: Any) -> _Stream:
        """Record *statement* and return the member stream."""
        self.streams.append(statement)
        return _Stream(self.members)


def _member(**text: Any) -> SimpleNamespace:
    """One `member_texts` row, empty apart from *text*."""
    fields = dict.fromkeys(("name", "title", "summary", "domain", "category"))
    return SimpleNamespace(
        **{**fields, "tags": [], "search_text": None, "assigned": None, **text}
    )


def _sql(statement: Any) -> str:
    """*statement* as Postgres SQL."""
    return str(statement.compile(dialect=postgresql.dialect()))


def test_chunks_hold_whole_tokens_in_order_within_the_size() -> None:
    """Ordinary tokens retain their order and fit the original packing size."""
    tokens = [f"word{n:04d}é" for n in range(200)]
    stored = chunks(tokens)
    assert [token for chunk in stored for token in chunk.split(" ")] == tokens
    assert all(len(chunk.encode()) <= CHUNK_BYTES for chunk in stored)
    assert len(stored) > 1


@pytest.mark.parametrize(
    "token",
    [
        "long" + "".join(f"{index:03x}" for index in range(110)),
        "long" + "".join(chr(0x1F300 + index) for index in range(304)),
    ],
    ids=["ascii", "four-byte-unicode"],
)
def test_chunks_bound_long_tokens_and_keep_matches_across_windows(token: str) -> None:
    """Every Library-size substring survives, including at a window boundary."""
    stored = chunks(["before", token, "zulu"])
    windows = stored[1:-1]
    assert stored[0] == "before"
    assert stored[-1] == "zulu"
    assert all(len(window) <= 200 and len(window.encode()) <= 800 for window in windows)
    assert len(windows) > 1
    assert all(left[-99:] == right[:99] for left, right in pairwise(windows))
    for start in range(len(token) - 99):
        assert matches(stored, token[start : start + 100]), start


@pytest.mark.parametrize("size", [65, 200])
def test_chunks_keep_an_oversized_token_that_fits_one_window(size: int) -> None:
    """An oversized multibyte token that fits one window is stored once."""
    token = "😀" * size
    assert chunks(["before", token, "zulu"]) == ["before", token, "zulu"]


def test_member_texts_reads_only_columns_the_index_triggers_announce() -> None:
    """The word-set read reads no task column `task_rows` does not, so the same
    `catalog_search_changed` triggers keep it current."""

    def read(statement: sa.Select[Any]) -> set[str]:
        """The task columns *statement* reads."""
        return {
            element.name
            for element in visitors.iterate(statement)
            if isinstance(element, sa.Column) and element.table is Task.__table__
        }

    assert read(member_texts()) <= read(task_rows())


def test_member_texts_joins_taxonomy_assignments_grouped_by_task() -> None:
    """Read a task's assignments as one grouped row, keeping members with none."""
    assignment_joins = [
        join
        for source in member_texts().get_final_froms()
        for join in visitors.iterate(source)
        if isinstance(join, sa.Join) and "assigned" in join.right.c
    ]
    (join,) = assignment_joins
    assert join.isouter
    assert set(join.right.c.keys()) == {"task_id", "assigned"}


async def test_word_sets_stream_members_once_and_group_across_partitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep each benchmark's own members across fetches and index empty publications."""
    monkeypatch.setattr(catalog_search_build, "_BATCH_ROWS", 2)
    leading, first, between, last, trailing = (UUID(int=n) for n in range(1, 6))
    names = {
        leading: "leading",
        first: "first",
        between: "between",
        last: "last",
        trailing: "trailing",
    }
    publications = [
        SimpleNamespace(dataset_id=key, name=name, org=None, description=None)
        for key, name in names.items()
    ]
    members = [
        _member(dataset_id=first, title="python"),
        _member(dataset_id=first, title="docker"),
        _member(dataset_id=first, title="postgres"),
        _member(dataset_id=last, title="rust"),
    ]
    session = _Session([[], publications], members)

    current, changed = await read_word_sets(session)  # type: ignore[arg-type]

    assert len(session.statements) == 2
    assert len(session.streams) == 1
    assert current == set(names)
    assert {key: stored for key, (_, stored) in changed.items()} == {
        leading: ["leading"],
        first: ["docker first postgres python"],
        between: ["between"],
        last: ["last rust"],
        trailing: ["trailing"],
    }


async def test_a_word_set_holds_task_text_mcp_names_and_benchmark_text() -> None:
    """MCP server names and the benchmark's own text match; metadata line names do not,
    and a build rewrites only the sets whose words changed."""
    kept, edited = UUID(int=1), UUID(int=2)
    publications = [
        SimpleNamespace(dataset_id=kept, name="acme/web", org="Acme", description=None),
        SimpleNamespace(
            dataset_id=edited, name="gair/agency", org="GAIR", description="Clinic"
        ),
    ]
    members = [
        _member(dataset_id=kept, title="Scrape"),
        _member(
            dataset_id=edited,
            title="Book a flight",
            tags=["travel"],
            search_text='mcp_servers: ["github", "playwright-mcp"]\nsoftware: chrome',
        ),
    ]
    first = _Session([[], publications], members)
    current, changed = await read_word_sets(first)  # type: ignore[arg-type]
    assert current == {kept, edited}
    stored = changed[edited][1]
    for q in ("playwright", "github", "chrome", "flight travel", "gair clinic"):
        assert matches(stored, q), q
    assert not matches(stored, "mcp_servers")
    assert not matches(stored, "software")

    earlier = [(kept, changed[kept][0]), (edited, changed[edited][0])]
    members[1].title = "Book a train"
    again = _Session([earlier, publications], members)
    _, rewritten = await read_word_sets(again)  # type: ignore[arg-type]
    assert set(rewritten) == {edited}
    assert matches(rewritten[edited][1], "train")


async def test_a_benchmark_matches_words_its_different_tasks_hold() -> None:
    """Matching is per benchmark (R-469U): one task's "python" and another's "docker"
    match "python docker", which the per-task index never matches."""
    suite = uuid4()
    publications = [
        SimpleNamespace(
            dataset_id=suite, name="acme/suite", org="Acme", description=None
        )
    ]
    members = [
        _member(dataset_id=suite, title="Write a python script"),
        _member(dataset_id=suite, tags=["docker"]),
    ]
    _, changed = await read_word_sets(_Session([[], publications], members))  # type: ignore[arg-type]
    stored = changed[suite][1]
    assert matches(stored, "python docker")
    assert not matches(stored, "python kubernetes")


async def test_a_write_replaces_changed_chunks_and_drops_sets_no_longer_current() -> (
    None
):
    """One delete for sets gone from the catalog, then each changed set's chunks are
    replaced and numbered in order."""
    current, edited = {uuid4()}, uuid4()
    session = _Session([[], [edited]])
    await write_word_sets(session, current, {edited: ("d1", ["a b", "c"])})  # type: ignore[arg-type]
    sql = [_sql(statement) for statement, _ in session.statements]
    assert sql[0].startswith("DELETE FROM benchmark_search_documents")
    assert "NOT IN" in sql[0]
    assert "ON CONFLICT (dataset_id) DO UPDATE" in sql[2]
    assert sql[3].startswith("DELETE FROM benchmark_search_chunks")
    assert sql[4].startswith("INSERT INTO benchmark_search_chunks")
    assert session.statements[4][1] == [
        {"dataset_id": edited, "chunk": 0, "words": "a b"},
        {"dataset_id": edited, "chunk": 1, "words": "c"},
    ]


async def test_a_write_skips_a_set_whose_publication_was_deleted_after_the_read() -> (
    None
):
    """The publications still there are locked against deletion and only their sets are
    written, so a deletion since the snapshot cannot fail the announce on the key."""
    kept, gone = uuid4(), uuid4()
    session = _Session([[], [kept]])
    changed = {kept: ("d1", ["a"]), gone: ("d2", ["b"])}
    await write_word_sets(session, {kept, gone}, changed)  # type: ignore[arg-type]
    assert "FOR KEY SHARE" in _sql(session.statements[1][0])
    named = [
        values
        for statement, params in session.statements[2:]
        for values in [statement.compile().params, *(params or [])]
    ]
    assert any(kept in values.values() for values in named)
    assert not any(gone in values.values() for values in named)


def test_storage_separator_splits_library_words_for_indexing_and_rest() -> None:
    """A NUL separates words for indexing, matching, and REST filtering."""
    query = "Play%wright\x00mcp"
    stored = chunks(word_set(["MCP\x00Play%wright"]))
    assert stored == ["mcp play%wright"]
    assert matches(stored, query)
    assert not matches(stored, "\x00")
    long_token = "x" * (CHUNK_BYTES + 1)
    assert word_set([f"MCP\x00{long_token}"]) == ["mcp", long_token]

    conditions = publication_conditions(None, PublicationFilters(q=query))
    params = sa.and_(*conditions).compile(dialect=postgresql.dialect()).params
    assert {"play/%wright", "mcp"} <= set(params.values())


def test_the_library_search_reads_stored_word_sets_and_task_search_does_not() -> None:
    """A keyword without `search_tasks` matches metadata or a stored chunk per word,
    taken literally; the builder's `search_tasks` path keeps Tantivy."""
    page = sa.and_(
        *publication_conditions(None, PublicationFilters(q="Play%wright mcp"))
    )
    compiled = page.compile(dialect=postgresql.dialect())
    assert str(compiled).count("FROM benchmark_search_chunks") == 2
    assert "benchmark_search_chunks.words LIKE" in str(compiled)
    assert {"play/%wright", "mcp"} <= {
        value for value in compiled.params.values() if isinstance(value, str)
    }

    tasks = PublicationFilters(q="mcp", search_tasks=True, text_counts={})
    assert "benchmark_search_chunks" not in _sql(
        sa.and_(*publication_conditions(None, tasks))
    )


async def test_a_separator_only_keyword_starts_no_task_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NUL and U+0085 hold no word, so neither index lookup runs and no keyword
    predicate or task filter applies, though `search_tasks` is set."""
    lookups: list[Any] = []

    async def lookup(query: Any) -> dict[UUID, int]:
        """Record an index lookup that should not happen."""
        lookups.append(query)
        return {}

    monkeypatch.setattr(dataset_filters, "dataset_counts", lookup)
    monkeypatch.setattr(dataset_filters, "matching_task_ids", lookup)
    filters = PublicationFilters("\x00\x85", search_tasks=True)
    assert not filters.filters_tasks
    assert (await dataset_filters.with_text_counts(filters)).text_counts is None
    assert (await dataset_filters.with_text_task_ids(filters)).text_task_ids is None
    assert lookups == []
    listed = _sql(sa.and_(*publication_conditions(None, filters)))
    assert "LIKE" not in listed
    assert "benchmark_search_chunks" not in listed


@pytest.mark.parametrize(
    ("query", "literal"),
    [
        ("꟎", "꟎"),
        ("꟏", "꟏"),
        ("ΟΔΟΣ", "οδος"),
        ("ΑΣͅ", "αςͅ"),
        ("ΑΣͅΒ", "ασͅβ"),
        ("Σ", "σ"),
        ("İ", "i̇"),
        ("%_\\", "/%/_\\"),
    ],
    ids=[
        "a7ce",
        "a7cf",
        "final-sigma",
        "sigma-ignorable",
        "sigma-medial",
        "sigma-alone",
        "dotted-i",
        "literal",
    ],
)
def test_metadata_matches_the_pinned_lowercase_literally(
    query: str, literal: str
) -> None:
    """Each word binds Python's lowercase as one escaped literal, matched exactly in
    the stored metadata lowercase and the word sets, with no database lower."""
    for filters in (
        PublicationFilters(q=query),
        PublicationFilters(q=query, search_tasks=True, text_counts={}),
    ):
        compiled = sa.and_(*publication_conditions(None, filters)).compile(
            dialect=postgresql.dialect()
        )
        sql = str(compiled)
        assert "datasets.search_text LIKE" in sql
        assert "lower(" not in sql
        assert "ILIKE" not in sql
        assert {v for v in compiled.params.values() if isinstance(v, str)} == {literal}
