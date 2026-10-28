"""A stored Analyze board as parts, the only copy of its content: one part per run group
and task for the cells, one per task for the task field, and board-wide parts for the
rest, each rewritten only when its content changed; rows join by key, so a split section
is reassembled in part-name order."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import AnalyzeBoardPart

#: The row lists split into parts by the fields one scored trial changes. On APEX one
#: trial rewrites 12 KB of these, against 2.8 MB split by measure and run group.
SPLIT: dict[str, tuple[str, ...]] = {
    "cells": ("config", "task"),
    "task_field": ("task",),
}
#: The stats entries stored apart, since the task correlation matrix changes on every
#: score.
STATS_APART = ("task_corr",)
#: The board-wide sections stored apart from the rest, which change less often.
APART = ("tasks",)
REST = "board"


@dataclass(frozen=True, slots=True)
class Part:
    """One stored part: its name and its content."""

    part: str
    content: Any

    @property
    def digest(self) -> str:
        """The content's hash, which decides whether a refresh rewrites the part."""
        text = json.dumps(self.content, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


def _name(*fields: Any) -> str:
    """A part's name: its section and keys, as a JSON array."""
    return json.dumps(list(fields), ensure_ascii=False)


def _matrix(pairs: list[Any]) -> Any:
    """A full pair matrix in row-major order as its tasks and values (0.8 MB on APEX,
    against 6.8 MB as rows), or the rows unchanged when they are not one."""
    tasks = list(dict.fromkeys(pair["a"] for pair in pairs))
    n = len(tasks)
    if len(pairs) != n * n or any(
        pair.keys() != {"a", "b", "r"} or (pair["a"], pair["b"]) != _at(tasks, k)
        for k, pair in enumerate(pairs)
    ):
        return pairs
    return {"tasks": tasks, "r": [pair["r"] for pair in pairs]}


def _at(tasks: list[str], k: int) -> tuple[str, str]:
    """The (row, column) tasks of the *k*th value of a row-major matrix over *tasks*."""
    row, column = divmod(k, len(tasks))
    return tasks[row], tasks[column]


def _pairs(stored: Any) -> Any:
    """The pair rows a stored matrix holds, or stored rows as they are."""
    if not isinstance(stored, dict):
        return stored
    return [
        {"a": a, "b": b, "r": r}
        for (a, b), r in zip(
            (_at(stored["tasks"], k) for k in range(len(stored["r"]))),
            stored["r"],
            strict=True,
        )
    ]


def split(document: dict[str, Any]) -> list[Part]:
    """*document* as parts, which `assemble` turns back into an equal document."""
    rest = dict(document)
    parts: list[Part] = []
    for section, fields in SPLIT.items():
        if section not in rest:
            continue
        runs: dict[tuple[Any, ...], list[Any]] = {}
        for row in rest[section]:
            runs.setdefault(tuple(row[f] for f in fields), []).append(row)
        # Left empty in the rest, so a section with no rows assembles as one.
        rest[section] = []
        parts += [Part(_name(section, *key), rows) for key, rows in runs.items()]
    for section in APART:
        if section in rest:
            parts.append(Part(_name(section), rest.pop(section)))
    if isinstance(rest.get("stats"), dict):
        stats = dict(rest["stats"])
        for entry in STATS_APART:
            if entry in stats:
                parts.append(Part(_name("stats", entry), _matrix(stats.pop(entry))))
        rest["stats"] = stats
    parts.append(Part(_name(REST), rest))
    return parts


def assemble(parts: Iterable[tuple[str, Any]]) -> dict[str, Any]:
    """The document a board's (name, content) parts were split from, each split
    section's rows in part-name order."""
    document: dict[str, Any] = {}
    split_rows: dict[str, list[tuple[str, list[Any]]]] = {}
    apart: dict[str, Any] = {}
    for name, content in parts:
        section, *keys = json.loads(name)
        if section == REST:
            document.update(content)
        elif section in SPLIT:
            split_rows.setdefault(section, []).append((name, content))
        elif section == "stats":
            apart[keys[0]] = _pairs(content)
        else:
            document[section] = content
    for section, named in split_rows.items():
        document[section] = [row for _, rows in sorted(named) for row in rows]
    if apart:
        document["stats"] = {**document.get("stats", {}), **apart}
    return document


async def store_parts(
    session: AsyncSession, board_id: UUID, document: dict[str, Any]
) -> int:
    """Store *document* as *board_id*'s parts: write each part whose content changed,
    delete the parts it no longer has; returns how many it wrote."""
    parts = split(document)
    stored = dict(
        (
            await session.execute(
                sa.select(AnalyzeBoardPart.part, AnalyzeBoardPart.digest).where(
                    AnalyzeBoardPart.board_id == board_id
                )
            )
        )
        .tuples()
        .all()
    )
    gone = set(stored) - {p.part for p in parts}
    if gone:
        await session.execute(
            sa.delete(AnalyzeBoardPart).where(
                AnalyzeBoardPart.board_id == board_id,
                AnalyzeBoardPart.part.in_(sorted(gone)),
            )
        )
    changed = [p for p in parts if stored.get(p.part) != p.digest]
    for part in changed:
        statement = insert(AnalyzeBoardPart).values(
            board_id=board_id, part=part.part, digest=part.digest, content=part.content
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["board_id", "part"],
                set_={
                    "digest": statement.excluded.digest,
                    "content": statement.excluded.content,
                },
            )
        )
    return len(changed)


async def read_documents(
    session: AsyncSession,
    board_ids: Sequence[UUID],
    prefixes: Sequence[Sequence[str]] = (),
) -> dict[UUID, dict[str, Any]]:
    """Each board's document from its parts (only parts whose names start with these
    fields, and the board-wide rest, when named); a board with none is left out."""
    query = sa.select(
        AnalyzeBoardPart.board_id, AnalyzeBoardPart.part, AnalyzeBoardPart.content
    ).where(AnalyzeBoardPart.board_id.in_(list(board_ids)))
    if prefixes:
        # A name less its closing bracket keeps its closing quote: ("cells",) matches
        # every ["cells", ...] part and no section whose name only starts with "cells".
        heads = [_name(*fields)[:-1] for fields in (*prefixes, (REST,))]
        query = query.where(
            sa.or_(*(AnalyzeBoardPart.part.startswith(h) for h in heads))
        )
    grouped: dict[UUID, list[tuple[str, Any]]] = {}
    for board_id, name, content in await session.execute(query):
        grouped.setdefault(board_id, []).append((name, content))
    return {board_id: assemble(parts) for board_id, parts in grouped.items()}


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
