"""Focused retained review artifact, passive display or lifecycle contracts."""

from uuid import uuid4

import pytest
from human_review_artifact_fixtures import _owned_resolved, descriptor

from ge_api.services import human_review_artifacts as review


@pytest.mark.parametrize("failure", ["none", "session", "preparation"])
async def test_resolved_storage_closes_once_on_every_preparation_exit(
    tmp_path, monkeypatch, failure
):
    """Success and either failure boundary release exactly one owned storage client."""
    from types import SimpleNamespace

    closes = 0

    async def close_storage():
        """Count the cleanup owner rather than relying on an idempotent fake close."""
        nonlocal closes
        closes += 1

    source = _owned_resolved(tmp_path, close_storage)

    async def resolve(*_args, **_kwargs):
        """Transfer the retained reference before any later await can fail."""
        return source

    async def close_session():
        """Fail only at the transaction-release boundary for its parameter case."""
        if failure == "session":
            raise RuntimeError("synthetic transaction close failure")

    def prepare(*_args, **_kwargs):
        """Fail only inside the drained worker for its parameter case."""
        if failure == "preparation":
            raise RuntimeError("synthetic artifact preparation failure")
        return "prepared"

    monkeypatch.setattr(review, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(review, "prepare_review_artifacts", prepare)
    session = SimpleNamespace(close=close_session)
    if failure == "none":
        assert (
            await review.prepare_trial_review_artifacts(
                session, None, uuid4(), descriptor()
            )
            == "prepared"
        )
    else:
        with pytest.raises(RuntimeError, match="synthetic"):
            await review.prepare_trial_review_artifacts(
                session, None, uuid4(), descriptor()
            )
    assert closes == 1
