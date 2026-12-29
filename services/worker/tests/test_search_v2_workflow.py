"""Control queue delivery for Search v2 publications."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from temporalio import workflow

from ge_worker import search_v2 as search_v2_module
from ge_worker.workflows.search_v2 import SearchV2IndexWorkflow


@pytest.mark.timeout(2, func_only=True)
async def test_asks_during_build_share_one_follow_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multiple signals during a snapshot must leave one more build pending."""
    worker = SearchV2IndexWorkflow()
    started: list[str] = []

    async def execute(name: str, **kwargs: object) -> None:
        """Deliver two new asks in the middle of the first activity."""
        started.append(name)
        if len(started) == 1:
            worker.ask()
            worker.ask()

    info = Mock()
    info.is_continue_as_new_suggested.return_value = False
    monkeypatch.setattr(workflow, "info", lambda: info)
    monkeypatch.setattr(workflow, "execute_activity", execute)
    worker.ask()
    await worker.run()
    assert started == ["search_v2_build", "search_v2_build"]


@pytest.mark.timeout(2, func_only=True)
async def test_build_activity_drains_without_rebuilding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-flight Search v2 activities exit cleanly without checking or publishing."""
    owed = AsyncMock(return_value=True)
    publish = AsyncMock()
    monkeypatch.setattr(search_v2_module, "search_v2_build_owed", owed, raising=False)
    monkeypatch.setattr(
        search_v2_module, "publish_and_announce", publish, raising=False
    )
    sessions = MagicMock()
    storage = Mock()
    activities = search_v2_module.SearchV2Activities(sessions, storage, tmp_path)
    await activities.build()
    assert not sessions.called
    owed.assert_not_awaited()
    publish.assert_not_awaited()
