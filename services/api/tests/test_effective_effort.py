"""The label for a run group's effort, and the per-configuration store behind it."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_attempt_outcome_ingest import _trial_result

from ge_api.db.tables import ConfigurationObservedEfforts, Trial
from ge_api.services import results
from ge_api.services.effective_effort import (
    DEFAULT_EFFORT_LABEL,
    document_effort,
    effective_effort,
    observed_efforts,
    record_observed_efforts,
    slug_tier,
)
from ge_api.services.evaluation_config import PROVIDER_DEFAULT
from ge_api.services.results import ingest_trial_result
from ge_core.models.market import CredentialSource

DIGEST = "sha256:" + "a" * 64


@pytest.mark.parametrize(
    ("request_", "observed", "tier", "expected"),
    [
        ("high", ("medium",), None, "high"),
        (PROVIDER_DEFAULT, ("medium",), None, "medium"),
        (PROVIDER_DEFAULT, ("low", "medium"), None, "Mixed (low, medium)"),
        (PROVIDER_DEFAULT, (), None, DEFAULT_EFFORT_LABEL),
        (PROVIDER_DEFAULT, ("medium",), "high", "high"),
        (PROVIDER_DEFAULT, ("low", "low"), None, "low"),
    ],
)
def test_effective_effort_truth_table(request_, observed, tier, expected) -> None:
    """An explicit request stays; a default shows what ran, mixed only if it differs."""
    assert effective_effort(request_, observed, tier=tier) == expected


def test_a_suffixed_agy_slug_fixes_its_tier_and_a_bare_one_does_not() -> None:
    """`gemini-3.8-flash-high` ran at high (375 prod trials); a bare slug none."""
    assert slug_tier("antigravity-cli", "gemini-3.8-flash-high") == "high"
    assert slug_tier("antigravity-cli", "gemini-3.8-flash") is None
    assert slug_tier("antigravity-cli", "claude-sonnet-4-6") is None
    assert slug_tier("claude-code", "claude-haiku-5-5") is None
    document = {
        "harness": "antigravity-cli",
        "model_name": "gemini-3.8-flash-high",
        "reasoning_effort": PROVIDER_DEFAULT,
    }
    assert document_effort(document) == "high"
    assert document_effort({**document, "model_name": "gemini-3.8-flash"}) == (
        DEFAULT_EFFORT_LABEL
    )


async def test_recording_a_level_unions_and_skips_a_known_one(session) -> None:
    """A level already stored costs no write; a new one is added to the row."""
    statements: list[str] = []

    def capture(conn, cursor, statement, *_):
        """Collect every statement the session runs."""
        statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        assert await record_observed_efforts(session, DIGEST, ("medium",)) is True
        first = len([s for s in statements if s.startswith("INSERT")])
        assert await record_observed_efforts(session, DIGEST, ("medium",)) is False
        assert len([s for s in statements if s.startswith("INSERT")]) == first
        assert await record_observed_efforts(session, DIGEST, ("low",)) is True
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)
    assert await observed_efforts(session, [DIGEST, "sha256:" + "b" * 64]) == {
        DIGEST: ("low", "medium")
    }
    assert await record_observed_efforts(session, DIGEST, ()) is False


async def _ingest_claude(session, users, *, efforts, effort_kwarg=None):
    """Ingest a Claude Code Haiku 5.5 trial as the platform records one."""
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    result["agent_info"] = {
        "name": "claude-code",
        "version": "2.1.309",
        "model_info": {"name": "claude-haiku-5-5", "provider": "anthropic"},
    }
    kwargs = {"version": "2.1.309"}
    if effort_kwarg:
        kwargs["reasoning_effort"] = effort_kwarg
    result["config"] = {
        "agent": {
            "name": "claude-code",
            "model_name": "anthropic/claude-haiku-5-5",
            "kwargs": kwargs,
        }
    }
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
        _evidence=results._TrialEvidence(
            authority="host_attested", reasoning_efforts=efforts
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    return trial


async def test_ingest_stores_the_level_without_moving_the_request_or_digest(
    session, users
) -> None:
    """Haiku 5.5 run with no flag: the stored request and digest are what they were."""
    bare = await _ingest_claude(session, users, efforts=())
    logged = await _ingest_claude(session, users, efforts=("medium",))
    assert logged.evaluation_config is not None
    assert logged.evaluation_config["reasoning_effort"] == PROVIDER_DEFAULT
    assert logged.evaluation_config == bare.evaluation_config
    assert logged.evaluation_config_digest == bare.evaluation_config_digest
    assert await observed_efforts(session, [logged.evaluation_config_digest]) == {
        logged.evaluation_config_digest: ("medium",)
    }


async def test_ingest_stores_no_level_for_an_explicit_request(session, users) -> None:
    """Only a configuration that left the level to the CLI gets a row."""
    trial = await _ingest_claude(session, users, efforts=("high",), effort_kwarg="high")
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["reasoning_effort"] != PROVIDER_DEFAULT
    assert await observed_efforts(session, [trial.evaluation_config_digest]) == {}
    count = await session.scalar(
        sa.select(sa.func.count()).select_from(ConfigurationObservedEfforts)
    )
    assert count == 0
