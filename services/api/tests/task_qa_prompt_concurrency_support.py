"""Shared committed database fixtures for Task QA prompt concurrency tests."""

from uuid import UUID

import pytest
from plugin_runs_api_support import ADMIN
from sqlalchemy.ext.asyncio import AsyncSession
from test_prompt_workspaces_api import ORCHESTRATOR, TEMPLATE, _linked, _listing, _view
from test_task_qa_prompt_selection import conversation

from ge_core.ports.identity import Principal, Role


@pytest.fixture
async def session(isolated_engine):
    """Commit setup in a disposable physical database visible to other connections."""
    async with AsyncSession(
        isolated_engine, expire_on_commit=False, autoflush=False
    ) as db:
        yield db


@pytest.fixture
async def saved_prompt_view(client, session, qa, repo):
    """Create a repository conversation and committed initial Prompts selection."""
    benchmark, _ = await _linked(client, repo)
    listing = (await _listing(client, benchmark, ADMIN)).json()
    task_id = listing["tasks"][0]["task_id"]
    saved = await _view(
        client, benchmark, {"open_paths": [TEMPLATE, ORCHESTRATOR]}, ADMIN
    )
    assert saved.status_code == 200, saved.text
    row = await conversation(client, benchmark)
    await session.commit()
    return (
        UUID(benchmark),
        row,
        UUID(task_id),
        Principal(user_id=ADMIN, role=Role.ADMIN),
    )
