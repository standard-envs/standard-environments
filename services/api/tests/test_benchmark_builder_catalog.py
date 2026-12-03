"""The builder's catalog operations: dispatch, task reads, searches, greps,
benchmark searches and run times."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from benchmark_builder_tools_support import (
    INSTRUCTION,
    TASK_TOML,
    _builder,
    _conversation,
    _Session,
    _Store,
    _task,
)
from fastapi import HTTPException

import ge_api.services.benchmark_builder_tools as builder
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    Dataset,
    Task,
    TaskMetadataDocument,
)
from ge_api.schemas import RunAdmission, RunReadinessRead
from ge_api.services.dataset_reads import PublicationListing, PublicationRow
from ge_api.services.task_catalog_search import (
    CatalogFilters,
    CatalogPage,
    CatalogRow,
    GrepHit,
    GrepPage,
    GrepTooSlow,
)
from ge_api.services.task_run_times import RunTimes
from ge_api.services.task_tree import (
    TaskFile,
    TaskFileNotFound,
    TaskFileTooLarge,
    TaskFileUnsupported,
    TaskTreeUnavailable,
)
from ge_core.layer_manifest import LayerEntry, tree_entries
from ge_core.task_tree import ManifestPath, ManifestTree


async def test_only_a_builder_operation_is_dispatched() -> None:
    """A registered operation another broker path serves is refused, not run here."""
    tools = _builder(_Session())

    answer = await tools.call("taxonomy", {})

    assert "multiple" in [term["key"] for term in answer["axes"][0]["terms"]]
    with pytest.raises(HTTPException) as refused:
        await tools.call("run", {})
    assert refused.value.status_code == 422


def _readable(
    monkeypatch: pytest.MonkeyPatch, root: Path, task: Task, bundle: dict[str, bytes]
) -> None:
    """Serve *task* as a public task that cannot run, and *bundle*, written under
    *root*, as storage serves it: a manifest tree to resolve paths in and its files."""
    _Store(monkeypatch, unadmitted=[task])
    for path, data in bundle.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    tree = ManifestTree(tuple(tree_entries(root)), bundle)

    @asynccontextmanager
    async def view(_storage: object, _digest: str) -> AsyncIterator[ManifestPath]:
        """The bundle's admission view."""
        yield tree.root

    async def manifest(_storage: object, _digest: str) -> tuple[LayerEntry, ...]:
        """The manifest entries."""
        return tree.entries

    async def read_file(_storage: object, _entries: object, path: str) -> TaskFile:
        """The verified file at *path*, or the error a missing one raises."""
        if path not in bundle:
            raise TaskFileNotFound(f"task has no file {path}")
        content = bundle[path].decode()
        return TaskFile(path, content, "sha256:file", len(content), "100644")

    monkeypatch.setattr(builder, "admission_view", view)
    monkeypatch.setattr(builder, "read_manifest", manifest)
    monkeypatch.setattr(builder, "read_manifest_file", read_file)


@pytest.mark.parametrize(
    "error, status",
    [
        (TaskFileNotFound("task has no file instruction.md"), 404),
        (TaskFileUnsupported("instruction.md is a directory"), 415),
        (TaskFileTooLarge("instruction.md is too large"), 413),
        (TaskTreeUnavailable("task bundle is damaged"), 409),
    ],
)
async def test_a_task_file_failure_answers_its_own_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: Exception, status: int
) -> None:
    """Each storage refusal reaches the agent as its own status, never a 500."""
    task = _task("ledger")
    _readable(
        monkeypatch,
        tmp_path,
        task,
        {"task.toml": TASK_TOML, "instruction.md": INSTRUCTION},
    )

    async def failing(_storage: object, _entries: object, _path: str) -> TaskFile:
        """A file read that storage refuses."""
        raise error

    monkeypatch.setattr(builder, "read_manifest_file", failing)
    with pytest.raises(HTTPException) as answered:
        await _builder(_Session()).call("read_task", {"task_id": str(task.task_id)})
    assert (answered.value.status_code, answered.value.detail) == (status, str(error))


