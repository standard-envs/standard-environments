"""A stored Analyze board as parts, its only copy, each rewritten only when it changed;
okf/architectures/analyze-board.md, "Stored as parts", lists the split."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import AnalyzeBoardPart, Task, TaskRunReturn, Trial
from ge_api.services.identity import read_principals
from ge_api.services.lock_order import reach
from ge_api.services.run_visibility import counted_trials
from ge_core.ports.identity import Principal

#: The row lists split into parts by the fields one scored trial changes. On APEX one
#: trial rewrites 12 KB of these, against 2.8 MB split by measure and run group.
SPLIT: dict[str, tuple[str, ...]] = {
    "cells": ("config", "task"),
    "task_field": ("task",),
    "tool_names": ("config",),
}
#: The board-wide sections stored apart from the rest, which change less often.
APART = ("tasks",)
#: Team sections split by config key, hashed in `first_view.team_later`.
TEAM_SPLIT: dict[str, tuple[str, ...]] = {
    "team_seats": ("config",),
    "team_seat_tasks": ("config",),
}
_ALL_SPLIT: dict[str, tuple[str, ...]] = {**SPLIT, **TEAM_SPLIT}
REST = "board"


@dataclass(frozen=True)
class Part:
    """One stored part: its name and its content."""

    part: str
    content: Any

    @cached_property
    def digest(self) -> str:
        """The content's hash, taken once: it decides whether a refresh rewrites the
        part, and the board-wide part names it for a part loaded later."""
        text = json.dumps(self.content, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


def _name(*fields: Any) -> str:
    """A part's name: its section and keys, as a JSON array."""
    return json.dumps(list(fields), ensure_ascii=False)


#: The reserved part marking a board stale; its digest is the mark's time. Not part of
#: the document: no split, assemble or refresh touches it, only a mark or a clear.
MARK = _name("stale")
#: The part holding a board's document apart from the split lists: a board without it
#: is a placeholder, not yet built.
BOARD_PART = _name("board")
#: The parts a modern first-view board opens from; `["board"]` already hashes `later`.
VIEW_PARTS = (BOARD_PART, *(_name(section) for section in APART))
#: Page evidence is stored beside board parts, but is not a board document section.
EVIDENCE_NAME = "pageEvidence"
EVIDENCE = _name(EVIDENCE_NAME)[:-1]
#: Each run group's cell means and counts in one part, which a page loads after its
#: first view (ADR-0089). No document section: every document read leaves it out.
VALUES_NAME = "task_values"
VALUES = _name(VALUES_NAME)[:-1]
#: The board-wide part's key for what the first view reads in place of the cells.
FIRST_VIEW = "first_view"
#: The split sections a page loads with the values, after its first view.
LATER = ("task_field", "tool_names")
#: Why a board is marked: scores or removals changed, or its group's definition did.
DATA, DEFINITION = "data", "definition"
#: The weakest mark, a job scored in a run still going: written held, it asks no pass
#: until that run's end marks `DATA`. Changes: (org, name, config digests) per job.
SCORE = "score"
#: The boards a rebuild step found under a score mark, each with its changes: such a
#: board, once built, is held while a run on those tasks is still going.
SCORED: ContextVar[Mapping[UUID, Sequence[tuple[str, str, Sequence[str]]]] | None] = (
    ContextVar("analyze_scored", default=None)
)
#: The boards the running rebuild step held: their score mark stays, so the page says
#: a run is in progress until the run's end sets a data mark.
HELD: ContextVar[set[UUID] | None] = ContextVar("analyze_held", default=None)
#: The trials the running step's pages cover, set by both drivers that store a page with
#: keys: their runs' keys go first, as a page covering a trial with no key has none.
COVERED: ContextVar[set[UUID] | None] = ContextVar("analyze_covered", default=None)


def _values(cells: Iterable[Mapping[str, Any]]) -> dict[str, Part]:
    """Each run group's values part: its tasks, then per measure each task's mean and
    count at the task's place, None where it has no cell."""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for cell in cells:
        groups.setdefault(cell["config"], []).append(cell)
    parts: dict[str, Part] = {}
    for config, own in groups.items():
        # Sorted here, so the database's collation never moves the digest.
        at = {t: i for i, t in enumerate(sorted({cell["task"] for cell in own}))}
        mean: dict[str, list[float | None]] = {}
        n: dict[str, list[int | None]] = {}
        for cell in own:
            key, place = cell["key"], at[cell["task"]]
            if key not in mean:
                mean[key], n[key] = [None] * len(at), [None] * len(at)
            mean[key][place], n[key][place] = cell["mean"], cell["n"]
        content = {"tasks": list(at), "mean": mean, "n": n}
        parts[config] = Part(_name(VALUES_NAME, config), content)
    return parts


