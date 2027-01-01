"""Pack one benchmark's words and facets for `web/src/data/zero-search-codec.ts`."""

import hashlib
import json
from base64 import b64decode, b64encode
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from operator import itemgetter
from typing import Any
from uuid import UUID

from ge_api.services.search_v2_projection import (
    SEARCH_V2_FIELD_REGISTRY,
    BenchmarkSearchDoc,
    FieldRole,
    SearchSurface,
    TaskSearchDoc,
    tokenize_search_text,
)

#: `(word, direct_score, task_count, best_score, packed_hits)`.
type WordRow = tuple[str, int, int, int, str]
#: `(axis, [[value, task_count, packed_ordinals], ...])`.
type FacetRow = tuple[str, list[list[Any]]]

_K1 = 1.2
_BOOSTS = {
    surface: {
        spec.name: spec.boost
        for spec in SEARCH_V2_FIELD_REGISTRY.for_surface(surface)
        if spec.role is FieldRole.TEXT
    }
    for surface in SearchSurface
}


@dataclass(frozen=True, slots=True)
class BenchmarkRows:
    """One benchmark's stored rows and the digest that says they are unchanged."""

    word_rows: list[WordRow]
    facet_rows: list[FacetRow]
    content_digest: str


def normalize_zero_search_words(text: str) -> list[str]:
    """Return the distinct lowercase words of *text* in first-seen order."""
    return list(dict.fromkeys(tokenize_search_text(text)))


def _gap(value: int) -> bytes:
    """Encode the ordinals skipped since the last entry, low seven bits first."""
    encoded = bytearray()
    while value > 127:
        encoded.append(value & 127 | 128)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _unpack(packed: str, *, scored: bool) -> list[tuple[int, int]]:
    """Decode ascending ordinals, each with its score byte or zero."""
    data = iter(b64decode(packed))
    entries: list[tuple[int, int]] = []
    ordinal = -1
    for byte in data:
        gap, shift = byte & 127, 7
        while byte > 127:
            byte = next(data)
            gap |= (byte & 127) << shift
            shift += 7
        ordinal += gap + 1
        entries.append((ordinal, next(data) if scored else 0))
    return entries


def _pack(entries: Iterable[tuple[int, int]], *, scored: bool) -> str:
    """Encode ascending ordinals as gaps, each followed by its score byte if scored."""
    packed = bytearray()
    previous = -1
    for ordinal, score in entries:
        packed += _gap(ordinal - previous - 1)
        if scored:
            packed.append(score)
        previous = ordinal
    return b64encode(packed).decode()


def pack_hits(hits: Iterable[tuple[int, int]]) -> str:
    """Pack ascending `(ordinal, score)` pairs, scores 1 to 255, as base64 text."""
    return _pack(hits, scored=True)


def unpack_hits(packed: str) -> list[tuple[int, int]]:
    """Read back the pairs `pack_hits` stored."""
    return _unpack(packed, scored=True)


def pack_ordinals(ordinals: Iterable[int]) -> str:
    """Pack ascending ordinals as base64 text."""
    return _pack(((ordinal, 0) for ordinal in ordinals), scored=False)


def unpack_ordinals(packed: str) -> list[int]:
    """Read back the ordinals `pack_ordinals` stored."""
    return [ordinal for ordinal, _ in _unpack(packed, scored=False)]


def _word_scores(surface: SearchSurface, fields: dict[str, str]) -> dict[str, int]:
    """Score each word 1 to 255 by field boost and saturated term frequency.
    No corpus statistic enters, so one benchmark can be rebuilt alone."""
    boosts = _BOOSTS[surface]
    raw: defaultdict[str, float] = defaultdict(float)
    for name, boost in boosts.items():
        for word, count in Counter(fields[name].split()).items():
            raw[word] += boost * (_K1 + 1) * count / (count + _K1)
    ceiling = (_K1 + 1) * sum(boosts.values())
    return {word: max(1, round(255 * score / ceiling)) for word, score in raw.items()}


def _facet_values(task: TaskSearchDoc) -> dict[str, tuple[str | float, ...]]:
    """Return each axis's exact values, with the task's measured seconds."""
    values = task.projected_facet_values()
    seconds = task.empirical_typical_runtime_sec
    if seconds is None:
        seconds = task.observed_runtime_seconds
    return {
        "app": values["apps"],
        "mcp": values["mcps"],
        "domain": values["domains"],
        "capability": values["capabilities"],
        "difficulty": values["difficulty"],
        "band": values["empirical_difficulty_band"],
        "runtime": () if seconds is None else (seconds,),
        "superseded": ("true",) if task.is_superseded else (),
    }


def build_benchmark_rows(
    benchmark: BenchmarkSearchDoc,
    members: Iterable[tuple[int, TaskSearchDoc]],
    shared: Collection[UUID],
) -> BenchmarkRows:
    """Build one benchmark's rows from its `(ordinal, task)` members.
    *shared* holds the task IDs that are in two or more current benchmarks."""
    direct = _word_scores(SearchSurface.BENCHMARK, benchmark.projected_text_fields())
    hits: defaultdict[str, list[tuple[int, int]]] = defaultdict(list)
    facets: defaultdict[str, defaultdict[Any, list[int]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for ordinal, task in sorted(members, key=itemgetter(0)):
        scores = _word_scores(SearchSurface.TASK, task.projected_text_fields())
        for word, score in scores.items():
            hits[word].append((ordinal, score))
        for axis, values in _facet_values(task).items():
            for value in values:
                facets[axis][value].append(ordinal)
        if task.task_id in shared:
            facets["shared"][f"{task.task_id}:{task.digest}"].append(ordinal)
    word_rows = [
        (
            word,
            direct.get(word, 0),
            len(found := hits.get(word, [])),
            max((score for _, score in found), default=0),
            pack_hits(found),
        )
        for word in sorted(direct.keys() | hits.keys())
    ]
    facet_rows: list[FacetRow] = [
        (
            axis,
            [
                [value, len(ordinals), pack_ordinals(ordinals)]
                for value, ordinals in sorted(by_value.items())
            ],
        )
        for axis, by_value in sorted(facets.items())
    ]
    content = json.dumps([word_rows, facet_rows], separators=(",", ":"))
    digest = hashlib.sha256(content.encode()).hexdigest()
    return BenchmarkRows(word_rows, facet_rows, digest)


def keyed_task_row(task: TaskSearchDoc) -> dict[str, Any]:
    """Project a task outside every current benchmark, for its key holders.
    `search_text` holds spaced `word:score` pairs, so it ranks as a member does."""
    scores = _word_scores(SearchSurface.TASK, task.projected_text_fields())
    pairs = (f"{word}:{score}" for word, score in sorted(scores.items()))
    return {
        "task_id": task.task_id,
        "digest": task.digest,
        "name": task.name,
        "title": task.title,
        "search_text": f" {' '.join(pairs)} ",
        "facets": {
            axis: list(values) for axis, values in _facet_values(task).items() if values
        },
    }
