"""Freeze authenticated discussion into bounded refinement packet sources."""

from __future__ import annotations

import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_core.skill_refinement import Source, content_digest

MAX_DISCUSSION_TURNS = 24
MAX_DISCUSSION_BYTES = 128 * 1024
MAX_DISCUSSION_ANSWER_BYTES = 16 * 1024


async def discussion_snapshot(
    db: AsyncSession, conversation: TaskQaSession
) -> dict[str, Any]:
    """Freeze terminal user messages and completed answers within the packet budget."""
    selection = (
        TaskQaTurn.session_id == conversation.session_id,
        TaskQaTurn.status.in_(["completed", "failed", "interrupted"]),
    )
    payload_bytes = sa.func.octet_length(TaskQaTurn.message) + sa.case(
        (
            TaskQaTurn.status == "completed",
            sa.func.octet_length(sa.func.coalesce(TaskQaTurn.answer, "")),
        ),
        else_=0,
    )
    count, total_bytes = (
        await db.execute(
            sa.select(sa.func.count(), sa.func.coalesce(sa.func.sum(payload_bytes), 0))
            .select_from(TaskQaTurn)
            .where(*selection)
        )
    ).one()
    turns = list(
        await db.scalars(
            sa.select(TaskQaTurn)
            .where(*selection)
            .order_by(TaskQaTurn.created_at.desc(), TaskQaTurn.turn_id.desc())
            .limit(MAX_DISCUSSION_TURNS)
        )
    )
    remaining = MAX_DISCUSSION_BYTES
    sources_by_turn: dict[str, list[dict[str, Any]]] = {
        str(turn.turn_id): [] for turn in turns
    }
    omitted_by_turn = dict.fromkeys(sources_by_turn, 0)
    for role in ("user", "assistant"):
        for turn in turns:
            if role == "assistant" and turn.status != "completed":
                continue
            turn_id = str(turn.turn_id)
            text = turn.message if role == "user" else turn.answer or ""
            source, omitted_bytes, remaining = _discussion_source(
                turn, role, text, remaining
            )
            omitted_by_turn[turn_id] += omitted_bytes
            if source is not None:
                sources_by_turn[turn_id].append(source)
    blocks = [
        (turn_id, sources, omitted_by_turn[turn_id])
        for turn_id, sources in sources_by_turn.items()
    ]

    capped_bytes = total_bytes - sum(
        len(turn.message.encode())
        + (len((turn.answer or "").encode()) if turn.status == "completed" else 0)
        for turn in turns
    )
    coverage, sources = _discussion_coverage(count, blocks, capped_bytes)
    return {**coverage, "sources": sources}


def _discussion_source(
    turn: TaskQaTurn,
    role: str,
    text: str,
    remaining: int,
) -> tuple[dict[str, Any] | None, int, int]:
    """Build one budgeted role excerpt and return its omitted bytes and budget."""
    data = text.encode()
    budget = min(
        remaining,
        MAX_DISCUSSION_ANSWER_BYTES if role == "assistant" else remaining,
    )
    excerpt = (data[-budget:] if role == "user" and budget else data[:budget]).decode(
        "utf-8", errors="ignore"
    )
    size = len(excerpt.encode())
    omitted_bytes = len(data) - size
    remaining -= size
    if not excerpt:
        return None, omitted_bytes, remaining
    return (
        Source(
            id=f"discussion:{turn.turn_id}:{role}",
            kind="human_requirement" if role == "user" else "assistant_discussion",
            digest=content_digest(data),
            path=f"discussion/{turn.turn_id}/{role}.md",
            locator=(
                f"Saved {role} message at {turn.created_at.isoformat()}, "
                f"evidence revision {turn.context_revision}"
            ),
            text=excerpt,
            omitted_bytes=omitted_bytes,
        ).model_dump(),
        omitted_bytes,
        remaining,
    )


def _discussion_coverage(
    count: int, blocks: list[tuple[str, list[dict[str, Any]], int]], capped_bytes: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Assemble chronological dialogue sources with their coverage record."""
    turn_ids = [block[0] for block in reversed(blocks) if block[1]]
    coverage = {
        "turn_ids": turn_ids,
        "omitted_turns": count - len(turn_ids),
        "omitted_bytes": capped_bytes + sum(block[2] for block in blocks),
    }
    sources = [source for block in reversed(blocks) for source in block[1]]
    if coverage["omitted_turns"] or coverage["omitted_bytes"]:
        text = json.dumps(coverage, sort_keys=True)
        sources.append(
            Source(
                id="discussion-coverage",
                kind="discussion_coverage",
                digest=content_digest(text.encode()),
                path="discussion/coverage.json",
                locator="Coverage of the authenticated discussion snapshot",
                text=text,
            ).model_dump()
        )
    return coverage, sources
