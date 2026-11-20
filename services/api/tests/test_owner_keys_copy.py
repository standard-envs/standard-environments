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
from ge_api.services.docs_content import (
    block_map,
    inline_text,
    validate_blocks,
    walk_blocks,
)
from ge_api.services.docs_seed import load_seed_guides
from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL
from ge_api.services.plugin_runs import NO_OWN_CREDENTIAL
from ge_core.ports.identity import Principal, Role


# Review finding shown invalid: each refusal is also asserted where its route runs, so
# reverting one fails that route's own test.
@pytest.mark.parametrize(
    "text", [OWNER_KEYS_SPEND_REFUSAL, OWNERS_JUDGE_REASON, NO_OWN_CREDENTIAL]
)
def test_a_refusal_says_whose_keys_they_are(text: str) -> None:
    """Each refusal names the owner's keys and never the platform."""
    assert "owner's" in text
    assert "platform" not in text.lower()


#: Matches "platform keys", "platform funding", "platform's own key", "platform-funded";
#: not "platform gateway keys": the gateway issues those, and they are not the owner's.
_PLATFORM_FUNDING = re.compile(
    r"platform\W+(?:s\W+)?(?:\w+\W+)?(?:(?<!gateway\W)keys?|funding|funded|spend\w*)",
    re.IGNORECASE,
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
        ([("Platform gateway keys expire 16 days after issuance.", {})], False),
        ([("Platform gateway keys expire. Runs use the platform keys.", {})], True),
        ([("Runs use platform gateway funding.", {})], True),
    ],
)
def test_the_guide_check_reads_styled_runs_and_variants_as_a_reader_does(
    runs: list[tuple[str, dict[str, bool]]], named: bool
) -> None:
    """Styled runs read as one sentence, a variant of the wording is caught, and the
    gateway's own keys are not."""
    content = [{"type": "text", "text": t, "styles": s} for t, s in runs]
    block = {"id": "b", "type": "paragraph", "props": {}, "content": content}
    assert _names_platform_funding({"title": "T", "blocks": [block]}) is named


#: The clause a reader sees on the owner's row of the Getting started roles table.
_OWNER_ONLY_CLAUSE = "only the owner runs on the owner's keys"

#: The roles `Principal.is_owner` is true for, so the row that carries the clause is
#: read from the code and not named here.
_OWNER_ROLES = {r.value for r in Role if Principal(user_id="u", role=r).is_owner}


def _getting_started() -> dict[str, Any]:
    """The checked-in Getting started guide."""
    return next(g for g in load_seed_guides() if g["slug"] == "getting-started")


def _roles_saying_only_the_owner_pays(guide: dict[str, Any]) -> set[str]:
    """The roles whose row of the roles table says only the owner runs on the owner's
    keys, styled runs read as one sentence, case and spacing folded."""
    table = next(
        b
        for b in walk_blocks(guide["blocks"])
        if b["id"] == "getting-started-roles-table"
    )
    # Review finding shown invalid: test_docs_seed_content skips this table's header the
    # same way, and a changed layout or role cell turns the test red, not green.
    rows = [
        [inline_text(cell["content"]) for cell in row["cells"]]
        for row in table["content"]["rows"][1:]
    ]
    # Review finding shown invalid: like the platform-keys check above, this proves the
    # wording is present, and a negation is caught when the doc edit is read. The seed
    # is edited in the repo and holds ASCII apostrophes only, so none are folded.
    return {
        role
        for role, *rest in rows
        if _OWNER_ONLY_CLAUSE in " ".join(" ".join(rest).lower().split())
    }


def test_the_roles_table_says_only_the_owner_runs_on_the_owners_keys() -> None:
    """The owner's row of the roles table names who runs on the owner's keys, and no
    other row does."""
    assert _roles_saying_only_the_owner_pays(_getting_started()) == _OWNER_ROLES


def _roles_guide(admin: list[str], dev: str) -> dict[str, Any]:
    """A guide in the shape production stores, whose roles table has a `dev` row and an
    `admin` row, the admin cell drawn as one text run per item."""

    def row(*cells: list[str]) -> dict[str, Any]:
        """One table row holding a cell for each list of text runs."""
        props = {"colspan": 1, "rowspan": 1, "backgroundColor": "default"}
        props |= {"textColor": "default", "textAlignment": "left"}
        return {
            "cells": [
                {
                    "type": "tableCell",
                    "content": [
                        {"type": "text", "text": t, "styles": {}} for t in runs
                    ],
                    "props": props,
                }
                for runs in cells
            ]
        }

    rows = [
        row(["Role"], ["Who has it"], ["What it can do"]),
        row(["dev"], ["People you invite"], [dev]),
        row(["admin"], ["The owner"], admin),
    ]
    table: dict[str, Any] = {
        "id": "getting-started-roles-table",
        "type": "table",
        "props": {},
        "content": {
            "type": "tableContent",
            "columnWidths": [None, None, None],
            "headerRows": 1,
            "rows": rows,
        },
    }
    return {"blocks": validate_blocks([table])}


_CLAUSE = "Only the owner runs on the owner's keys"


@pytest.mark.parametrize(
    ("admin", "dev", "expected"),
    [
        pytest.param([f"{_CLAUSE}, invites people"], "Runs", {"admin"}, id="on admin"),
        pytest.param(
            ["Only the ", "owner runs", " on the owner's keys, invites people"],
            "Runs",
            {"admin"},
            id="split across styled runs",
        ),
        pytest.param(["Invites people"], "Runs", set(), id="clause deleted"),
        pytest.param(
            ["Only the owner pays, invites people"],
            "Runs",
            set(),
            id="reworded vaguely",
        ),
        pytest.param(
            ["Every admin runs on the owner's keys"],
            "Runs",
            set(),
            id="says every admin",
        ),
        pytest.param(
            ["Only the owner runs on the platform's keys"],
            "Runs",
            set(),
            id="names the platform's keys",
        ),
        pytest.param(["Invites people"], _CLAUSE, {"dev"}, id="moved to dev"),
        pytest.param([_CLAUSE], _CLAUSE, {"admin", "dev"}, id="also on dev"),
    ],
)
def test_the_roles_table_check_reports_the_roles_that_carry_the_clause(
    admin: list[str], dev: str, expected: set[str]
) -> None:
    """Deleting, rewording or moving the clause changes the reported roles, however
    styled runs split it, and the cases hold no seed text."""
    assert _roles_saying_only_the_owner_pays(_roles_guide(admin, dev)) == expected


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
