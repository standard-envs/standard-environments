"""A round's identity is one rule in Python and in SQL (`ROUND_EXCLUDED_PATHS`)."""

from __future__ import annotations

from ge_api.leaderboard_serialization import public_configuration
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
    # A self-hosted route that compacted (`_parameters`, 2026-12-20).
    "model_parameters": {"context_length": 32768, "compact_at": 29491, "top_k": 20},
    "judge": {
        "backend": "claude-code",
        "model": "claude-haiku-4-5-20251001",
        "effort": "provider_default",
        "credential_source": "byo_oauth",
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


def test_a_board_row_shows_the_round_values_without_the_window() -> None:
    """Two rounds that differ only in window and compaction show the same values and
    public digest; the sampling value they share still shows."""
    small = public_configuration(STORED, [], levels=())
    large = public_configuration(
        {**STORED, "model_parameters": {"context_length": 131072, "top_k": 20}},
        [],
        levels=(),
    )

    assert small.model_parameters == {"top_k": 20}
    assert small.digest == large.digest
