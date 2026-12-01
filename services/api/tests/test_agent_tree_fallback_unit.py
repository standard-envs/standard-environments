"""`with_agent_tree`: a trial tree with no agent trajectory reads the agent phase's."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, with_agent_tree


def _tree(root, *, transcript: bool) -> ResolvedTrialArtifacts:
    """A local trial tree under *root*, with an agent trajectory when *transcript*."""
    trial_dir = root / "trial"
    (trial_dir / "agent").mkdir(parents=True)
    if transcript:
        (trial_dir / "agent" / "trajectory.json").write_text(
            json.dumps({"schema_version": "ATIF-v1.7", "steps": []})
        )
    return ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=trial_dir,
        job_dir=root,
        agent_name="codex",
        reference=SimpleNamespace(close=AsyncMock()),
    )


@pytest.mark.asyncio
async def test_a_tree_with_a_trajectory_is_kept_without_looking_further(tmp_path):
    """The trial's own transcript wins; the agent phase is never located."""
    own = _tree(tmp_path / "own", transcript=True)
    locate = AsyncMock()

    tree, paths = await with_agent_tree(own, locate)

    assert tree is own
    assert paths == ["agent/trajectory.json"]
    locate.assert_not_awaited()
    own.reference.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_regrade_reads_the_agent_phase_tree(tmp_path):
    """A grader tree with no trajectory is closed and the agent phase's tree is read."""
    own = _tree(tmp_path / "grader", transcript=False)
    agent = _tree(tmp_path / "agent", transcript=True)

    tree, paths = await with_agent_tree(own, AsyncMock(return_value=agent))

    assert tree is agent
    assert paths == ["agent/trajectory.json"]
    own.reference.close.assert_awaited_once()
    agent.reference.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_agent_tree_with_no_trajectory_keeps_the_trial_tree(tmp_path):
    """No agent transcript either: the trial's tree stays and the agent's closes."""
    own = _tree(tmp_path / "grader", transcript=False)
    agent = _tree(tmp_path / "agent", transcript=False)

    tree, paths = await with_agent_tree(own, AsyncMock(return_value=agent))

    assert tree is own
    assert paths == []
    agent.reference.close.assert_awaited_once()
    own.reference.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_agent_phase_keeps_the_trial_tree(tmp_path):
    """A trial that was never regraded has no agent phase to read."""
    own = _tree(tmp_path / "grader", transcript=False)

    tree, paths = await with_agent_tree(own, AsyncMock(return_value=None))

    assert tree is own
    assert paths == []
    own.reference.close.assert_not_awaited()
