"""Leaderboard sources preserve version-independent task families."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import leaderboard_sources as subject

FIRST = UUID("00000000-0000-0000-0000-000000000001")
SECOND = UUID("00000000-0000-0000-0000-000000000002")
THIRD = UUID("00000000-0000-0000-0000-000000000003")


@pytest.mark.asyncio
async def test_any_version_uses_the_first_task_per_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later version cannot replace the first task chosen for its family."""
    rows = [(FIRST, "acme", "task"), (SECOND, "acme", "task"), (THIRD, "other", "task")]
    fetch = AsyncMock(return_value=rows)
    monkeypatch.setattr(subject, "fetch_rows", fetch)
    members = {
        str(task): "sha256:" + digit * 64
        for task, digit in zip((FIRST, SECOND, THIRD), "abc", strict=True)
    }
    session = SimpleNamespace()

    assert await subject.comparison_members(session, members, True) == {
        str(FIRST): '*["acme","task"]',
        str(THIRD): '*["other","task"]',
    }
    fetch.assert_awaited_once()


@pytest.mark.parametrize(
    ("is_admin", "owner", "expected"),
    [
        (True, SECOND, "private"),
        (False, FIRST, "private"),
        (False, SECOND, "shared OR theirs"),
    ],
    ids=["admin", "owner", "recipient"],
)
def test_only_an_owner_or_admin_reads_private_sources(
    monkeypatch: pytest.MonkeyPatch, is_admin: bool, owner: UUID, expected: str
) -> None:
    """A recipient is limited to groups shared with them or their organization's; the
    owner and an admin are not."""
    access = {
        "benchmark_evaluation_access": Mock(return_value=sa.literal_column("private")),
        "shared_group": Mock(return_value=sa.literal_column("shared")),
        "organization_group": Mock(return_value=sa.literal_column("theirs")),
    }
    for name, mock in access.items():
        monkeypatch.setattr(subject, name, mock)
    principal = SimpleNamespace(is_admin=is_admin, user_id=FIRST)

    benchmark = SimpleNamespace(
        owner_id=owner, visibility="private", archived_at=None, deletion_started_at=None
    )
    clause = subject.source_group_access(benchmark, principal)

    assert str(clause) == expected
    for mock in access.values():
        if mock.called:
            mock.assert_called_once_with(principal)


class _Groups:
    """A session whose group read answers for the benchmark its statement names."""

    def __init__(self, benchmark_id: UUID, rows: list[tuple[Any, ...]]) -> None:
        """Hold the one benchmark's group rows and the statements asked."""
        self.benchmark_id = benchmark_id
        self.rows = rows
        self.asked: list[str] = []

    async def execute(self, statement: Any) -> Any:
        """Return the rows only when the statement filters on this benchmark."""
        sql = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        self.asked.append(sql)
        filtered = f"run_groups.custom_benchmark_id = '{self.benchmark_id}'" in sql
        return SimpleNamespace(all=lambda: self.rows if filtered else [])


@pytest.mark.asyncio
async def test_listing_the_groups_reads_summaries_without_loading_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no group chosen each source is a group's own task count and no task list."""
    benchmark = SimpleNamespace(benchmark_id=THIRD)
    created = datetime(2026, 1, 2, tzinfo=UTC)
    session = _Groups(THIRD, [(FIRST, created, 5), (SECOND, created, 2)])
    monkeypatch.setattr(
        subject, "source_group_access", Mock(return_value=sa.literal_column("visible"))
    )
    monkeypatch.setattr(
        subject,
        "run_group_evidence_allowed",
        Mock(return_value=sa.literal_column("allowed")),
    )

    sources = await subject.task_sources(session, benchmark, SimpleNamespace())

    assert [(s.group_id, s.created_at, s.task_count, s.tasks) for s in sources] == [
        (FIRST, created, 5, []),
        (SECOND, created, 2, []),
    ]
    [sql] = session.asked
    where, order = sql.index("WHERE"), sql.index("ORDER BY")
    assert where < sql.index("visible") < order and where < sql.index("allowed") < order
    assert sql[order:].startswith("ORDER BY run_groups.created_at DESC, ")