def _cell_range(cells: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each measure's cell count, lowest and highest trial value; a cell with no bound
    stands at its mean, as the page reads it."""
    ranges: dict[str, dict[str, Any]] = {}
    for cell in cells:
        low = cell["mean"] if cell["lo"] is None else cell["lo"]
        high = cell["mean"] if cell["hi"] is None else cell["hi"]
        found = ranges.setdefault(cell["key"], {"n": 0, "low": low, "high": high})
        found["n"] += 1
        found["low"], found["high"] = min(found["low"], low), max(found["high"], high)
    return ranges


def _frontier_tasks(mean: Mapping[str, Sequence[float | None]]) -> dict[str, int]:
    """How many tasks one run group has a reward for, and how many of those also have
    each frontier card's measure: the counts a card leaves a group out on."""
    # `analyze_stats` imports this module, so its registry is imported here.
    from ge_api.services.analyze_stats import FRONTIER_MEASURES

    rewards = mean.get("reward", ())
    both = {
        field: sum(
            None not in pair for pair in zip(rewards, mean.get(key, ()), strict=False)
        )
        for field, (key, _) in FRONTIER_MEASURES.items()
    }
    return {"reward": sum(r is not None for r in rewards), **both}


def _split_section(
    rest: dict[str, Any], section: str, fields: tuple[str, ...]
) -> list[Part]:
    """Group a list section by *fields*, leave `[]` in *rest*, and return its parts."""
    runs: dict[tuple[Any, ...], list[Any]] = {}
    for row in rest[section]:
        runs.setdefault(tuple(row[f] for f in fields), []).append(row)
    # Left empty in the rest, so a section with no rows assembles as one.
    rest[section] = []
    return [Part(_name(section, *key), rows) for key, rows in runs.items()]


def split(document: dict[str, Any]) -> list[Part]:
    """*document* as parts, which `assemble` turns back into an equal document, and
    beside them its cells' values parts and first-view figures (ADR-0089)."""
    rest = dict(document)
    parts: list[Part] = []
    later: list[Part] = []
    for section, fields in SPLIT.items():
        if section not in rest:
            continue
        made = _split_section(rest, section, fields)
        parts += made
        if section in LATER:
            later += made
    for section in APART:
        if section in rest:
            parts.append(Part(_name(section), rest.pop(section)))
    team_later: list[Part] = []
    for section, fields in TEAM_SPLIT.items():
        if section not in rest:
            continue
        made = _split_section(rest, section, fields)
        parts += made
        team_later += made
    if "cells" in document:
        values = _values(document["cells"])
        parts += values.values()
        later += values.values()
        first_view: dict[str, Any] = {
            "cell_range": _cell_range(document["cells"]),
            "frontier_tasks": {
                config: _frontier_tasks(part.content["mean"])
                for config, part in values.items()
            },
            "task_values": {config: part.digest for config, part in values.items()},
            # One hash over every part loaded later, so the board-wide part moves
            # whenever one of them does.
            "later": Part("", {part.part: part.digest for part in later}).digest,
        }
        if team_later:
            # Kept separate from `first_view.later` so older clients' `laterDigest`
            # stays valid during rolling deploys (ADR-0111); PR 09 hydrates it.
            first_view["team_later"] = Part(
                "", {part.part: part.digest for part in team_later}
            ).digest
        rest[FIRST_VIEW] = first_view
    parts.append(Part(_name(REST), rest))
    return parts


def _in_document(name: str) -> bool:
    """Whether a stored part is one of the document's: not the mark, nor a values part,
    which repeats what the cells hold."""
    return name != MARK and not name.startswith(VALUES)


def assemble(parts: Iterable[tuple[str, Any]]) -> dict[str, Any]:
    """The document a board's (name, content) parts were split from, each split
    section's rows in part-name order."""
    document: dict[str, Any] = {}
    split_rows: dict[str, list[tuple[str, list[Any]]]] = {}
    for name, content in parts:
        if not _in_document(name):
            continue
        section = json.loads(name)[0]
        if section == REST:
            document.update({k: v for k, v in content.items() if k != FIRST_VIEW})
        elif section in _ALL_SPLIT:
            split_rows.setdefault(section, []).append((name, content))
        else:
            document[section] = content
    for section, named in split_rows.items():
        document[section] = [row for _, rows in sorted(named) for row in rows]
    return document


def assemble_text(
    parts: Iterable[tuple[str, str]],
    edit: Callable[[list[Any], str], str],
    edit_rest: Callable[[dict[str, Any]], dict[str, Any]],
) -> str:
    """`assemble`'s document as JSON text spliced from the parts' stored texts, each
    edited by `edit` given its name's fields, the board-wide part by `edit_rest`."""
    rest: dict[str, Any] = {}
    sections: dict[str, list[tuple[str, str]]] = {}
    for name, text in parts:
        if not _in_document(name):
            continue
        key = json.loads(name)
        if key[0] == REST:
            rest = json.loads(text)
        else:
            sections.setdefault(key[0], []).append((name, edit(key, text)))
    # The rest keeps an empty list per split section; one with parts drops it, so no
    # key repeats.
    left_out = {*sections, FIRST_VIEW}
    rest = edit_rest({k: v for k, v in rest.items() if k not in left_out})
    members = [json.dumps(rest, separators=(",", ":"))[1:-1]]
    for section, named in sections.items():
        if section in _ALL_SPLIT:
            rows = ",".join(text[1:-1] for _, text in sorted(named) if text != "[]")
            members.append(f"{json.dumps(section)}:[{rows}]")
        else:
            members.append(f"{json.dumps(section)}:{named[-1][1]}")
    return "{" + ",".join(m for m in members if m) + "}"


async def _stored_digests(session: AsyncSession, board_id: UUID) -> dict[str, str]:
    """A board's stored parts and their digests, the mark left out."""
    return dict(
        (
            await session.execute(
                sa.select(AnalyzeBoardPart.part, AnalyzeBoardPart.digest).where(
                    AnalyzeBoardPart.board_id == board_id,
                    AnalyzeBoardPart.part != MARK,
                    ~AnalyzeBoardPart.part.startswith(EVIDENCE, autoescape=True),
                )
            )
        )
        .tuples()
        .all()
    )


async def _write_parts(
    session: AsyncSession,
    board_id: UUID,
    stored: Mapping[str, str],
    parts: Sequence[Part],
    gone: Collection[str],
) -> int:
    """Delete the *gone* parts and write each of *parts* whose content is not the one
    *stored*; returns how many it wrote or deleted."""
    if gone:
        await session.execute(
            sa.delete(AnalyzeBoardPart).where(
                AnalyzeBoardPart.board_id == board_id,
                AnalyzeBoardPart.part.in_(sorted(gone)),
            )
        )
    changed = [p for p in parts if stored.get(p.part) != p.digest]
    for part in changed:
        # The table's own column names: the `content` attribute is the `value` column.
        statement = insert(cast(sa.Table, AnalyzeBoardPart.__table__)).values(
            board_id=board_id, part=part.part, digest=part.digest, value=part.content
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["board_id", "part"],
                set_={
                    "digest": statement.excluded.digest,
                    "value": statement.excluded.value,
                },
            )
        )
    return len(changed) + len(gone)


