"""Catalog search: what the builder agent can find, and what it can never see."""

from __future__ import annotations

from ge_api.services.task_catalog_search import (
    LIMIT_COLUMNS,
)
from ge_core.conversation_tools import OPERATIONS


def test_the_tool_schema_offers_every_limit_and_no_other() -> None:
    """The agent's filter names and the columns they bound cannot drift apart."""
    properties = OPERATIONS["search_tasks"].arguments["properties"]

    assert {name for name in properties if name.startswith("max_")} == set(
        LIMIT_COLUMNS
    )
