"""Text a user reads calls the gateway's keys the owner's, not platform funding."""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from ge_api.routers.judges import OWNERS_JUDGE_REASON
from ge_api.services import round_completion
from ge_api.services.platform_spend import PLATFORM_SPEND_REFUSAL
from ge_api.services.plugin_runs import NO_OWN_CREDENTIAL


# Review finding shown invalid: gate, judge, roster and launch refusals are asserted
# where their routes run (test_draft_gate_api, test_task_credential_provenance,
# test_jobs_api, test_agents_roster); reverting any of them fails one of those tests.
@pytest.mark.parametrize(
    "text", [PLATFORM_SPEND_REFUSAL, OWNERS_JUDGE_REASON, NO_OWN_CREDENTIAL]
)
def test_a_refusal_says_whose_keys_they_are(text: str) -> None:
    """Each refusal names the owner's keys and never the platform."""
    assert "owner's" in text
    assert "platform" not in text.lower()


async def test_a_round_on_the_owner_s_keys_takes_no_agent_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Choosing a credential for a round that ran on the owner's keys is refused in
    those words."""
    monkeypatch.setattr(round_completion, "_agent_source", lambda _job: None)

    with pytest.raises(round_completion.RoundCompletionRefused) as refused:
        await round_completion._agent_credential(
            MagicMock(), MagicMock(), "codex", MagicMock(), uuid4()
        )

    assert (
        str(refused.value)
        == "this round ran on the owner's keys, so its agent takes no credential"
    )