async def store_parts(
    session: AsyncSession, board_id: UUID, document: dict[str, Any]
) -> int:
    """Store *document* as *board_id*'s parts: write each part whose content changed,
    delete the parts it no longer has; returns how many it wrote or deleted."""
    parts = split(document)
    stored = await _stored_digests(session, board_id)
    gone = set(stored) - {p.part for p in parts}
    return await _write_parts(session, board_id, stored, parts, gone)


def document_parts(
    board_ids: Sequence[UUID] | sa.Select[Any] | sa.CompoundSelect[Any],
    prefixes: Sequence[Sequence[str]],
    *columns: Any,
) -> sa.Select[Any]:
    """The *columns* of these boards' document parts, as `read_documents` reads them: no
    mark, page evidence or values part, and only those *prefixes* name when given."""
    query = sa.select(AnalyzeBoardPart.board_id, AnalyzeBoardPart.part, *columns).where(
        AnalyzeBoardPart.board_id.in_(
            list(board_ids) if isinstance(board_ids, Sequence) else board_ids
        ),
        AnalyzeBoardPart.part != MARK,
        ~AnalyzeBoardPart.part.startswith(EVIDENCE, autoescape=True),
        ~AnalyzeBoardPart.part.startswith(VALUES, autoescape=True),
    )
    if prefixes:
        # A name less its closing bracket keeps its closing quote: ("cells",) matches
        # every ["cells", ...] part and no section whose name only starts with "cells".
        heads = [_name(*fields)[:-1] for fields in (*prefixes, (REST,))]
        query = query.where(
            sa.or_(*(AnalyzeBoardPart.part.startswith(h) for h in heads))
        )
    return query


async def read_documents(
    session: AsyncSession,
    board_ids: Sequence[UUID],
    prefixes: Sequence[Sequence[str]] = (),
) -> dict[UUID, dict[str, Any]]:
    """Each board's document from its parts (only parts whose names start with these
    fields, and the board-wide rest, when named); a board with none is left out."""
    query = document_parts(board_ids, prefixes, AnalyzeBoardPart.content)
    grouped: dict[UUID, list[tuple[str, Any]]] = {}
    for board_id, name, content in await session.execute(query):
        grouped.setdefault(board_id, []).append((name, content))
    return {board_id: assemble(parts) for board_id, parts in grouped.items()}


