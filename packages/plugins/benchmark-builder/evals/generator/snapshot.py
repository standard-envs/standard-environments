"""Freeze a sample of the public catalog for the evals, through the app's own reads.

Every fact comes from the function that answers it in production: each row is `_task_row` over
`search_catalog`, each taxonomy match `taxonomy_match`, each admission `admitted_by_columns`, and
each text the files `read_task` opens. So what the sidecar serves is what the app would say.
Every read_task needs its text, and a task's bundle is capped, so the catalog is a fixed sample of
each benchmark (bundle.toml). Run once per snapshot from a checkout holding the root `.env`. It
writes `snapshot/catalog.sqlite` (gitignored) and stores it in the content store, named by the
committed `snapshot.cas.toml`.

    uv run python packages/plugins/benchmark-builder/evals/generator/snapshot.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import tomllib
import zlib
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi.encoders import jsonable_encoder
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import session_scope
from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask as Membership
from ge_api.db.tables import Task, TaskMetadataDocument, TaskTaxonomyAssignment
from ge_api.db.tables.task_metadata import SEARCH_TEXT
from ge_api.services.benchmark_builder_tools import BuilderTools, _task_row
from ge_api.services.dataset_filters import current_publication_ids, taxonomy_match
from ge_api.services.dataset_reads import list_publications
from ge_api.services.run_admission import admitted_by_columns
from ge_api.services.task_catalog_search import (
    LIMIT_COLUMNS,
    CatalogFilters,
    _members,
    search_catalog,
)
from ge_api.services.task_tree import (
    TaskFileNotFound,
    TaskFileTooLarge,
    TaskFileUnsupported,
    TaskTreeUnavailable,
    read_manifest,
    read_manifest_file,
)
from ge_cli_core.harbor.task_instruction import resolve_instruction_path
from ge_core.adapters.factory import build_object_storage
from ge_core.bundle import admission_view
from ge_core.config import get_settings
from ge_core.layer_manifest import CONTENT_TYPE, encode_layer_manifest
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import file_entry
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

HERE = Path(__file__).resolve().parent
LOCAL = HERE / "snapshot"
POINTER = HERE / "snapshot.cas.toml"
#: Rows read from the database at a time, and bundles read from storage at once.
PAGE = 500
READERS = 8
#: Past any catalog's count of benchmarks, so one read lists them all.
PUBLICATIONS = 100_000

SCHEMA = """
create table tasks(
  task_id text primary key, digest text not null, name text not null, title text not null,
  row text not null, haystack text not null, terms text not null, assigned text not null,
  limits text not null, no_required_keys integer not null, admitted integer not null,
  benchmarks text not null, bundled integer not null, instruction_path text, instruction blob,
  task_toml blob, search_text text, document blob
);
create table benchmarks(
  name text primary key, version text, description text, task_count integer not null,
  scored_run_count integer not null, haystack text not null, rank integer not null
);
create table meta(key text primary key, value text not null);
"""


async def sampled(session: AsyncSession, per_benchmark: int, seed: str) -> list[UUID]:
    """A fixed sample of each current dataset benchmark, chosen by a hash of the id and
    *seed*; dataset names are free text, so membership, not a label, keeps Community out."""
    names = tuple(
        await session.scalars(sa.select(Publication.name).where(Publication.dataset_id.in_(current_publication_ids())))
    )
    if not names:
        return []
    hits = _members(CatalogFilters(include_not_runnable=True, benchmarks=names)).subquery()
    rank = sa.func.md5(sa.func.concat(sa.cast(hits.c.task_id, sa.Text), seed))
    position = sa.func.row_number().over(partition_by=hits.c.benchmark, order_by=rank)
    # Review (PR 3001): a Community hit can land in a dataset's partition only when that
    # dataset is named like its label, which no publication name is (see `_members`).
    dataset_members = sa.select(Membership.task_id).where(Membership.dataset_id.in_(current_publication_ids()))
    numbered = (
        sa.select(hits.c.task_id, position.label("position")).where(hits.c.task_id.in_(dataset_members)).subquery()
    )
    rows = await session.scalars(sa.select(numbered.c.task_id).where(numbered.c.position <= per_benchmark))
    return sorted(rows)


def _ids(task_ids: list[UUID]) -> sa.BindParameter:
    """One array parameter: a list past 32,767 ids would break one bind per id."""
    return sa.bindparam("ids", task_ids, type_=ARRAY(sa.Uuid))


async def matched_terms(session: AsyncSession, task_ids: list[UUID]) -> dict[UUID, dict[str, list[str]]]:
    """Each task's keys by axis, asked of `taxonomy_match` a term at a time."""
    found: dict[UUID, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for axis in TaxonomyAxis:
        for term in TAXONOMY_REGISTRY.terms_for(axis):
            rows = await session.scalars(
                sa.select(Task.task_id).where(
                    Task.task_id == sa.any_(_ids(task_ids)),
                    taxonomy_match(axis, (term.key,)),
                )
            )
            for task_id in rows:
                found[task_id][axis.value].append(term.key)
    return found


async def assigned_terms(session: AsyncSession, task_ids: list[UUID]) -> dict[UUID, list[str]]:
    """Each task's assignments in the current taxonomy, as `axis/key`."""
    rows = await session.execute(
        sa.select(
            TaskTaxonomyAssignment.task_id,
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.term_key,
        ).where(
            TaskTaxonomyAssignment.task_id == sa.any_(_ids(task_ids)),
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        )
    )
    found: dict[UUID, list[str]] = defaultdict(list)
    for task_id, axis, key in rows.tuples():
        found[task_id].append(f"{axis}/{key}")
    return found


async def memberships(session: AsyncSession, task_ids: list[UUID]) -> dict[UUID, list[str]]:
    """The current benchmarks each task belongs to, by name."""
    rows = await session.execute(
        sa.select(Task.task_id, Publication.name)
        .join(
            Membership,
            sa.and_(Membership.task_id == Task.task_id, Membership.task_digest == Task.digest),
        )
        .join(Publication, Publication.dataset_id == Membership.dataset_id)
        .where(
            Publication.dataset_id.in_(current_publication_ids()),
            Task.task_id == sa.any_(_ids(task_ids)),
        )
    )
    found: dict[UUID, set[str]] = defaultdict(set)
    for task_id, name in rows.tuples():
        found[task_id].add(name)
    return {task_id: sorted(names) for task_id, names in found.items()}


async def column_facts(session: AsyncSession, task_ids: list[UUID]) -> dict[UUID, dict[str, Any]]:
    """Each task's bounds, keylessness and admission, by the expressions search uses."""
    rows = await session.execute(
        sa.select(
            Task.task_id,
            admitted_by_columns().label("admitted"),
            (sa.func.cardinality(Task.declared_env_names) == 0).label("no_required_keys"),
            *[column.label(name) for name, column in LIMIT_COLUMNS.items()],
        ).where(Task.task_id == sa.any_(_ids(task_ids)))
    )
    return {
        row.task_id: {
            "admitted": bool(row.admitted),
            "no_required_keys": bool(row.no_required_keys),
            "limits": {name: getattr(row, name) for name in LIMIT_COLUMNS},
        }
        for row in rows
    }


async def search_texts(session: AsyncSession, task_ids: list[UUID]) -> dict[UUID, str]:
    """Each task's grep text, by the column's own expression, so no migration need come first."""
    rows = await session.execute(
        sa.select(TaskMetadataDocument.task_id, sa.literal_column(SEARCH_TEXT)).where(
            TaskMetadataDocument.task_id == sa.any_(_ids(task_ids))
        )
    )
    return {task_id: text for task_id, text in rows.tuples()}


def haystack(task: Task, search_text: str | None) -> str:
    """Every text column the builder's search reads and each metadata value, folded."""
    tags = " ".join(task.tags or ())
    columns = (task.name, task.title, task.summary, task.domain, task.category, tags)
    values = [line.partition(": ")[2] for line in (search_text or "").split("\n")]
    return "\n".join(column or "" for column in (*columns, *values)).casefold()


async def read_texts(storage: ObjectStorage, digest: str | None) -> tuple[str | None, bytes | None, bytes | None]:
    """The first instruction's path and text and `task.toml`, as `read_task` opens them."""
    if digest is None:
        return None, None, None
    try:
        async with admission_view(storage, digest) as root:
            found = resolve_instruction_path(root)
        if found is None:
            return None, None, None
        path = found.as_posix()
        entries = await read_manifest(storage, digest)
        instruction = (await read_manifest_file(storage, entries, path)).content
        toml = (await read_manifest_file(storage, entries, "task.toml")).content
    except (TaskFileNotFound, TaskFileUnsupported, TaskFileTooLarge, TaskTreeUnavailable):
        return None, None, None
    return path, zlib.compress(instruction.encode()), zlib.compress(toml.encode())


def _batches(items: list[UUID], size: int) -> Iterable[list[UUID]]:
    """*items* in runs of at most *size*."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def _write_page(session: AsyncSession, storage: ObjectStorage, db: sqlite3.Connection, ids: list[UUID]) -> None:
    """Freeze one page of tasks."""
    page = await search_catalog(
        session,
        CatalogFilters(include_not_runnable=True, task_ids=tuple(ids)),
        seed="snapshot",
        limit=len(ids),
        offset=0,
    )
    terms = await matched_terms(session, ids)
    assigned = await assigned_terms(session, ids)
    benchmarks = await memberships(session, ids)
    facts = await column_facts(session, ids)
    texts_to_grep = await search_texts(session, ids)
    gate = asyncio.Semaphore(READERS)

    async def texts(digest: str | None) -> tuple[str | None, bytes | None, bytes | None]:
        """One task's text, a few at a time."""
        async with gate:
            return await read_texts(storage, digest)

    read = await asyncio.gather(*(texts(row.task.archive_digest) for row in page.rows))
    for row, (path, instruction, toml) in zip(page.rows, read, strict=True):
        task = row.task
        fact = facts[task.task_id]
        search_text = texts_to_grep.get(task.task_id)
        db.execute(
            "insert into tasks values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(task.task_id),
                task.digest,
                task.qualified_name,
                task.title,
                json.dumps(jsonable_encoder(_task_row(row))),
                haystack(task, search_text),
                json.dumps(terms.get(task.task_id, {})),
                json.dumps(assigned.get(task.task_id, [])),
                json.dumps(fact["limits"]),
                int(fact["no_required_keys"]),
                int(fact["admitted"]),
                json.dumps(benchmarks[task.task_id]),
                int(task.archive_digest is not None),
                path,
                instruction,
                toml,
                search_text,
                zlib.compress(json.dumps(row.metadata).encode()) if row.metadata else None,
            ),
        )
    db.commit()


