"""Text a user reads calls the gateway's keys the owner's, not platform funding."""

from __future__ import annotations

import json
import re
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from ge_api.db.tables import JobGatewayRoute, JobSubmission
from ge_api.routers.judges import OWNERS_JUDGE_REASON
from ge_api.services import round_completion
from ge_api.services.docs_seed import load_seed_guides
from ge_api.services.platform_spend import PLATFORM_SPEND_REFUSAL
from ge_api.services.plugin_runs import NO_OWN_CREDENTIAL


# Review finding shown invalid: each refusal is also asserted where its route runs, so
# reverting one fails that route's own test.
@pytest.mark.parametrize(
    "text", [PLATFORM_SPEND_REFUSAL, OWNERS_JUDGE_REASON, NO_OWN_CREDENTIAL]
)
def test_a_refusal_says_whose_keys_they_are(text: str) -> None:
    """Each refusal names the owner's keys and never the platform."""
    assert "owner's" in text
    assert "platform" not in text.lower()


def test_no_guide_calls_the_owners_keys_platform_keys() -> None:
    """No checked-in guide says "platform key" or "platform funding"."""
    named = [
        guide["slug"]
        for guide in load_seed_guides()
        if re.search(r"platform (keys?|funding)", json.dumps(guide), re.IGNORECASE)
    ]
    assert named == []


def _gateway_job(model: str, alias: str | None = None) -> JobSubmission:
    """A job whose gateway route serves `model`, or its `alias`, as production does."""
    return JobSubmission(
        gateway_route=JobGatewayRoute(
            gateway_id="test-gateway",
            key_alias="ge-owner-keys-copy",
            model=model,
            deployment_alias=alias,
            secret_ref="test-secret",
        )
    )


@pytest.mark.parametrize(
    ("job", "payer"),
    [
        (_gateway_job("gpt-5.5"), "the owner's keys"),
        (
            _gateway_job("self-hosted/unsloth/qwen3.8", "sh-a08ef901-unsloth-qwen3.8"),
            "a self-hosted model",
        ),
    ],
)
async def test_a_keyless_round_takes_no_agent_credential_and_names_what_it_ran_on(
    monkeypatch: pytest.MonkeyPatch, job: JobSubmission, payer: str
) -> None:
    """Choosing a credential for a round that ran on none is refused naming the owner's
    keys, or the self-hosted model that spends none of them."""
    monkeypatch.setattr(round_completion, "_agent_source", lambda _job: None)

    with pytest.raises(round_completion.RoundCompletionRefused) as refused:
        await round_completion._agent_credential(
            MagicMock(), MagicMock(), "codex", job, uuid4()
        )

    assert (
        str(refused.value)
        == f"this round ran on {payer}, so its agent takes no credential"
    )