@pytest.mark.parametrize("in_catalog, stored", [(False, True), (True, False)])
async def test_only_a_catalog_task_with_a_stored_bundle_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, in_catalog: bool, stored: bool
) -> None:
    """A task search cannot return, or one with no bundle, is not found."""
    task = _task("ledger", archive_digest=f"sha256:{uuid4().hex}" if stored else None)
    _readable(monkeypatch, tmp_path, task, {"instruction.md": INSTRUCTION})
    if not in_catalog:
        _Store(monkeypatch)

    with pytest.raises(HTTPException) as missing:
        await _builder(_Session()).read_task({"task_id": str(task.task_id)})
    assert (missing.value.status_code, missing.value.detail) == (
        404,
        "Not a public catalog task",
    )


async def test_a_task_with_no_instruction_is_not_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bundle whose instruction file is absent answers 404, not an empty read."""
    task = _task("ledger")
    _readable(monkeypatch, tmp_path, task, {"task.toml": TASK_TOML})

    with pytest.raises(HTTPException) as missing:
        await _builder(_Session()).read_task({"task_id": str(task.task_id)})
    assert missing.value.detail == "This task has no instruction to read"


@pytest.mark.parametrize("documented", [True, False])
async def test_a_read_task_answers_the_instruction_toml_and_any_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, documented: bool
) -> None:
    """A stepped task's first step instruction is read and named, never the root
    file, and the generated document comes only when one was stored."""
    task = _task("ledger")
    stepped = TASK_TOML + b'[[steps]]\nname = "review"\n[[steps]]\nname = "plan"\n'
    bundle = {
        "task.toml": stepped,
        "instruction.md": b"The root file a stepped task ignores.\n",
        "steps/plan/instruction.md": INSTRUCTION,
        "steps/review/instruction.md": b"Review the reconciliation.\n",
    }
    _readable(monkeypatch, tmp_path, task, bundle)
    document = {"judgment": {"summary": "Reconcile two ledgers"}}
    gets: dict[tuple[type, Any], Any] = {}
    if documented:
        gets[(TaskMetadataDocument, task.task_id)] = TaskMetadataDocument(
            task_id=task.task_id, document=document
        )

    answer = await _builder(_Session(gets=gets)).read_task(
        {"task_id": str(task.task_id)}
    )

    assert answer["instruction"]["source"]["path"] == "steps/plan/instruction.md"
    assert answer["instruction"]["content"] == INSTRUCTION.decode()
    assert answer["task_toml"] == stepped.decode()
    assert answer["metadata"] == (document if documented else None)


def _readiness() -> RunReadinessRead:
    """A task admission runs from its image."""
    return RunReadinessRead(runnable=True, admission=RunAdmission.IMAGE)


@pytest.mark.parametrize("total, next_offset", [(4, None), (5, 4)])
async def test_a_search_page_carries_its_filters_seed_and_next_offset(
    monkeypatch: pytest.MonkeyPatch, total: int, next_offset: int | None
) -> None:
    """The catalog's limit filters reach the search, the chat's id seeds its order, the
    asked page comes back, and the last page has no next offset."""
    monkeypatch.setattr(builder, "PAGE_SIZE", 2)
    documented, bare = _task("documented"), _task("bare")
    document = {
        "judgment": {"deliverable": "report", "software": ["git"], "skills": ["sql"]},
        "mcp": {"servers": [{"name": "slack"}, {"name": "github"}]},
        "grading": {"style": "tests"},
        "environment": {"internet": False},
        "shape": {"steps": 1},
    }
    searched: list[CatalogFilters] = []
    seeds: list[str] = []
    rows = [
        CatalogRow(_task(f"other-{n}"), "Ledgers", {}, 0, _readiness())
        for n in range(total)
    ]
    rows[2:4] = [
        CatalogRow(documented, "Ledgers", {}, 3, _readiness(), document),
        CatalogRow(bare, "Ledgers", {}, 0, _readiness()),
    ]

    async def search(
        _db: object, filters: CatalogFilters, *, seed: str, limit: int, offset: int
    ) -> CatalogPage:
        """The asked page of the matches, the third holding a generated document."""
        searched.append(filters)
        seeds.append(seed)
        return CatalogPage(
            tuple(rows[offset : offset + limit]), total, {"Ledgers": total}
        )

    monkeypatch.setattr(builder, "search_catalog", search)
    chat = _conversation()
    args = {
        "q": "ledger",
        "domains": ["finance_accounting"],
        "max_cpus": 4,
        "offset": 2,
    }

    answer = await _builder(_Session(), chat).search_tasks(args)

    assert searched == [
        CatalogFilters(
            q="ledger", domains=("finance_accounting",), limits={"max_cpus": 4}
        )
    ]
    assert seeds == [str(chat.session_id)]
    assert answer["next_offset"] == next_offset
    assert [item["task_id"] for item in answer["items"]] == [
        documented.task_id,
        bare.task_id,
    ]
    assert answer["items"][0]["metadata"]["mcp_servers"] == ["slack", "github"]
    assert answer["items"][1]["metadata"] is None


@pytest.mark.parametrize("failure", ["bad pattern", "too slow"])
async def test_a_grep_the_catalog_cannot_run_answers_422(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A pattern Postgres cannot compile is refused before any grep runs, and a grep
    past its time limit answers 422 too."""
    grepped: list[CatalogFilters] = []

    async def problem(_db: object, _patterns: object) -> str | None:
        """Postgres's reason for a bad pattern."""
        return "invalid regular expression" if failure == "bad pattern" else None

    async def grep(_db: object, filters: CatalogFilters, **_page: object) -> GrepPage:
        """A grep that ran past its limit."""
        grepped.append(filters)
        raise GrepTooSlow("patterns ran past 30 s")

    monkeypatch.setattr(builder, "pattern_problem", problem)
    monkeypatch.setattr(builder, "grep_catalog", grep)

    with pytest.raises(HTTPException) as refused:
        await _builder(_Session()).call("grep_tasks", {"patterns": ["(a)\\1"]})

    assert refused.value.status_code == 422
    assert len(grepped) == (0 if failure == "bad pattern" else 1)