async def _write_benchmarks(session: AsyncSession, db: sqlite3.Connection) -> None:
    """Every benchmark the sample holds, in the listing's own order."""
    counts: dict[str, int] = defaultdict(int)
    for (names,) in db.execute("select benchmarks from tasks"):
        for name in json.loads(names):
            counts[name] += 1
    rows = (await list_publications(session, None, limit=PUBLICATIONS, offset=0)).rows
    for rank, row in enumerate(rows):
        name = row.publication.name
        if name not in counts:
            continue
        text = "\n".join((name, row.dataset.org or "", row.dataset.description or ""))
        db.execute(
            "insert into benchmarks values (?,?,?,?,?,?,?)",
            (
                name,
                row.publication.version,
                row.dataset.description,
                counts[name],
                row.scored_run_count,
                text.casefold(),
                rank,
            ),
        )
    db.commit()


async def freeze(session: AsyncSession, storage: ObjectStorage, out: Path, *, per_benchmark: int, seed: str) -> int:
    """Write the frozen catalog to *out*; returns how many tasks it holds."""
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    db = sqlite3.connect(out)
    db.executescript(SCHEMA)
    ids = await sampled(session, per_benchmark, seed)
    for page in _batches(ids, PAGE):
        await _write_page(session, storage, db, page)
        print(f"froze {db.execute('select count(*) from tasks').fetchone()[0]} of {len(ids)}")
    await _write_benchmarks(session, db)
    reader = BuilderTools(session, storage, Principal(user_id="evals", role=Role.ADMIN), None, None)  # type: ignore[arg-type]
    vocabulary = await reader.taxonomy({})
    db.execute("insert into meta values ('taxonomy', ?)", (json.dumps(vocabulary),))
    db.commit()
    db.execute("vacuum")
    db.close()
    return len(ids)