async def read_texts(
    session: AsyncSession, board_ids: Sequence[UUID]
) -> dict[UUID, list[tuple[str, str]]]:
    """Each board's document parts as (name, stored JSON text), never parsed, for
    `assemble_text`; a board with none is left out."""
    query = document_parts(board_ids, (), sa.cast(AnalyzeBoardPart.content, sa.Text))
    grouped: dict[UUID, list[tuple[str, str]]] = {}
    for board_id, name, text in await session.execute(query):
        grouped.setdefault(board_id, []).append((name, text))
    return grouped


async def read_documents_digested(
    session: AsyncSession,
    board_ids: Sequence[UUID],
    prefixes: Sequence[Sequence[str]] = (),
) -> tuple[dict[UUID, dict[str, Any]], dict[tuple[UUID, str], str]]:
    """`read_documents` and the digest of each part it read, from one statement, so a
    later `read_digests` tells whether any of those parts moved."""
    query = document_parts(
        board_ids, prefixes, AnalyzeBoardPart.digest, AnalyzeBoardPart.content
    )
    grouped: dict[UUID, list[tuple[str, Any]]] = {}
    digests: dict[tuple[UUID, str], str] = {}
    for board_id, name, digest, content in await session.execute(query):
        grouped.setdefault(board_id, []).append((name, content))
        digests[(board_id, name)] = digest
    return {b: assemble(parts) for b, parts in grouped.items()}, digests


async def read_digests(
    session: AsyncSession,
    board_ids: Sequence[UUID],
    prefixes: Sequence[Sequence[str]] = (),
) -> dict[tuple[UUID, str], str]:
    """The digest of each part `read_documents_digested` reads for these arguments."""
    query = document_parts(board_ids, prefixes, AnalyzeBoardPart.digest)
    return {
        (board_id, name): digest
        for board_id, name, digest in await session.execute(query)
    }


async def read_groups(
    session: AsyncSession, board_ids: Sequence[UUID]
) -> dict[UUID, dict[str, Any]]:
    """Each board's `group` entry, from its board-wide part read whole."""
    rows = await session.execute(
        sa.select(AnalyzeBoardPart.board_id, AnalyzeBoardPart.content).where(
            AnalyzeBoardPart.board_id.in_(list(board_ids)),
            AnalyzeBoardPart.part == _name(REST),
        )
    )
    return {board_id: rest.get("group") or {} for board_id, rest in rows}


async def read_document(session: AsyncSession, board_id: UUID) -> dict[str, Any]:
    """One board's whole document, assembled from its parts."""
    return (await read_documents(session, [board_id])).get(board_id, {})


def serves_stored_page(why: str | None) -> bool:
    """Whether a leaderboard page stored under a mark of this kind may still be served:
    a definition mark means the saved group changed, so its old page reads live."""
    return why != DEFINITION


def _gathered(changes: Any, value: Any) -> Any:
    """A mark's gathered changes as SQL: its `changes` column, then any an older
    release left in its published value."""
    empty = sa.text("'[]'::jsonb")
    return sa.func.coalesce(changes, empty).op("||")(
        sa.func.coalesce(value["changes"], empty)
    )


def _families(changes: Any) -> Any:
    """Gathered changes as SQL cut to one entry per task family, its digests dropped."""
    empty = sa.text("'[]'::jsonb")
    each = sa.func.jsonb_array_elements(changes).column_valued("change")
    org, name = (each.op("->")(sa.literal_column(at)) for at in ("0", "1"))
    family = sa.func.jsonb_build_array(org, name, empty)
    kept = sa.func.coalesce(sa.func.jsonb_agg(sa.distinct(family)), empty)
    return sa.select(kept).scalar_subquery()


@dataclass
class _ChangeReads:
    """What one change has read: its trial ids, and each builder's answer per view."""

    trials: list[UUID] | None = None
    counts: dict[tuple[str | None, frozenset[tuple[str, str]] | None], bool] = field(
        default_factory=dict
    )
    principals: dict[str, Principal | None] = field(default_factory=dict)


