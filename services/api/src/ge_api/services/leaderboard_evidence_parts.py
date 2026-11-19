"""Store each leaderboard row's evidence under its coverage-versioned page."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import AnalyzeBoardPart
from ge_api.services.analyze_parts import (
    EVIDENCE,
    EVIDENCE_NAME,
    Part,
    _name,
    _write_parts,
)


def split_evidence(page: dict[str, Any], page_id: UUID) -> list[Part]:
    """Move row evidence into named parts and leave each row's count and key."""
    parts: dict[str, Part] = {}
    for row in (*page["items"], *page["incomplete"]):
        evidence = row.pop("evidence")
        identity = row.get("model_group_id") or row["configuration_id"]
        name = _name(EVIDENCE_NAME, str(page_id), identity)
        part = Part(name, evidence)
        if name in parts and parts[name].content != evidence:
            raise ValueError("a leaderboard row has conflicting evidence")
        parts[name] = part
        row["evidence_count"], row["evidence_part"] = len(evidence), name
        row["evidence_digest"] = part.digest
        if row["completed_rounds"] and row["next_round_covered_tasks"]:
            number = row["completed_rounds"] + 1
            scores = [
                item["score"] for item in evidence if item["round_number"] == number
            ]
            if scores:
                row["next_round_score"] = sum(scores) / len(scores)
    return list(parts.values())


async def store_evidence(
    session: AsyncSession, board_id: UUID, parts: Sequence[Part]
) -> None:
    """Replace only this board's evidence parts, leaving its document and mark."""
    stored = dict(
        (
            await session.execute(
                sa.select(AnalyzeBoardPart.part, AnalyzeBoardPart.digest).where(
                    AnalyzeBoardPart.board_id == board_id,
                    AnalyzeBoardPart.part.startswith(EVIDENCE, autoescape=True),
                )
            )
        )
        .tuples()
        .all()
    )
    await _write_parts(
        session, board_id, stored, parts, set(stored) - {p.part for p in parts}
    )


async def restore_evidence(
    session: AsyncSession,
    board_id: UUID,
    page: dict[str, Any],
    page_id: UUID | None,
    *,
    parts: Mapping[str, Any] | None = None,
) -> bool:
    """Restore authorized evidence; return False when the stored page is incomplete."""
    # Review: the stored-page writer serializes typed page models, whose items and
    # incomplete fields are lists of rows; it cannot write null collections or rows.
    rows = [row for row in (*page.get("items", []), *page.get("incomplete", []))]
    named = [row for row in rows if "evidence" not in row]
    if not named:
        return True
    if page_id is None or any(
        row.get("evidence_part")
        != _name(
            EVIDENCE_NAME,
            str(page_id),
            row.get("model_group_id", row.get("configuration_id")),
        )
        for row in named
    ):
        return False
    keys = {row["evidence_part"] for row in named}
    found = (
        {key: parts[key] for key in keys if key in parts}
        if parts is not None
        else {
            part: {"digest": digest, "content": content}
            for part, digest, content in (
                await session.execute(
                    sa.select(
                        AnalyzeBoardPart.part,
                        AnalyzeBoardPart.digest,
                        AnalyzeBoardPart.content,
                    ).where(
                        AnalyzeBoardPart.board_id == board_id,
                        AnalyzeBoardPart.part.in_(keys),
                    )
                )
            ).tuples()
        }
    )
    if keys != found.keys():
        return False
    if any(
        (
            row.get("evidence_digest") is not None
            and found[row["evidence_part"]]["digest"] != row["evidence_digest"]
        )
        or not isinstance(found[row["evidence_part"]]["content"], list)
        or len(found[row["evidence_part"]]["content"]) != row.get("evidence_count")
        for row in named
    ):
        return False
    for row in named:
        row["evidence"] = found[row["evidence_part"]]["content"]
    return True
