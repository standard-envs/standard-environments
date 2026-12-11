"""Ingestion writes Harbor's results down faithfully -- and computes nothing.

Two properties, and the second is as important as the first.

**Faithful.** Promoted columns carry Harbor's field names and Harbor's
semantics. `n_input_tokens` is total input *including* cache, because that is
what `AgentContext` means by it; a "clearer" definition here would make every
number a customer compares against a Harbor report silently disagree.

**Idempotent.** `trials.trial_id` is Harbor's own `TrialResult.id`, so
re-ingesting the same `result.json` -- which happens after any crash between
collect and ack -- converges instead of double-counting. That is what makes
at-least-once delivery safe, and at-least-once is the only guarantee that
survives a hard kill.

The fixtures below are shaped from the real models at
`harbor/src/harbor/models/` -- `TrialResult`, `JobResult`, `JobStats`,
`VerifierResult`, `AgentInfo`, `ModelInfo` -- not invented.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ge_api.db.tables import (
    JobSubmission,
)
from ge_api.services.results import _scrubbed
from ge_cli_core.scrubber import Scrubber
from ge_core.models.market import CredentialSource, is_delivery_eligible
from ge_core.ports.runner import RunStatus


@pytest.fixture
async def submission(session, users) -> JobSubmission:
    job = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        harbor_job_config={"jobs": []},
    )
    session.add(job)
    await session.flush()
    return job


# --------------------------------------------------------------------------
# trials
# --------------------------------------------------------------------------


def test_scrubbed_collision_keys_are_order_independent() -> None:
    first = "sk-proj-" + "FirstCredential9" * 2
    second = "sk-proj-" + "SecondCredential8" * 2
    existing_marker = "[redacted:credential-key-1]"
    forward = _scrubbed(
        {first: "first", existing_marker: "safe", second: "second"}, Scrubber()
    )
    reverse = _scrubbed(
        {second: "second", existing_marker: "safe", first: "first"}, Scrubber()
    )

    assert forward == reverse
    assert forward == {
        existing_marker: "safe",
        "[redacted:credential-key-2]": "first",
        "[redacted:credential-key-3]": "second",
    }
    rendered = json.dumps(forward)
    assert first not in rendered
    assert second not in rendered


# --------------------------------------------------------------------------
# jobs
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# reading trials off disk -- the shape a real `harbor run` leaves behind
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# credential source (SPEC 5.3c, D14)
# --------------------------------------------------------------------------


def test_delivery_eligibility_refuses_anything_it_cannot_recognise() -> None:
    """Total, and total in the safe direction.

    The predicate is meant to be callable from a place that has not finished
    thinking. Raising there would tempt the caller into a `try` whose `except`
    says yes, which is the failure this exists to prevent.

    Both directions, deliberately. Every recorded tier is eligible after the
    2026-08-26 ruling -- asserting only the refusals would let a change that
    made *everything* ineligible pass, and asserting only the acceptances would
    let one that made everything eligible pass.
    """
    assert is_delivery_eligible(CredentialSource.OWNER_KEYS)
    assert is_delivery_eligible("platform")
    assert is_delivery_eligible(CredentialSource.BYO_OAUTH)
    assert is_delivery_eligible("byo_oauth")
    assert is_delivery_eligible(CredentialSource.BYO_API_KEY)
    assert is_delivery_eligible("byo_api_key")

    # Un-attributed provenance stays refused: the receipt chain, not payment,
    # is what the rule is about.
    assert not is_delivery_eligible(CredentialSource.UNKNOWN)
    assert not is_delivery_eligible("unknown")
    assert not is_delivery_eligible(None)
    assert not is_delivery_eligible("whatever-a-future-writer-invents")


# --------------------------------------------------------------------------
# SN-U11: a remote lane is ingested from its shipped manifests
# --------------------------------------------------------------------------

RECOVERY = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