class CountedBy:
    """Which board builders may count a trial of one change's *jobs*: an account id, or
    None for the community pool a public board is built from; each read once."""

    def __init__(self, jobs: Iterable[UUID]) -> None:
        """Remember the change's jobs; nothing is read until a builder is asked."""
        self.jobs = sorted(set(jobs))
        self.families: frozenset[tuple[str, str]] | None = None
        # Shared by every `on` view of this change, so each read runs once.
        self._cache = _ChangeReads()

    def on(self, families: Collection[tuple[str, str]]) -> CountedBy:
        """This change as boards holding *families* see it, within any families already
        held: only its trials on them or on a returned fork of one count."""
        view = copy.copy(self)
        narrowed = frozenset(families)
        view.families = narrowed if self.families is None else self.families & narrowed
        return view

    async def stored_on(self, session: AsyncSession, table: Any) -> Any:
        """A filter on a stored board *table*: the row stores a trial of these jobs, so
        its readers already read it and a change to its privacy must reach it."""
        # Review (#1830, a subquery instead of this id list) kept: the list is read once
        # per change and shared by every table, and Evidence rule 4 asks for a measured
        # slow drain before an optimization; none is recorded.
        if self._cache.trials is None:
            self._cache.trials = sorted(
                await session.scalars(
                    sa.select(Trial.trial_id).where(
                        Trial.job_id == sa.any_(uuid_array(self.jobs))
                    )
                )
            )
        if not self._cache.trials:
            return sa.false()
        trials = uuid_array(self._cache.trials)
        stored = [table.trial_ids.op("&&")(trials)]
        if hasattr(table, "page_trial_ids"):
            stored.append(table.page_trial_ids.op("&&")(trials))
        return sa.or_(*stored)

    async def __call__(self, session: AsyncSession, builder: str | None) -> bool:
        """Whether a board built as *builder* may count a trial of these jobs; a gone
        account counts nothing, since its board stores nothing."""
        await CountedBy.read_all(session, [(self, builder)])
        return self._cache.counts[(builder, self.families)]

    @staticmethod
    async def read_all(
        session: AsyncSession, asks: Iterable[tuple[CountedBy | None, str | None]]
    ) -> None:
        """Answer each (view, builder) not yet read: per change, one read of its
        builders' accounts, then one statement per builder of those that count."""
        changes: dict[
            int, dict[tuple[str | None, frozenset[tuple[str, str]] | None], CountedBy]
        ] = {}
        for view, builder in asks:
            if view is None or (key := (builder, view.families)) in view._cache.counts:
                continue
            if not view.jobs or view.families == frozenset():
                view._cache.counts[key] = False
            else:
                # Each change keeps its own answers, so two changes asked together
                # never share one.
                changes.setdefault(id(view._cache), {}).setdefault(key, view)
        for missing in changes.values():
            await CountedBy._read_change(session, missing)

    @staticmethod
    async def _read_change(
        session: AsyncSession,
        missing: Mapping[
            tuple[str | None, frozenset[tuple[str, str]] | None], CountedBy
        ],
    ) -> None:
        """Answer a change's unread keys: one account read, then one statement per
        builder, its keys bound as arrays."""
        view = next(iter(missing.values()))
        cache = view._cache
        # A change's views share its jobs, so one bind serves every key.
        jobs = Trial.job_id == sa.any_(uuid_array(view.jobs))
        # Review (#2716, a tombstone committing after this read) kept: a mark only asks
        # for a rebuild and carries no trial, and every rebuild reads its account again
        # and stores nothing for a gone one (`_refresh_benchmark_group`,
        # `_refresh_dataset_group`, the model-setup build).
        unread = {b for b, _ in missing if b is not None and b not in cache.principals}
        if unread:
            found = await read_principals(session, unread)
            cache.principals.update({b: found.get(b) for b in unread})
        keys: list[tuple[str | None, frozenset[tuple[str, str]] | None]] = []
        # Each builder's keys, by index: those holding every family, and the rows of
        # (index, org, name) for those holding some.
        every: dict[str | None, list[int]] = {}
        some: dict[str | None, list[tuple[int, str, str]]] = {}
        for builder, families in missing:
            if builder is not None and cache.principals[builder] is None:
                # A gone account counts nothing, since its board stores nothing.
                cache.counts[builder, families] = False
                continue
            i = len(keys)
            keys.append((builder, families))
            if families is None:
                every.setdefault(builder, []).append(i)
            else:
                some.setdefault(builder, []).extend((i, o, n) for o, n in families)
        if not keys:
            return
        # One execution per builder, in order, on this session's connection: its keys
        # go in as rows of three array binds, so no count of them meets a bind limit.
        answered: set[int] = set()
        for builder in dict.fromkeys(b for b, _ in keys):
            principal = None if builder is None else cache.principals[builder]
            counted = sa.and_(jobs, counted_trials(principal))
            arms: list[sa.Select[tuple[int]]] = []
            if builder in every:
                listed = sa.func.unnest(
                    sa.literal(every[builder], sa.ARRAY(sa.Integer))
                )
                arms.append(sa.select(listed).where(sa.exists().where(counted)))
            if builder in some:
                rows = some[builder]
                keyed = (
                    sa.func.unnest(
                        sa.literal([i for i, _, _ in rows], sa.ARRAY(sa.Integer)),
                        text_array(o for _, o, _ in rows),
                        text_array(n for _, _, n in rows),
                    )
                    .table_valued(
                        sa.column("i", sa.Integer),
                        sa.column("org", sa.Text),
                        sa.column("name", sa.Text),
                    )
                    .render_derived(name="keyed")
                )
                ran = _counted_families(counted)
                on = sa.and_(ran.c.org == keyed.c.org, ran.c.name == keyed.c.name)
                arms.append(sa.select(keyed.c.i).distinct().join_from(keyed, ran, on))
            if arms:
                sent = await session.scalars(sa.union_all(*arms))
                answered |= set(sent.all())
        cache.counts.update({key: i in answered for i, key in enumerate(keys)})