async def store(storage: ObjectStorage, local: Path) -> str:
    """Put the file in the content store; the pointer's manifest digest comes back."""
    entry = file_entry(local.name, local)
    assert entry.digest is not None
    await storage.put_file(local, expected_digest=entry.digest)
    stored = await storage.put_bytes(encode_layer_manifest([entry]), content_type=CONTENT_TYPE)
    return stored.digest


async def run(world: dict[str, Any]) -> None:
    """Freeze the catalog, store it and write the committed pointer."""
    local = LOCAL / world["snapshot"]
    storage = build_object_storage(get_settings())
    async with session_scope() as session:
        held = await freeze(
            session,
            storage,
            local,
            per_benchmark=world["per_benchmark"],
            seed=world["seed"],
        )
    digest = await store(storage, local)
    POINTER.write_text(f'manifest = "{digest}"\nprefix = ""\n', encoding="utf-8")
    print(f"froze {held} tasks, {local.stat().st_size} bytes, manifest {digest}")


def main(argv: list[str] | None = None) -> int:
    """Take a snapshot with the bundle's sample size and seed."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--bundle", type=Path, default=HERE / "bundle.toml")
    args = p.parse_args(argv)
    bundle = tomllib.loads(args.bundle.read_text(encoding="utf-8"))
    asyncio.run(run(bundle["world"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
