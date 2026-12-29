"""Control queue delivery for Search v2 publications."""

from unittest.mock import Mock

import pytest
from temporalio import workflow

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