def _counted_families(counted: sa.ColumnElement[bool]) -> sa.Subquery:
    """The families the *counted* trials ran on, a returned fork's under its parent too,
    so a board's holder counts it: one union per builder, joined to its keys."""
    own = aliased(Task)
    return sa.union(
        sa.select(own.org.label("org"), own.name.label("name"))
        .select_from(Trial)
        .join(own, own.task_id == Trial.task_id)
        .where(counted),
        sa.select(TaskRunReturn.parent_org, TaskRunReturn.parent_name)
        .select_from(Trial)
        .join(TaskRunReturn, TaskRunReturn.fork_task_id == Trial.task_id)
        .where(counted),
    ).subquery("ran")


async def mark_boards(
    session: AsyncSession,
    board_ids: Iterable[UUID],
    why: str = DATA,
    changes: Iterable[tuple[str, str, Iterable[str]]] = (),
) -> None:
    """Mark these boards stale; a mark is never weakened (definition, data, score), and
    a score mark is written held, as only a going run writes one and its end asks."""
    reach(session, "marks")
    # Zero publishes `value` to the board's readers and never `changes`, whose digests
    # can name a run those readers may not see.
    scored = [[org, name, sorted(found)] for org, name, found in changes]
    ids = sorted(set(board_ids))
    if not ids:
        return
    # One array bind for every board, inserted in sorted order as the row locks need.
    given = (
        sa.func.unnest(uuid_array(ids))
        .table_valued(sa.column("board_id", sa.Uuid), with_ordinality="n")
        .render_derived(name="given")
    )
    value = {"why": why, "held": True} if why == SCORE else {"why": why}
    rows = sa.select(
        given.c.board_id,
        sa.literal(MARK),
        sa.cast(sa.func.clock_timestamp(), sa.Text),
        sa.literal(value, JSONB),
        sa.literal(scored, JSONB) if why == SCORE else sa.null(),
    ).order_by(given.c.n)
    statement = insert(cast(sa.Table, AnalyzeBoardPart.__table__)).from_select(
        ["board_id", "part", "digest", "value", "changes"], rows
    )
    table = statement.table
    kept, given = table.c.value["why"].astext, statement.excluded.value["why"].astext
    held = _gathered(table.c.changes, table.c.value)
    # A stronger mark keeps its `why`, minus `changes` an older release stored in it.
    plain = table.c.value.op("-")(sa.literal_column("'changes'")).op("-")(
        sa.literal_column("'held'")
    )
    # A score over a score mark keeps it held, its changes one per task family as
    # `hold_mark` cuts them: the mark lasts its run, so it must not grow per score.
    # Review (this turns `clear_mark`'s owed score mark held) does not hold: each score
    # a mark holds came from a run still going, whose end marks the board `data` and
    # asks, so those scores wait for their own run's end, as a going run's scores do.
    rescored = sa.and_(given == SCORE, kept == SCORE)
    # A score under a stronger mark keeps its digest, so the whole build that mark asks
    # for can still clear it (2026-11-12: two busy boards never left whole builds).
    under_stronger = sa.and_(given == SCORE, kept != SCORE)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["board_id", "part"],
            set_={
                "digest": sa.case(
                    (under_stronger, table.c.digest), else_=statement.excluded.digest
                ),
                "value": sa.case(
                    (rescored, statement.excluded.value),
                    (sa.or_(given == SCORE, kept == DEFINITION), plain),
                    else_=statement.excluded.value,
                ),
                "changes": sa.case(
                    (rescored, _families(held.op("||")(statement.excluded.changes))),
                    (given == SCORE, held.op("||")(statement.excluded.changes)),
                    (kept == DEFINITION, held),
                    else_=sa.null(),
                ),
            },
        )
    )
    if why == DEFINITION:
        # `page_keys` reads this module's mark names, so it is imported here.
        from ge_api.services.page_keys import drop_page_keys

        # A changed definition takes the stored page from every reader in this commit,
        # with an ask for a key a write in flight lands; `clear_mark` keys it again.
        await drop_page_keys(session, ids)


async def marks_of(
    session: AsyncSession, board_ids: Sequence[UUID], owed: bool = False
) -> dict[UUID, tuple[str, str]]:
    """Each marked board's mark as (digest, why); *owed* keeps only marks owing a pass,
    and an unmarked board is left out."""
    rows = await session.execute(
        sa.select(
            AnalyzeBoardPart.board_id, AnalyzeBoardPart.digest, AnalyzeBoardPart.content
        ).where(
            AnalyzeBoardPart.board_id == sa.any_(uuid_array(board_ids)),
            AnalyzeBoardPart.part == MARK,
            OWED if owed else sa.true(),
        )
    )
    return {b: (digest, (value or {}).get("why", DATA)) for b, digest, value in rows}