async def test_a_grep_pages_its_patterns_under_the_shared_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every pattern reaches the grep beside the search filters, the chat's seed orders
    it when the agent names none, and the asked page comes back."""
    monkeypatch.setattr(builder, "PAGE_SIZE", 2)
    grepped: list[tuple[CatalogFilters, str]] = []
    hits = [
        GrepHit(_task(f"hit-{n}"), "Ledgers", ("mcp_servers: slack",), None)
        for n in range(5)
    ]

    async def problem(_db: object, _patterns: object) -> None:
        """Every pattern compiles."""

    async def grep(
        _db: object, filters: CatalogFilters, *, seed: str, limit: int, offset: int
    ) -> GrepPage:
        """The asked page of five hits."""
        grepped.append((filters, seed))
        return GrepPage(tuple(hits[offset : offset + limit]), len(hits), {})

    monkeypatch.setattr(builder, "pattern_problem", problem)
    monkeypatch.setattr(builder, "grep_catalog", grep)
    args = {
        "patterns": ["^mcp_servers:.*slack"],
        "environments": ["web_browser"],
        "offset": 2,
    }
    chat = _conversation()

    answer = await _builder(_Session(), chat).grep_tasks(args)

    assert grepped == [
        (
            CatalogFilters(
                patterns=("^mcp_servers:.*slack",), environments=("web_browser",)
            ),
            str(chat.session_id),
        )
    ]
    assert [item["task_id"] for item in answer["items"]] == [
        hits[2].task.task_id,
        hits[3].task.task_id,
    ]
    assert answer["next_offset"] == 4


async def test_a_later_benchmark_page_lists_no_community_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later page answers the asked benchmarks and no Community labels, which come on
    the first page only."""
    monkeypatch.setattr(builder, "PAGE_SIZE", 2)
    rows = [
        PublicationRow(
            CanonicalDatasetPublication(name=f"bench-{n}", version="1"),
            Dataset(description=None, task_count=3),
            scored_run_count=0,
        )
        for n in range(5)
    ]

    async def publications(
        _db: object, _principal: object, *, limit: int, offset: int, **_search: object
    ) -> PublicationListing:
        """The asked page of five publications."""
        return PublicationListing(tuple(rows[offset : offset + limit]), 5, "order")

    monkeypatch.setattr(builder, "list_publications", publications)
    _label_search(monkeypatch, {})
    session = _Session(executes=[[("Ledgers", "Books")]])

    answer = await _builder(session).search_benchmarks({"offset": 2})

    assert [item["name"] for item in answer["items"]] == ["bench-2", "bench-3"]
    assert (answer["community"], answer["next_offset"]) == ([], 4)


