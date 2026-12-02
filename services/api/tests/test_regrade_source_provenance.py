"""Retained source-agent outcomes across CAS-only grading replacements."""

from __future__ import annotations

from uuid import uuid4

from ge_core.gcp_batch.handle import GcpBatchHandle


def test_the_regrade_budget_walk_counts_each_sources_slots() -> None:
    """A refused source that fits is kept without spending; a source that no longer
    fits is skipped, refused or not, while a later smaller one is still kept."""
    from ge_api.services.run_group_retries import _regrade_source_ids_within_budget

    a, b, c, d = (uuid4() for _ in range(4))
    slots = {a: 2, b: 3, c: 2, d: 1}
    assert _regrade_source_ids_within_budget(slots, 3, set()) == [a, d]
    assert _regrade_source_ids_within_budget(slots, 3, {a}) == [a, b]
    assert _regrade_source_ids_within_budget(slots, 2, {b}) == [a]


def _agent(handle: GcpBatchHandle, **fields) -> GcpBatchHandle:
    """*handle* with its agent phase record changed."""
    return handle.model_copy(update={"agent": handle.agent.model_copy(update=fields)})
