"""Catalog text search: a read-only Tantivy index of the public catalog on each API
process, so a search reads no task text from Postgres."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import numpy as np
import sqlalchemy as sa
import tantivy
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import CatalogSearchIndexVersion
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: Catalog triggers notify this, beside the mark `catalog_search_changes` keeps.
CHANGED_CHANNEL = "catalog_search_changed"
#: A stored version notifies this; each API process swaps to it.
READY_CHANNEL = "catalog_search_index_ready"

_TANTIVY_DIR = "tantivy"
_TASK_IDS = "task_ids.npy"
_RANKS = "ranks.npy"
_MEMBER_DOCS = "member_docs.npy"
_MEMBER_DATASETS = "member_datasets.npy"
_DATASETS = "datasets.json"

_DOC_FIELD = "doc"
_FACET_FIELD = "facet"
NAMES, BODY, META, BENCH = "names", "body", "meta", "bench"

#: Filter terms every task may carry beside its taxonomy and benchmark terms; only a
#: published Community benchmark's member carries COMMUNITY, which `/datasets` skips.
CURRENT, PUBLISHED, COMMUNITY, ADMITTED, NO_KEYS = (
    "flag:current",
    "flag:published",
    "flag:community",
    "flag:admitted",
    "flag:no_keys",
)

#: Tantivy refuses a regex over 1,000 states; 100 four-byte characters stay under it.
SEARCH_WORD_CHARACTERS = 100
#: Scrambles the stored hash so each seed gives its own order (64-bit golden ratio).
_MIX = 0x9E3779B97F4A7C15
#: Failure-only: nothing announces that storage or Temporal is back.
# polling-allowed: retry _OnePass._run failure-only backoff before the next attempt
_RETRY_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)
#: The writer's budget; the whole catalog fits one segment under it. A production
#: build of 203,095 tasks peaked at 467 MB, and at 464 MB with a 300 MB budget.
_WRITER_HEAP_BYTES = 1_000_000_000


class SearchScope(Enum):
    """Which text each search path reads; the next path is one more row."""

    TASK_LIST = (NAMES,)
    BUILDER_TASKS = (NAMES, BODY, META)
    BENCHMARKS_PAGE = (NAMES, BODY, BENCH)
    BUILDER_BENCHMARKS = (NAMES, BODY, META, BENCH)


class CatalogSearchUnavailable(HTTPException):
    """This process holds no usable index; there is no fallback to a database scan."""

    def __init__(self) -> None:
        """A 503 the agent and the page can show as written."""
        super().__init__(
            503, "Catalog search is unavailable right now. Try again soon."
        )


def search_tokens(text: str) -> list[str]:
    """The whole lowercase tokens of *text*, delimited by whitespace or NUL."""
    return text.lower().replace("\x00", " ").split()


def split_words(q: str) -> tuple[str, ...]:
    """The lowercase words of *q*, each a substring a task must hold; one too long for
    one regex becomes consecutive pieces, each of which must appear."""
    # Review: a word past 100 characters can match text holding only its pieces, so it
    # may return extra rows and never misses one. Checking the whole word would need
    # the text, which the index does not store.
    return tuple(
        dict.fromkeys(
            word[start : start + SEARCH_WORD_CHARACTERS]
            for word in search_tokens(q)
            for start in range(0, len(word), SEARCH_WORD_CHARACTERS)
        )
    )


def facet_term(kind: str, value: str) -> str:
    """The filter term for *value* of *kind* (a taxonomy axis or `benchmark`)."""
    return f"{kind}:{value}"


@dataclass(frozen=True, slots=True)
class CatalogQuery:
    """One search: words in a scope, facet groups needing one term each, and limits."""

    words: tuple[str, ...]
    scope: SearchScope
    facets: tuple[tuple[str, ...], ...] = ()
    limits: Mapping[str, float] = field(default_factory=dict)


class CatalogIndexWriter:
    """Writes one index version: the Tantivy files and the columns beside them."""

    def __init__(
        self, target: Path, datasets: Sequence[tuple[UUID, str]], limits: Sequence[str]
    ) -> None:
        """*datasets* are in name order, so a smaller position is the earlier name."""
        builder = tantivy.SchemaBuilder()
        builder.add_integer_field(_DOC_FIELD, fast=True, indexed=False)
        for name in SearchScope.BUILDER_BENCHMARKS.value:
            builder.add_text_field(
                name, tokenizer_name="whitespace", index_option="basic"
            )
        builder.add_text_field(_FACET_FIELD, tokenizer_name="raw", index_option="basic")
        for name in limits:
            builder.add_float_field(name, fast=True, indexed=True)
        (target / _TANTIVY_DIR).mkdir(parents=True)
        self._target = target
        self._datasets = datasets
        self._index = tantivy.Index(builder.build(), path=str(target / _TANTIVY_DIR))
        self._writer = self._index.writer(heap_size=_WRITER_HEAP_BYTES, num_threads=1)
        self._task_ids = bytearray()
        self._ranks: list[int] = []
        self._member_docs: list[int] = []
        self._member_datasets: list[int] = []
        self.count = 0

    def add(
        self,
        task_id: UUID,
        text: Mapping[str, str],
        facets: Sequence[str],
        limits: Mapping[str, float | None],
        datasets: Sequence[int],
    ) -> None:
        """Add one task; *text* is lowered and split here as `split_words` splits a
        query, so the whitespace tokenizer gets the same tokens."""
        document = tantivy.Document()
        document.add_integer(_DOC_FIELD, self.count)
        for name, value in text.items():
            document.add_text(name, " ".join(search_tokens(value)))
        for term in facets:
            document.add_text(_FACET_FIELD, term)
        for name, bound in limits.items():
            if bound is not None:
                document.add_float(name, float(bound))
        self._writer.add_document(document)
        self._task_ids += task_id.bytes
        self._ranks.append(
            int.from_bytes(
                hashlib.blake2b(task_id.bytes, digest_size=8).digest(), "big"
            )
        )
        for dataset in sorted(datasets):
            self._member_docs.append(self.count)
            self._member_datasets.append(dataset)
        self.count += 1

    def close(self) -> None:
        """Commit the Tantivy files and write the columns, completing the folder."""
        self._writer.commit()
        self._writer.wait_merging_threads()
        ids = np.frombuffer(bytes(self._task_ids), np.uint8).reshape(-1, 16)
        np.save(self._target / _TASK_IDS, ids)
        np.save(self._target / _RANKS, np.array(self._ranks, np.uint64))
        np.save(self._target / _MEMBER_DOCS, np.array(self._member_docs, np.int32))
        np.save(
            self._target / _MEMBER_DATASETS, np.array(self._member_datasets, np.int32)
        )
        (self._target / _DATASETS).write_text(
            json.dumps([[str(key), name] for key, name in self._datasets])
        )


class CatalogIndex:
    """One opened version; its files stay readable to searches that hold it."""

    def __init__(self, path: Path, digest: str) -> None:
        """Open the Tantivy files and map the columns without reading them in."""
        self.path = path
        self.digest = digest
        index = tantivy.Index.open(str(path / _TANTIVY_DIR))
        index.reload()
        self._schema = index.schema
        self._searcher = index.searcher()
        self._task_ids = np.load(path / _TASK_IDS, mmap_mode="r")
        self._ranks = np.load(path / _RANKS, mmap_mode="r")
        self._member_docs = np.load(path / _MEMBER_DOCS, mmap_mode="r")
        self._member_datasets = np.load(path / _MEMBER_DATASETS, mmap_mode="r")
        datasets = json.loads((path / _DATASETS).read_text())
        self._dataset_ids = [UUID(key) for key, _ in datasets]
        self._dataset_names = [name for _, name in datasets]

    def _word(self, word: str, fields: tuple[str, ...]) -> tantivy.Query:
        """*word* inside a token of any of *fields*."""
        pattern = f".*{re.escape(word)}.*"
        return tantivy.Query.boolean_query(
            [
                (
                    tantivy.Occur.Should,
                    tantivy.Query.regex_query(self._schema, name, pattern),
                )
                for name in fields
            ]
        )

    def _compile(self, query: CatalogQuery) -> tantivy.Query:
        """Every word, every facet group and every limit, as one lookup."""
        required = [self._word(word, query.scope.value) for word in query.words]
        required += [
            tantivy.Query.term_set_query(self._schema, _FACET_FIELD, list(group))
            for group in query.facets
        ]
        required += [
            tantivy.Query.range_query(
                self._schema,
                name,
                tantivy.FieldType.Float,
                float("-inf"),
                float(bound),
            )
            for name, bound in query.limits.items()
        ]
        return tantivy.Query.boolean_query(
            [(tantivy.Occur.Must, part) for part in required]
        )

    def match(self, query: CatalogQuery) -> np.ndarray:
        """The document numbers *query* finds, from one lookup."""
        # Review: every call looks again on purpose. The app keeps no per-process result
        # cache, and one lookup measured p50 87 ms on the real catalog.
        size = self._task_ids.shape[0]
        if size == 0:
            return np.zeros(0, np.int32)
        found = self._searcher.search(
            self._compile(query), limit=size, count=False, order_by_field=_DOC_FIELD
        ).hits
        return np.fromiter((doc for doc, _ in found), np.int32, len(found))

    def _memberships(self, docs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Each of *docs*' memberships as parallel arrays, sorted by document."""
        wanted = np.zeros(self._task_ids.shape[0], bool)
        wanted[docs] = True
        picked = wanted[self._member_docs]
        return np.asarray(self._member_docs[picked]), np.asarray(
            self._member_datasets[picked]
        )

    def task_ids(self, query: CatalogQuery) -> list[UUID]:
        """The IDs of the tasks *query* finds."""
        return [UUID(bytes=row.tobytes()) for row in self._task_ids[self.match(query)]]

    def dataset_counts(self, query: CatalogQuery) -> dict[UUID, int]:
        """How many found tasks each benchmark holds; one with none is absent."""
        _, datasets = self._memberships(self.match(query))
        counts = np.bincount(datasets, minlength=len(self._dataset_ids))
        return {
            self._dataset_ids[position]: int(counts[position])
            for position in np.flatnonzero(counts)
        }

    def _in_order(self, docs: np.ndarray, seed: str) -> np.ndarray:
        """Positions of *docs* in the order *seed* gives: a fair sample per page."""
        salt = np.uint64(
            int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big")
        )
        mixed = (self._ranks[docs] ^ salt) * np.uint64(_MIX)
        return np.argsort(mixed ^ (mixed >> np.uint64(29)))

    def page(
        self,
        query: CatalogQuery,
        benchmarks: Sequence[str],
        *,
        seed: str,
        limit: int,
        offset: int,
    ) -> tuple[dict[str, int], dict[UUID, str]]:
        """The count per benchmark and one ordered page, each task under the first of
        its benchmarks by name that *benchmarks* allows (any, when empty)."""
        docs, datasets = self._memberships(self.match(query))
        if benchmarks:
            allowed = np.isin(self._dataset_names, list(benchmarks))
            keep = allowed[datasets]
            docs, datasets = docs[keep], datasets[keep]
        if docs.size == 0:
            return {}, {}
        first = np.concatenate(([True], docs[1:] != docs[:-1]))
        docs, datasets = docs[first], datasets[first]
        counts = np.bincount(datasets, minlength=len(self._dataset_names))
        order = self._in_order(docs, seed)[offset : offset + limit]
        # Community names are unique per owner only, so one label may span positions.
        # A closed benchmark counts until the rebuild its notice starts, like a dataset.
        by_name: dict[str, int] = {}
        for position in np.flatnonzero(counts):
            name = self._dataset_names[position]
            by_name[name] = by_name.get(name, 0) + int(counts[position])
        return (
            by_name,
            {
                UUID(bytes=self._task_ids[docs[position]].tobytes()): (
                    self._dataset_names[datasets[position]]
                )
                for position in order
            },
        )