async def lock_marks(session: AsyncSession, board_ids: Sequence[UUID]) -> None:
    """Hold these boards' mark rows until the commit, in the order `mark_boards` writes
    them; a board with no mark has no row to hold, and its rebuild settles none."""
    await session.execute(
        sa.select(AnalyzeBoardPart.board_id)
        .where(
            AnalyzeBoardPart.board_id == sa.any_(uuid_array(board_ids)),
            AnalyzeBoardPart.part == MARK,
        )
        .order_by(AnalyzeBoardPart.board_id)
        .with_for_update()
    )


async def scored_changes(
    session: AsyncSession, board_ids: Sequence[UUID]
) -> dict[UUID, list[tuple[str, str, list[str]]]]:
    """The changes of each board whose mark is a score mark; any other board is left
    out, and takes a full build."""
    # Review (fold into `marks_of`) does not hold: a rebuild step gets its marks from
    # an earlier session and reads the changes here, in the build's own transaction.
    rows = await session.execute(
        sa.select(
            AnalyzeBoardPart.board_id,
            AnalyzeBoardPart.content,
            _gathered(AnalyzeBoardPart.changes, AnalyzeBoardPart.content),
        ).where(
            AnalyzeBoardPart.board_id == sa.any_(uuid_array(board_ids)),
            AnalyzeBoardPart.part == MARK,
        )
    )
    return {
        board: [(org, name, list(found)) for org, name, found in changes]
        for board, value, changes in rows
        if (value or {}).get("why") == SCORE
    }


async def clear_mark(session: AsyncSession, board_id: UUID, seen: str) -> bool:
    """Clear a board's mark only if it still carries the digest the rebuild saw; scores
    gathered under a stronger mark stay as a score mark. Returns whether it cleared."""
    mine = (
        AnalyzeBoardPart.board_id == board_id,
        AnalyzeBoardPart.part == MARK,
        AnalyzeBoardPart.digest == seen,
    )
    why = AnalyzeBoardPart.content["why"].astext
    changes = _gathered(AnalyzeBoardPart.changes, AnalyzeBoardPart.content)
    # Delete first: a score landing between the two statements fails the delete's test
    # and the update takes it, where the other order deleted it.
    cleared = (
        await session.scalars(
            sa.delete(AnalyzeBoardPart)
            .where(
                *mine, sa.or_(why == SCORE, sa.func.jsonb_array_length(changes) == 0)
            )
            .returning(why)
        )
    ).all()
    if cleared:
        if DEFINITION in cleared:
            await _key_pages(session, board_id)
        return True
    # Review (tell scores before the build from those during it; bound the list) does
    # not hold: the list lives only as long as the stronger mark, and the pass after
    # holds the board while its run is going or builds it whole once more.
    turned = await session.execute(
        sa.update(AnalyzeBoardPart)
        .where(*mine, why != SCORE, sa.func.jsonb_array_length(changes) > 0)
        .values(
            digest=sa.cast(sa.func.clock_timestamp(), sa.Text),
            content=sa.func.jsonb_build_object("why", SCORE),
            changes=changes,
        )
    )
    # The mark it replaced may have been a definition mark, which this does not read;
    # a stronger mark turns once, so this keys a board once for each such rebuild.
    if turned.rowcount:  # type: ignore[attr-defined]
        await _key_pages(session, board_id)
    return False


async def _key_pages(session: AsyncSession, board_id: UUID) -> None:
    """Key a board's stored pages again once its definition mark is gone, which held
    every key off them; `board_keys` reads this module, so it is imported here."""
    from ge_api.services.board_keys import store_board_page_keys

    await store_board_page_keys(session, [board_id])


#: A mark that owes a pass: a held one waits for its run's end to mark it again.
OWED = AnalyzeBoardPart.content["held"].astext.is_(None)


async def hold_mark(session: AsyncSession, board_id: UUID, seen: str) -> None:
    """Record that a pass held the board under the score mark it saw, one `clear_mark`
    wrote from a stronger mark's scores; a going run's own is written held."""
    # Review (scores under a stronger mark gather uncut changes) does not hold: that
    # mark is owed and its write asks, and its pass's `clear_mark` hands the changes to
    # the owed score mark this cuts, so the uncut list lasts one pass, as before.
    await session.execute(
        sa.update(AnalyzeBoardPart)
        .where(
            AnalyzeBoardPart.board_id == board_id,
            AnalyzeBoardPart.part == MARK,
            AnalyzeBoardPart.digest == seen,
            AnalyzeBoardPart.content["why"].astext == SCORE,
            OWED,
        )
        # A held mark lives as long as its run, and a hold reads only the families: kept
        # whole, a long run's list is rewritten at every score it adds.
        .values(
            content=AnalyzeBoardPart.content.op("-")(sa.literal_column("'changes'")).op(
                "||"
            )(sa.func.jsonb_build_object("held", True)),
            changes=_families(
                _gathered(AnalyzeBoardPart.changes, AnalyzeBoardPart.content)
            ),
        )
    )