def _label_search(monkeypatch: pytest.MonkeyPatch, matching: dict[str, int]) -> None:
    """Count *matching* tasks under a label for a narrowed search, and seven under it
    for the whole-label count, which includes unrunnable members."""

    async def search(
        _db: object, filters: CatalogFilters, **_page: object
    ) -> CatalogPage:
        """One label's count."""
        (label,) = filters.benchmarks
        count = 7 if filters.include_not_runnable else matching.get(label, 0)
        return CatalogPage((), count, {label: count})

    monkeypatch.setattr(builder, "search_catalog", search)


async def test_a_community_label_spans_same_named_benchmarks_and_matches_their_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same-named benchmarks share one label and its owners' descriptions, and the
    words must all appear across them when no member matches."""
    _label_search(monkeypatch, {})
    rows = [("Alpha", "first owner"), ("Alpha", "second owner"), ("Beta", None)]
    tools = _builder(_Session(executes=[rows]))

    found = await tools._community({"q": "first second"})

    assert found == [
        {
            "name": "Alpha (Community)",
            "description": "first owner\n\nsecond owner",
            "task_count": 7,
            "matching_task_count": 0,
        }
    ]


async def test_without_a_search_every_community_label_is_listed_uncounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no words or filters each label is listed, with no matching count."""
    _label_search(monkeypatch, {"Alpha (Community)": 3})
    tools = _builder(_Session(executes=[[("Alpha", "books"), ("Beta", None)]]))

    found = await tools._community({})

    assert [(row["name"], row["matching_task_count"]) for row in found] == [
        ("Alpha (Community)", None),
        ("Beta (Community)", None),
    ]
    assert found[1]["description"] is None


async def test_a_filtered_community_search_lists_only_labels_with_matching_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A domain or capability filter is a member condition, so a label's name or
    description alone never lists it."""
    _label_search(monkeypatch, {"Beta (Community)": 2})
    tools = _builder(_Session(executes=[[("Alpha", "books"), ("Beta", "trading")]]))

    found = await tools._community({"domains": ["finance_accounting"]})

    assert [(row["name"], row["matching_task_count"]) for row in found] == [
        ("Beta (Community)", 2)
    ]


@pytest.mark.parametrize(
    "args, detail",
    [
        ({}, "task_times takes task_ids or benchmark, not both"),
        (
            {"task_ids": [], "benchmark": "Ledgers"},
            "task_times takes task_ids or benchmark, not both",
        ),
        (
            {"task_ids": [], "offset": 100},
            "offset pages a benchmark; task_ids lists all",
        ),
    ],
)
async def test_task_times_takes_either_tasks_or_one_benchmark(
    args: dict[str, Any], detail: str
) -> None:
    """Neither or both is refused, and only a benchmark's answer pages."""
    with pytest.raises(HTTPException) as refused:
        await _builder(_Session()).task_times(args)
    assert (refused.value.status_code, refused.value.detail) == (422, detail)


