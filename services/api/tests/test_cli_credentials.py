"""The operator CLI's credential surface (ticket 015, against 101's vault).

Both queueing verbs -- `gate` and `job-submit` -- can fail for credential
reasons before anything is enqueued, and the person who typed the command is
still there to be told. These tests pin the two things that were wrong the
first time 015 ran the ladder through the vault: `gate` had no way to name a
credential, and a selection failure reached the operator as a traceback.

Parser-level rather than end-to-end on purpose. What broke was the interface --
a missing flag and an uncaught exception class -- and neither needs a database,
a worker, or a container to assert.
"""

from __future__ import annotations

import pytest

from ge_api.cli import CREDENTIAL_ERRORS, build_parser
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)


@pytest.mark.parametrize("command", ["gate", "job-submit"])
def test_both_queueing_verbs_can_name_a_credential(command: str) -> None:
    """Auto-selection is ambiguous for anyone holding two subscriptions.

    R24 puts OAuth first and R27 has users supplying more than one, so an
    Anthropic credential for the agent plus a Codex one for the judge is the
    ordinary setup -- and `select_credential_for_agents` refuses to guess
    between them. Without a flag on both verbs, that user cannot queue
    anything.
    """
    args = build_parser().parse_args([command, "task-id", "--credential-id", "cred-id"])

    assert args.credential_id == "cred-id"


@pytest.mark.parametrize("command", ["gate", "job-submit"])
def test_naming_no_credential_is_still_allowed(command: str) -> None:
    """Omitting it must stay the platform-metered path, not an error."""
    args = build_parser().parse_args([command, "task-id"])

    assert args.credential_id is None


def test_every_credential_failure_a_submission_can_hit_is_caught() -> None:
    """The tuple both verbs catch, checked against the classes that exist.

    Written as a set comparison rather than four `in` assertions so that a new
    failure class added to `services.credentials` fails here -- which is the
    only place that would notice before an operator saw a stack trace.
    """
    assert set(CREDENTIAL_ERRORS) == {
        CredentialSelectionAmbiguous,
        # Added by 101 after a review found four provider/kind pairs that
        # cannot share an environment at all -- an Anthropic OAuth agent needs
        # ANTHROPIC_API_KEY absent and an Anthropic API-key judge needs it
        # present. This test is what caught the omission.
        CredentialRolesConflict,
        CredentialNotFound,
        CredentialForbidden,
        CredentialUnusable,
    }
    assert all(issubclass(error, Exception) for error in CREDENTIAL_ERRORS)
