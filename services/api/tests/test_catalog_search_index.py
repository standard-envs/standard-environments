"""The catalog search index: what a word finds, what each path reads, and how results
are counted and ordered, on a real Tantivy index."""

from __future__ import annotations

import string
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import tantivy

from ge_api.services.catalog_search import (
    BENCH,
    BODY,
    META,
    NAMES,
    CatalogIndex,
    CatalogIndexWriter,
    CatalogQuery,
    SearchScope,
    split_words,
)

_ALL = SearchScope.BUILDER_BENCHMARKS
_DATASETS = [(uuid4(), "a-bench"), (uuid4(), "b-bench"), (uuid4(), "c-bench")]


@dataclass
class _Task:
    """One document as the builder writes it."""

    names: str = ""
    body: str = ""
    meta: str = ""
    bench: str = ""
    facets: tuple[str, ...] = ()
    cpus: float | None = None
    datasets: tuple[int, ...] = (0,)
    task_id: UUID = field(default_factory=uuid4)


def _build(path: Path, tasks: list[_Task]) -> CatalogIndex:
    """Write *tasks* and open the result, as a replica does."""
    writer = CatalogIndexWriter(path / "version", _DATASETS, ["max_cpus"])
    for task in tasks:
        writer.add(
            task.task_id,
            {NAMES: task.names, BODY: task.body, META: task.meta, BENCH: task.bench},
            task.facets,
            {"max_cpus": task.cpus},
            task.datasets,
        )
    writer.close()
    return CatalogIndex(path / "version", "digest")


def _found(index: CatalogIndex, q: str, scope=_ALL, **query) -> set[UUID]:
    """The tasks a search for *q* finds."""
    return set(index.task_ids(CatalogQuery(split_words(q), scope, **query)))


def test_words_match_far_apart_and_in_any_order(tmp_path: Path) -> None:
    """Covers AE1: today's single phrase would miss this task."""
    task = _Task(body="data about nothing else at all and then some analysis")
    index = _build(tmp_path, [task, _Task(body="only data here")])
    assert _found(index, "analysis data") == {task.task_id}


def test_a_word_matches_inside_a_longer_word_in_any_case(tmp_path: Path) -> None:
    """`biolog` finds `Biology`, and a substring needs no word boundary."""
    task = _Task(body="Molecular Biology")
    index = _build(tmp_path, [task, _Task(body="chemistry")])
    assert _found(index, "biolog") == {task.task_id}
    assert _found(index, "OLECUL") == {task.task_id}


@pytest.mark.parametrize(
    "q",
    ["c++", ".net", "node.js", "&", "Tool & API Use", "a/b", "#", "--flag", "50%"],
)
def test_punctuation_equals_a_full_scan(tmp_path: Path, q: str) -> None:
    """Covers AE2: splitting only on whitespace makes these match what a scan does."""
    texts = [
        "I write C++ daily",
        "asp.net and .NET core",
        "node.js service",
        "Tool & API Use",
        "a/b testing with #tags --flag at 50%",
        "plain words with net and node and js and c",
    ]
    tasks = [_Task(body=text) for text in texts]
    index = _build(tmp_path, tasks)
    expected = {
        task.task_id
        for task in tasks
        if all(word in task.body.lower() for word in q.lower().split())
    }
    assert expected
    assert _found(index, q) == expected


@pytest.mark.parametrize("character", list(string.punctuation))
def test_every_punctuation_character_is_a_searchable_word(
    tmp_path: Path, character: str
) -> None:
    """No character of a query reaches the regex engine unescaped."""
    task = _Task(body=f"holds x{character}y inside")
    index = _build(tmp_path, [task, _Task(body="nothing")])
    assert _found(index, f"x{character}y") == {task.task_id}


@pytest.mark.parametrize("letter", ["x", "é", "🧪"])
def test_a_word_too_long_for_one_regex_is_still_found(
    tmp_path: Path, letter: str
) -> None:
    """Rules box: no length restriction, however many bytes each character takes."""
    word = letter * 5_000
    task = _Task(body=f"before {word} after")
    index = _build(tmp_path, [task, _Task(body=f"{letter} short")])
    assert _found(index, word) == {task.task_id}


@pytest.mark.parametrize(
    ("scope", "found"),
    [
        (SearchScope.TASK_LIST, {"names"}),
        (SearchScope.BUILDER_TASKS, {"names", "body", "meta"}),
        (SearchScope.BENCHMARKS_PAGE, {"names", "body", "bench"}),
        (SearchScope.BUILDER_BENCHMARKS, {"names", "body", "meta", "bench"}),
    ],
)
def test_each_path_reads_only_its_own_text(
    tmp_path: Path, scope: SearchScope, found: set[str]
) -> None:
    """R5: the benchmarks page never starts matching generated metadata."""
    tasks = {name: _Task(**{name: "zebrafish"}) for name in (*_ALL.value,)}
    index = _build(tmp_path, list(tasks.values()))
    assert _found(index, "zebrafish", scope) == {tasks[n].task_id for n in found}


def test_a_word_may_match_in_one_field_and_the_next_in_another(tmp_path: Path) -> None:
    """All words must appear somewhere the path reads, not in one field."""
    task = _Task(names="alpha", meta="beta")
    index = _build(tmp_path, [task, _Task(names="alpha")])
    assert _found(index, "alpha beta", SearchScope.BUILDER_TASKS) == {task.task_id}