class _OnePass:
    """Runs *work* now, or once more after the running pass; only a failure waits."""

    def __init__(self, work: Callable[[], Awaitable[None]], name: str) -> None:
        """Start idle."""
        self._work = work
        self._name = name
        self._task: asyncio.Task[None] | None = None
        self._again = False

    def wake(self) -> None:
        """Start a pass, or mark the running one to repeat when it ends."""
        if self._task is not None and not self._task.done():
            self._again = True
            return
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        """Repeat until a pass succeeds with no wake during it."""
        failures = 0
        while True:
            self._again = False
            try:
                await self._work()
            except Exception:
                logger.warning("catalog search: %s failed", self._name, exc_info=True)
                await asyncio.sleep(
                    _RETRY_DELAYS[min(failures, len(_RETRY_DELAYS) - 1)]
                )
                failures += 1
                continue
            if not self._again:
                return

    async def close(self) -> None:
        """Cancel a running pass and wait for it."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


class CatalogSearchHolder:
    """Keeps this process on the newest stored version and asks for a build when the
    catalog changes; a swap replaces one reference, so running searches finish."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        storage: ObjectStorage,
        root: Path,
        ask_for_build: Callable[[], Awaitable[None]],
        build_owed: Callable[[], Awaitable[bool]],
    ) -> None:
        """*root* holds the extracted copies and nothing else writes there, so what an
        earlier process left goes now, before any notice can start a load."""
        shutil.rmtree(root, ignore_errors=True)
        self._sessionmaker = sessionmaker
        self._storage = storage
        self._root = root
        self._build_owed = build_owed
        self.index: CatalogIndex | None = None
        self._loading = asyncio.Lock()
        self._loader = _OnePass(self._load, "loading the index")
        self._checker = _OnePass(self._ask_if_owed, "checking for an owed build")
        self._asker = _OnePass(ask_for_build, "asking for a build")

    async def start(self) -> None:
        """API start: load what is stored, then ask for a build if one is owed, because
        a notice sent while no API was up is gone."""
        try:
            await self._load()
        except Exception:
            logger.warning("catalog search: first load failed", exc_info=True)
            self._loader.wake()
        self._checker.wake()

    def receive_ready(
        self, _connection: Any, _process_id: int, _channel: str, _payload: str
    ) -> None:
        """A new version was stored: swap to it."""
        self._loader.wake()

    def receive_changed(
        self, _connection: Any, _process_id: int, _channel: str, _payload: str
    ) -> None:
        """The catalog changed: ask for a build."""
        self._asker.wake()

    def resync(self) -> None:
        """LISTEN reconnected, so either notice may have been lost meanwhile."""
        self._loader.wake()
        self._checker.wake()

    async def _ask_if_owed(self) -> None:
        """Ask for a build when the stored rows say one is owed."""
        if await self._build_owed():
            self._asker.wake()

    async def _load(self) -> None:
        """One load at a time, so a slow one cannot put an older version back."""
        async with self._loading:
            await self._load_newest()

    async def _load_newest(self) -> None:
        """Extract and open the newest version unless this process already serves it."""
        async with self._sessionmaker() as session:
            digest = await session.scalar(
                sa.select(CatalogSearchIndexVersion.digest)
                .order_by(CatalogSearchIndexVersion.built_at.desc())
                .limit(1)
            )
        if digest is None or (self.index is not None and self.index.digest == digest):
            return
        target = self._root / uuid4().hex
        target.mkdir(parents=True)
        try:
            await self._storage.extract_dir(digest, target)
            fresh = await asyncio.to_thread(CatalogIndex, target, digest)
        except BaseException:
            await asyncio.to_thread(shutil.rmtree, target, True)
            raise
        previous, self.index = self.index, fresh
        if previous is not None:
            await asyncio.to_thread(shutil.rmtree, previous.path, True)

    async def close(self) -> None:
        """Shutdown: stop any running pass."""
        await self._loader.close()
        await self._checker.close()
        await self._asker.close()


_holder: CatalogSearchHolder | None = None


def set_catalog_search(holder: CatalogSearchHolder | None) -> None:
    """Name the holder this process serves from; shutdown clears it."""
    global _holder  # noqa: PLW0603
    _holder = holder


def _current() -> CatalogIndex:
    """The index to serve from, or the 503 that says there is none."""
    if _holder is None or _holder.index is None:
        raise CatalogSearchUnavailable()
    return _holder.index


async def matching_task_ids(query: CatalogQuery) -> list[UUID]:
    """The tasks *query* finds, off the event loop."""
    return await asyncio.to_thread(_current().task_ids, query)


async def dataset_counts(query: CatalogQuery) -> dict[UUID, int]:
    """How many found tasks each benchmark holds, off the event loop."""
    return await asyncio.to_thread(_current().dataset_counts, query)


async def page_of_matches(
    query: CatalogQuery,
    benchmarks: Sequence[str],
    *,
    seed: str,
    limit: int,
    offset: int,
) -> tuple[dict[str, int], dict[UUID, str]]:
    """Counts per benchmark and one ordered page, off the event loop."""
    return await asyncio.to_thread(
        _current().page, query, benchmarks, seed=seed, limit=limit, offset=offset
    )
