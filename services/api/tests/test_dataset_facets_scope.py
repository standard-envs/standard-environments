"""Fast unit tests for the benchmark facets' text-search member scan (STA-261)."""

from __future__ import annotations

from uuid import uuid4

from ge_api.services.dataset_facets import _text_members
from ge_api.services.dataset_filters import PublicationFilters
from ge_core.ports.identity import Principal, Role


def test_text_members_narrows_only_to_a_resolved_text_match() -> None:
    """No resolved ids reads every member, so a stamp-moved read still counts every
    benchmark; a resolved match drives its own ids, empty or not.
    Review: routing into `facet_pairs` was not asserted: it is visible only as the
    statement's shape, and the shared-catalog parity check is that record."""
    viewer = Principal(user_id="member-1", role=Role.CONTRIBUTOR)
    assert _text_members(viewer, PublicationFilters(q="health")) is None
    assert (
        _text_members(viewer, PublicationFilters(q="health", search_tasks=True)) is None
    )
    found = PublicationFilters(q="health", search_tasks=True, text_task_ids=[uuid4()])
    assert _text_members(viewer, found) is not None
    empty = PublicationFilters(q="health", search_tasks=True, text_task_ids=[])
    assert _text_members(viewer, empty) is not None