def test_facet_groups_need_one_term_each(tmp_path: Path) -> None:
    """Within a group any term will do; every group must be met."""
    both = _Task(body="w", facets=("domain:a", "flag:admitted"))
    other = _Task(body="w", facets=("domain:b", "flag:admitted"))
    neither = _Task(body="w", facets=("domain:a",))
    index = _build(tmp_path, [both, other, neither])
    assert _found(
        index, "w", facets=(("domain:a", "domain:b"), ("flag:admitted",))
    ) == {both.task_id, other.task_id}


def test_a_limit_keeps_tasks_at_or_under_it_and_drops_an_unknown(
    tmp_path: Path,
) -> None:
    """R9: an undeclared limit is unknown, so a bound leaves it out, as SQL does."""
    under = _Task(body="w", cpus=2)
    at = _Task(body="w", cpus=4)
    over = _Task(body="w", cpus=8)
    unknown = _Task(body="w", cpus=None)
    index = _build(tmp_path, [under, at, over, unknown])
    assert _found(index, "w", limits={"max_cpus": 4}) == {under.task_id, at.task_id}


def test_counts_cover_every_benchmark_a_task_belongs_to(tmp_path: Path) -> None:
    """The benchmark list counts a task in each of its benchmarks."""
    index = _build(
        tmp_path, [_Task(body="w", datasets=(0, 2)), _Task(body="w", datasets=(2,))]
    )
    counts = index.dataset_counts(CatalogQuery(("w",), _ALL))
    assert counts == {_DATASETS[0][0]: 1, _DATASETS[2][0]: 2}


def test_a_page_counts_each_task_once_under_its_first_allowed_benchmark(
    tmp_path: Path,
) -> None:
    """R2: the page and its counts come from one result; names decide who is first."""
    both = _Task(body="w", datasets=(0, 1))
    second = _Task(body="w", datasets=(1,))
    index = _build(tmp_path, [both, second])
    query = CatalogQuery(("w",), _ALL)
    counts, page = index.page(query, (), seed="s", limit=10, offset=0)
    assert counts == {"a-bench": 1, "b-bench": 1}
    assert page == {both.task_id: "a-bench", second.task_id: "b-bench"}
    counts, page = index.page(query, ("b-bench",), seed="s", limit=10, offset=0)
    assert counts == {"b-bench": 2}
    assert page == {both.task_id: "b-bench", second.task_id: "b-bench"}


def test_a_seed_fixes_the_order_across_pages_and_another_changes_it(
    tmp_path: Path,
) -> None:
    """R6: pages of one seed partition the matches; another seed gives a new sample."""
    index = _build(tmp_path, [_Task(body="w") for _ in range(40)])
    query = CatalogQuery(("w",), _ALL)

    def order(seed: str, limit: int, offset: int) -> list[UUID]:
        """One page's task IDs for *seed*."""
        return list(index.page(query, (), seed=seed, limit=limit, offset=offset)[1])

    whole = order("one", 40, 0)
    assert len(set(whole)) == 40
    assert order("one", 15, 0) + order("one", 25, 15) == whole
    assert order("two", 40, 0) != whole


def test_an_empty_index_finds_nothing(tmp_path: Path) -> None:
    """A catalog with no public tasks still opens and answers."""
    index = _build(tmp_path, [])
    assert _found(index, "anything") == set()
    assert index.page(CatalogQuery(("w",), _ALL), (), seed="s", limit=5, offset=0) == (
        {},
        {},
    )


def test_stored_word_set_chunks_find_what_the_index_finds(tmp_path: Path) -> None:
    """The Zero word set mirrors Tantivy for punctuation, case and substrings (from
    `origin/sta-469-zero-search`, now held to the stored chunks)."""
    from ge_api.services.publication_search import chunks, matches, word_set

    tasks = [
        _Task(
            names="Molecular Biology", body="Data about analysis; 50% of tool & API use"
        ),
        _Task(body="chemistry .net c++ node.js a/b # --flag"),
        _Task(names="Health", body="heart and artwork", meta="github playwright-mcp"),
    ]
    index = _build(tmp_path, tasks)
    stored = [
        chunks(word_set([task.names, task.body, task.meta, task.bench]))
        for task in tasks
    ]
    for q in (
        "",
        "   ",
        "biolog",
        "OLECUL",
        "analysis data",
        "50%",
        "tool & api",
        "c++",
        ".net",
        "node.js",
        "a/b",
        "#",
        "--flag",
        "art",
        "heart",
        "playwright",
        "mcp github",
    ):
        found = _found(index, q)
        mirrored = {
            task.task_id
            for task, held in zip(tasks, stored, strict=True)
            if matches(held, q)
        }
        assert mirrored == found, q


def test_the_writer_hands_the_tokenizer_the_words_a_query_splits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NUL, U+001C and U+0085 separate words for `split_words` but not for the
    whitespace tokenizer, so the writer joins `search_tokens` with spaces."""
    texts: dict[str, list[str]] = {}

    class _Document:
        """Records the text each field of one document is given."""

        def add_text(self, name: str, value: str) -> None:
            """Keep *value* under *name*."""
            texts.setdefault(name, []).append(value)

        def add_integer(self, name: str, value: int) -> None:
            """The document number is not text."""

    monkeypatch.setattr(tantivy, "Document", _Document)
    writer = CatalogIndexWriter(tmp_path / "version", _DATASETS, [])
    added: list[object] = []
    monkeypatch.setattr(writer, "_writer", SimpleNamespace(add_document=added.append))
    writer.add(
        uuid4(),
        {NAMES: "Ab\x00C\x1cd\x85E", BODY: "\ufeffDog  A\u03a3"},
        ["Kind:X"],
        {},
        (),
    )
    assert len(added) == 1
    assert texts == {
        NAMES: ["ab c d e"],
        BODY: ["\ufeffdog a\u03c2"],
        "facet": ["Kind:X"],
    }
