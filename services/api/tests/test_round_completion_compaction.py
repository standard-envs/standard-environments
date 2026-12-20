"""A round's completion does not copy whether its source run compacted."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.services import round_completion
from ge_api.services.round_completion import JudgeOverride, _replayed_launch


@pytest.mark.asyncio
async def test_a_self_hosted_round_replays_with_no_compaction_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A self-hosted round whose job froze no setting for codex replays saying
    nothing about compaction: the window and compaction are not the round."""
    snapshot = SimpleNamespace(
        credentials=(),
        targets=(("codex", None),),
        gateway="litellm",
        env=(),
        environment="docker",
    )
    monkeypatch.setattr(round_completion, "execution_snapshot", lambda job: snapshot)
    monkeypatch.setattr(
        round_completion, "_subscription_cap", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        round_completion, "_replayed_overlay", AsyncMock(return_value=None)
    )
    route = SimpleNamespace(
        model="self-hosted/qwen/qwen3.8-27b",
        upstream_model="qwen/qwen3.8-27b",
        entry_model="self-hosted/qwen/qwen3.8-27b",
        model_context_length=32768,
    )
    job: Any = SimpleNamespace(
        harbor_job_config={"agents": [{"name": "codex", "kwargs": {}}]},
        model_route=None,
        gateway_route=route,
    )
    configuration: Any = SimpleNamespace(
        harness="codex",
        harness_version="0.166.0",
        model_name="qwen/qwen3.8-27b",
        reasoning_effort="high",
    )

    launch = await _replayed_launch(
        AsyncMock(),
        SimpleNamespace(user_id="caller"),  # type: ignore[arg-type]
        job,
        configuration,
        judge=JudgeOverride(env={}, credential_id=None),
        agent_credential_id=uuid4(),
    )

    assert launch.compaction == {}
