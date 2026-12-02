"""A saved group's leaderboard is read from the page its board refresh stored."""

import re
from pathlib import Path
from unittest.mock import AsyncMock

import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _read
from custom_benchmark_rounds_api_support import (
    OWNER,
)
from leaderboard_groups_kept_support import _save, _settings
from leaderboard_groups_support import (
    comparison_document,
    seed_comparison_evidence,
)
from sqlalchemy.orm import undefer

from ge_api.db.tables import (
    AnalyzeGroupStats,
)
from ge_api.services import analyze_parts, custom_benchmark_leaderboard
from ge_api.services.analyze_rebuild import rebuild_all_marked, rebuild_owner
from ge_api.services.custom_benchmarks import set_member_order
from ge_api.testing import (
    as_user,
    drain_score_queue,
    worker_sessions,
)
from ge_core.ports.identity import Principal, Role

EVIDENCE = "numbered_stored_trials"


def test_zero_and_api_share_the_evidence_part_namespace():
    """A Python namespace change cannot silently expose parts to the board query."""
    root = Path(__file__).resolve().parents[3]
    source = (root / "services/zero/src/queries.ts").read_text()
    match = re.search(r"const PAGE_EVIDENCE = ['\"]([^'\"]+)['\"]", source)
    assert match is not None
    assert match.group(1) == analyze_parts.EVIDENCE_NAME


async def _live(client, monkeypatch, benchmark, **params):
    """The same read with the stored page switched off."""
    with monkeypatch.context() as patch:
        patch.setattr(
            custom_benchmark_leaderboard,
            "stored_leaderboard_page",
            AsyncMock(return_value=None),
        )
        return await _read(client, benchmark, **params)


def _body(response):
    """A leaderboard response without its stored-page timestamp."""
    assert response.status_code == 200, response.text
    return {k: v for k, v in response.json().items() if k != "computed_at"}


async def _unavailable(client, session, **overrides):
    """A saved group over one family that a member edit and a real rebuild left with no
    page; returns the benchmark, group id and its prior board ids."""
    benchmark, versions, _runs = await seed_comparison_evidence(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    named, other = versions[1]
    group = comparison_document(settings, task_ids=[str(named.task_id)], **overrides)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await rebuild_all_marked(worker_sessions(session))
    group_id = group["group_id"]
    built = [r for r in await _rows(session, benchmark) if str(r.group_id) == group_id]
    assert built and all(r.page_id is not None for r in built)
    await session.commit()
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    members = [named.task_id, other.task_id]
    await set_member_order(
        session, owner, benchmark.benchmark_id, [other.task_id], members
    )
    await session.commit()
    rebuilt = await rebuild_owner(
        worker_sessions(session), "benchmark", benchmark.benchmark_id
    )
    assert not rebuilt.failed
    return benchmark, group_id, [r.board_id for r in built]


async def _reads(client, benchmark, group_id):
    """The owner's leaderboard, board, status and new-trials reads of one group, each as
    (status code, body)."""
    base = f"/custom-benchmarks/{benchmark.benchmark_id}"
    answers = [await _read(client, benchmark, group_id=group_id)]
    for path in ("analyze", "analyze/status", "analyze/new-trials"):
        answers.append(
            await client.get(
                f"{base}/{path}", params={"group_id": group_id}, headers=as_user(OWNER)
            )
        )
    return [(answer.status_code, answer.json()) for answer in answers]


async def _rows(session, benchmark):
    """The benchmark's stored rows, default partition first."""
    return list(
        await session.scalars(
            sa.select(AnalyzeGroupStats)
            .options(
                undefer(AnalyzeGroupStats.page),
                undefer(AnalyzeGroupStats.page_orders),
                undefer(AnalyzeGroupStats.group_summary),
            )
            .execution_options(populate_existing=True)
            .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
            .order_by(
                AnalyzeGroupStats.group_position, AnalyzeGroupStats.is_default.desc()
            )
        )
    )
