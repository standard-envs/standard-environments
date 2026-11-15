"""Text a user reads calls the gateway's keys the owner's, not platform funding."""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from ge_api.db.tables import JobGatewayRoute, JobSubmission
from ge_api.routers.judges import OWNERS_JUDGE_REASON
from ge_api.services import round_completion
from ge_api.services.docs_content import block_map
from ge_api.services.docs_seed import load_seed_guides
from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL
from ge_api.services.plugin_runs import NO_OWN_CREDENTIAL


# Review finding shown invalid: each refusal is also asserted where its route runs, so
# reverting one fails that route's own test.
@pytest.mark.parametrize(
    "text", [OWNER_KEYS_SPEND_REFUSAL, OWNERS_JUDGE_REASON, NO_OWN_CREDENTIAL]
)
def test_a_refusal_says_whose_keys_they_are(text: str) -> None:
    """Each refusal names the owner's keys and never the platform."""
    assert "owner's" in text
    assert "platform" not in text.lower()


#: Matches "platform keys", "platform funding", "platform's own key", "platform-funded".
_PLATFORM_FUNDING = re.compile(
    r"platform\W+(?:s\W+)?(?:\w+\W+)?(?:keys?|funding|funded|spend\w*)", re.IGNORECASE
)


def _names_platform_funding(guide: dict[str, Any]) -> bool:
    """Whether a guide calls the owner's keys platform keys or platform funding."""
    text = "\n".join([guide["title"], *block_map(guide["blocks"]).values()])
    return bool(_PLATFORM_FUNDING.search(text))


def test_no_guide_calls_the_owners_keys_platform_keys() -> None:
    """No checked-in guide calls the owner's keys platform keys or platform funding."""
    named = [g["slug"] for g in load_seed_guides() if _names_platform_funding(g)]
    assert named == []


@pytest.mark.parametrize(
    ("runs", "named"),
    [
        ([("Runs on the platform ", {}), ("keys", {"bold": True})], True),
        ([("A platform-funded run", {})], True),
        ([("The platform's own keys", {})], True),
        ([("The platform meters container compute separately.", {})], False),
    ],
)
def test_the_guide_check_reads_styled_runs_and_variants_as_a_reader_does(
    runs: list[tuple[str, dict[str, bool]]], named: bool
) -> None:
    """Styled runs read as one sentence, and a variant of the wording is caught."""
    content = [{"type": "text", "text": t, "styles": s} for t, s in runs]
    block = {"id": "b", "type": "paragraph", "props": {}, "content": content}
    assert _names_platform_funding({"title": "T", "blocks": [block]}) is named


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