def holding(board_id: Any, *parts: str) -> sa.ColumnElement[bool]:
    """A clause of the caller's own query: whether the board holds one of *parts*; a
    blank row holds none, so it counts as no row."""
    # Review finding shown invalid: no slow read is on record. The key is
    # (board_id, part), so the semi-join can probe by board, and `backfill_stored_pages`
    # lists boards the same way; a correlated EXISTS needs a measured case.
    held = sa.select(AnalyzeBoardPart.board_id).where(AnalyzeBoardPart.part.in_(parts))
    return board_id.in_(held)


async def built_boards(session: AsyncSession, board_ids: Sequence[UUID]) -> set[UUID]:
    """The boards holding a document: a placeholder holds only its mark."""
    return set(
        await session.scalars(
            sa.select(AnalyzeBoardPart.board_id).where(
                AnalyzeBoardPart.board_id.in_(list(board_ids)),
                AnalyzeBoardPart.part == BOARD_PART,
            )
        )
    )


def _is_doc_part(name: str) -> bool:
    """Whether *name* is a document part, excluding marks, values and page evidence."""
    return _in_document(name) and not name.startswith(EVIDENCE)


def format_parts_digest(
    board_parts: Sequence[tuple[str, str]],
    judge_parts: Sequence[tuple[str, str]] = (),
    *,
    whole: bool = False,
) -> str | None:
    """Canonical digest of a board's delivered parts (`v1:` first-view, `w1:` whole)."""
    if not any(part == BOARD_PART for part, _ in board_parts):
        return None
    kept_board = [
        (f"b:{part}", digest)
        for part, digest in board_parts
        if (part in VIEW_PARTS if not whole else _is_doc_part(part))
    ]
    kept_judge = [
        (f"j:{part}", digest) for part, digest in judge_parts if _is_doc_part(part)
    ]
    entries = sorted([*kept_board, *kept_judge])
    if not whole:
        return "v1:" + "|".join(f"{name}={digest}" for name, digest in entries)
    return "w1:" + Part("", dict(entries)).digest


async def view_parts_digest(
    session: AsyncSession, board_id: UUID, judge_board_id: UUID | None
) -> str | None:
    """Digest of the parts Zero delivers for *board_id* and *judge_board_id*."""
    doc_part = sa.and_(
        AnalyzeBoardPart.part != MARK,
        ~AnalyzeBoardPart.part.startswith(VALUES, autoescape=True),
        ~AnalyzeBoardPart.part.startswith(EVIDENCE, autoescape=True),
    )
    clauses = [
        sa.and_(
            AnalyzeBoardPart.board_id == board_id,
            AnalyzeBoardPart.part.in_(VIEW_PARTS),
        )
    ]
    if judge_board_id is not None:
        clauses.append(sa.and_(AnalyzeBoardPart.board_id == judge_board_id, doc_part))
    rows = (
        await session.execute(
            sa.select(
                AnalyzeBoardPart.board_id,
                AnalyzeBoardPart.part,
                AnalyzeBoardPart.digest,
                sa.case(
                    (
                        sa.and_(
                            AnalyzeBoardPart.board_id == board_id,
                            AnalyzeBoardPart.part == BOARD_PART,
                        ),
                        AnalyzeBoardPart.content.has_key(FIRST_VIEW),
                    ),
                    else_=False,
                ).label("has_first_view"),
            ).where(sa.or_(*clauses))
        )
    ).all()
    board_rows = [(r.part, r.digest) for r in rows if r.board_id == board_id]
    if not any(part == BOARD_PART for part, _ in board_rows):
        return None
    judge_rows = [
        (r.part, r.digest)
        for r in rows
        if judge_board_id is not None and r.board_id == judge_board_id
    ]
    has_first_view = any(
        r.has_first_view
        for r in rows
        if r.board_id == board_id and r.part == BOARD_PART
    )
    if has_first_view:
        return format_parts_digest(board_rows, judge_rows, whole=False)
    whole_rows = (
        await session.execute(
            sa.select(AnalyzeBoardPart.part, AnalyzeBoardPart.digest).where(
                AnalyzeBoardPart.board_id == board_id, doc_part
            )
        )
    ).all()
    return format_parts_digest(
        [(r.part, r.digest) for r in whole_rows], judge_rows, whole=True
    )