async def test_asked_task_times_answer_each_task_once_and_name_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each task answers once, runnable or not, with figures rounded to a tenth (none
    without runs), and a task outside the catalog is named apart."""
    timed, untimed, outside = _task("timed"), _task("untimed"), _task("outside")
    _Store(monkeypatch, catalog=[timed], unadmitted=[untimed])

    async def run_times(_db: object, task_ids: list[UUID]) -> dict[UUID, RunTimes]:
        """Runs for the timed task only."""
        return {timed.task_id: RunTimes(4, 12.36, 20.04, "agent", "acme/timed")}

    monkeypatch.setattr(builder, "task_run_times", run_times)
    asked = [timed, untimed, timed, outside]

    answer = await _builder(_Session()).task_times(
        {"task_ids": [str(task.task_id) for task in asked]}
    )

    assert [item["name"] for item in answer["items"]] == ["acme/timed", "acme/untimed"]
    assert (
        answer["items"][0]["median_seconds"],
        answer["items"][0]["p90_seconds"],
    ) == (12.4, 20.0)
    assert (answer["items"][1]["runs"], answer["items"][1]["median_seconds"]) == (
        0,
        None,
    )
    assert answer["not_in_catalog"] == [outside.task_id]


async def test_an_unknown_benchmark_has_no_task_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A benchmark name no public benchmark carries is not found."""

    async def members(_db: object, _label: str) -> list[Task]:
        """No public benchmark by that name."""
        return []

    monkeypatch.setattr(builder, "benchmark_tasks", members)
    with pytest.raises(HTTPException) as missing:
        await _builder(_Session()).task_times({"benchmark": "Nowhere"})
    assert missing.value.status_code == 404


@pytest.mark.parametrize(
    "offset, names, next_offset",
    [
        (0, ["acme/alpha", "acme/zeta"], 2),
        (2, ["acme/short", "acme/whole"], 4),
        (4, ["acme/never"], None),
    ],
)
async def test_a_benchmarks_tasks_page_agent_timed_longest_first(
    monkeypatch: pytest.MonkeyPatch,
    offset: int,
    names: list[str],
    next_offset: int | None,
) -> None:
    """Agent-timed tasks come first, longest first with the name settling a tie, then
    whole-trial times, then tasks with no runs, a page at a time."""
    alpha, zeta, short, whole, never = (
        _task(name) for name in ("alpha", "zeta", "short", "whole", "never")
    )
    times = {
        alpha.task_id: RunTimes(4, 90.0, 120.0, "agent", "acme/alpha"),
        zeta.task_id: RunTimes(3, 90.0, 99.0, "agent", "acme/zeta"),
        short.task_id: RunTimes(5, 30.0, 40.0, "agent", "acme/short"),
        whole.task_id: RunTimes(2, 500.0, 600.0, "whole_trial", "acme/whole"),
    }

    async def members(_db: object, _label: str) -> list[Task]:
        """The benchmark's tasks in stored order."""
        return [never, whole, short, zeta, alpha]

    async def run_times(_db: object, _task_ids: list[UUID]) -> dict[UUID, RunTimes]:
        """The runs each timed task has."""
        return times

    monkeypatch.setattr(builder, "benchmark_tasks", members)
    monkeypatch.setattr(builder, "task_run_times", run_times)
    monkeypatch.setattr(builder, "PAGE_SIZE", 2)

    answer = await _builder(_Session()).task_times(
        {"benchmark": "Ledgers", "offset": offset}
    )

    assert [item["name"] for item in answer["items"]] == names
    assert answer["next_offset"] == next_offset
