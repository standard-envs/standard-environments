"""The packed Zero search rows match the golden file the browser codec also reads."""

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from ge_api.services.search_v2_projection import (
    BenchmarkSearchDoc,
    SearchSurface,
    TaskSearchDoc,
    VisibilityScope,
    extract_benchmark_basename,
    parse_search_query,
)
from ge_api.services.search_v2_query import (
    SearchV2Query,
    _Evidence,
    _in_range,
    _title_tier,
)
from ge_api.services.zero_search_codec import (
    build_benchmark_rows,
    keyed_task_row,
    normalize_zero_search_words,
    pack_hits,
    pack_ordinals,
    unpack_hits,
    unpack_ordinals,
)

_GOLDEN = json.loads(
    (
        Path(__file__).parents[3] / "web/src/data/__fixtures__/zero-search-golden.json"
    ).read_text(encoding="utf-8")
)


def _task(fields: dict[str, Any]) -> TaskSearchDoc:
    """Load one golden task as the projection production builds from."""
    values: dict[str, Any] = {
        "is_superseded": False,
        "visibility_scope": VisibilityScope.PUBLIC_BENCHMARK,
        **{k: tuple(v) if isinstance(v, list) else v for k, v in fields.items()},
        "task_id": UUID(fields["task_id"]),
    }
    return TaskSearchDoc(**values)


def _benchmark(fields: dict[str, Any]) -> tuple[BenchmarkSearchDoc, list[Any]]:
    """Load one golden benchmark and its members in ordinal order."""
    basename = extract_benchmark_basename(fields["name"], fields["organization"])
    doc = BenchmarkSearchDoc(
        dataset_id=UUID(fields["dataset_id"]),
        name=fields["name"],
        organization=fields["organization"],
        basename=basename,
        title=basename,
        description=fields["description"],
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        signed_in_scored_run_count=None,
        visibility_scope=VisibilityScope.PUBLIC_BENCHMARK,
    )
    return doc, list(enumerate(map(_task, fields["tasks"])))


def build_rows(golden: dict[str, Any]) -> dict[str, Any]:
    """Build every golden row in the JSON shape the fixture stores."""
    pins = Counter(
        UUID(task["task_id"])
        for fields in golden["benchmarks"]
        for task in fields["tasks"]
    )
    shared = {task_id for task_id, count in pins.items() if count > 1}
    benchmarks = []
    for fields in golden["benchmarks"]:
        rows = build_benchmark_rows(*_benchmark(fields), shared)
        benchmarks.append(
            {
                "dataset_id": fields["dataset_id"],
                "digest": rows.content_digest,
                "words": rows.word_rows,
                "facets": rows.facet_rows,
            }
        )
    keyed = [
        {**row, "task_id": str(row["task_id"])}
        for row in (keyed_task_row(_task(fields)) for fields in golden["keyed"])
    ]
    return json.loads(json.dumps({"benchmarks": benchmarks, "keyed": keyed}))


@pytest.mark.parametrize("case", _GOLDEN["words"], ids=lambda case: case["name"])
def test_words(case: dict[str, Any]) -> None:
    """Split, lower and deduplicate as the browser does."""
    assert normalize_zero_search_words(case["input"]) == case["words"]


def test_packed_lists_match_the_golden_bytes() -> None:
    """Pack and unpack the same strings the browser reads."""
    for case in _GOLDEN["hits"]:
        hits = [(ordinal, score) for ordinal, score in case["values"]]
        assert pack_hits(hits) == case["packed"]
        assert unpack_hits(case["packed"]) == hits
    for case in _GOLDEN["ordinals"]:
        assert pack_ordinals(case["values"]) == case["packed"]
        assert unpack_ordinals(case["packed"]) == case["values"]


def test_fifty_thousand_hits_round_trip_in_text() -> None:
    """Keep dense hits at two bytes each before base64, in plain ASCII."""
    hits = [(ordinal, ordinal % 255 + 1) for ordinal in range(50_000)]
    packed = pack_hits(hits)
    assert packed.isascii() and len(packed) == 133_336
    assert unpack_hits(packed) == hits


def test_unsorted_hits_are_refused() -> None:
    """A repeated or backward ordinal has no gap to store."""
    for ordinals in ([1, 1], [2, 0]):
        with pytest.raises(ValueError):
            pack_ordinals(ordinals)


def test_builder_matches_the_golden_rows() -> None:
    """Rows, digests and keyed tasks are exactly what the browser test ranks."""
    assert build_rows(_GOLDEN) == _GOLDEN["rows"]


def test_word_scores_follow_the_registry_boosts() -> None:
    """Score `python` by hand: name 8 and title 8 of 85.8, or summary 1 of 85.8."""
    rows = build_benchmark_rows(*_benchmark(_GOLDEN["benchmarks"][0]), ()).word_rows
    word, direct, count, best, hits = next(row for row in rows if row[0] == "python")
    assert (word, direct, count, best) == ("python", 0, 3, 48)
    assert unpack_hits(hits) == [(0, 48), (1, 3), (2, 48)]
    # Name, basename and title at 8 each, of a possible 2.2 * 28.
    terminal = next(row for row in rows if row[0] == "terminal")
    assert terminal == ("terminal", 99, 0, 0, "")


def test_digest_changes_only_with_the_rows() -> None:
    """An unindexed change keeps the digest, while facets and text move it."""
    benchmark, tasks = _benchmark(_GOLDEN["benchmarks"][0])
    digest = build_benchmark_rows(benchmark, tasks, ()).content_digest
    task = tasks[0][1]

    def with_first(**changes: Any) -> str:
        """Rebuild with one changed first task, passed out of order."""
        members = [*tasks[1:], (0, replace(task, **changes))]
        return build_benchmark_rows(benchmark, members, ()).content_digest

    assert with_first(digest="sha256:other") == digest
    assert with_first(empirical_typical_runtime_sec=12.75) != digest
    assert with_first(title="Python shell") != digest
    shared = build_benchmark_rows(benchmark, tasks, {task.task_id})
    assert shared.content_digest != digest


def test_golden_results_agree_with_search_v2_rules() -> None:
    """Hold the browser's tiers and runtime bounds to the functions that own them."""
    docs = {
        fields["dataset_id"]: _benchmark(fields) for fields in _GOLDEN["benchmarks"]
    }
    tiers = bounds = 0
    for case in _GOLDEN["searches"]:
        filters = case.get("filters", {})
        if case["surface"] == "benchmark" and "q" in case:
            parsed = parse_search_query(case["q"])
            for hit in case["hits"]:
                fields = docs[hit["id"]][0].projected_text_fields()
                kind = _title_tier(fields, parsed, _Evidence({}, {}, False, ()))[1].kind
                assert kind == (
                    "direct" if hit["reason"] == "member" else hit["reason"]
                )
                tiers += 1
        elif filters.keys() <= {"minRuntimeSec", "maxRuntimeSec"} and filters:
            query = SearchV2Query(
                SearchSurface.TASK,
                min_runtime_sec=filters.get("minRuntimeSec"),
                max_runtime_sec=filters.get("maxRuntimeSec"),
            )
            expected = {
                (dataset_id, ordinal)
                for dataset_id, (_, tasks) in docs.items()
                for ordinal, task in tasks
                if _in_range(
                    query,
                    task.empirical_typical_runtime_sec or task.observed_runtime_seconds,
                )
            }
            found = {(h["id"], h["ordinal"]) for h in case["hits"]}
            assert {item for item in found if item[1] is not None} == expected
            bounds += 1
    assert (tiers, bounds) == (12, 3)
