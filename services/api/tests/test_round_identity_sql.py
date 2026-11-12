"""A round's identity is one rule in Python and in SQL (`ROUND_EXCLUDED_PATHS`)."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from ge_api.services.dataset_leaderboard import round_identity_sql
from ge_api.services.evaluation_config import (
    ROUND_EXCLUDED_PATHS,
    round_identity_document,
)

#: The document `evaluation_config()` stores for a continued codex trial whose image
#: was built from source (shape of production trial rows, 2026-11-12).
STORED = {
    "model_provider": "openai",
    "model_name": "gpt-6-astra",
    "harness": "codex",
    "harness_version": "0.166.0",
    "reasoning_effort": "high",
    "agent_options": {"reasoning_effort": "high", "continue_until_budget": True},
    "credential_source": "byo_api_key",
    "environment": {"type": "docker", "source_build": True},
    "judge": {
        "backend": "claude-code",
        "model": "claude-haiku-4-5-20251001",
        "effort": "provider_default",
        "credential_source": "byo_oauth",
    },
}
VARIANTS = {
    "every path present": STORED,
    "plain options": {**STORED, "agent_options": {"reasoning_effort": "high"}},
    "no image kind": {**STORED, "environment": {"type": "docker"}},
    "options not a table": {**STORED, "agent_options": None},
    "no judge or route": {
        key: value
        for key, value in STORED.items()
        if key not in ("judge", "credential_source")
    },
}


def test_the_stored_shape_holds_every_registry_path() -> None:
    """The fixture exercises each row: every path is present and each one goes."""
    for path in ROUND_EXCLUDED_PATHS:
        value: object = STORED
        stripped: object = round_identity_document(STORED)
        for key in path[:-1]:
            assert isinstance(value, dict) and isinstance(stripped, dict)
            value, stripped = value[key], stripped[key]
        assert isinstance(value, dict) and isinstance(stripped, dict)
        assert path[-1] in value and path[-1] not in stripped, path


@pytest.mark.parametrize("name", VARIANTS)
async def test_sql_and_python_leave_the_same_document(session, name: str) -> None:
    """The leaderboard groups on the SQL document and the digest hashes the Python
    one, so they must agree on every stored shape."""
    document = VARIANTS[name]
    in_sql = await session.scalar(
        sa.select(round_identity_sql(sa.literal(document, JSONB)))
    )

    assert in_sql == round_identity_document(document)
