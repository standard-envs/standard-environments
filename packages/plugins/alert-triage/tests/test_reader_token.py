"""The read-only token the triage role carries: minted by the job's account for a service account of its own."""

from __future__ import annotations

from step_world import step_module

module = step_module("step.reader_token")


def test_the_token_is_the_reader_accounts_with_the_documented_scopes(monkeypatch):
    """The token is the reader accounts with the documented scopes; IAM bounds what it can read."""
    seen = {}

    class Source:
        """The default credentials, standing in for the job's account."""

        pass

    class Reader:
        """The impersonated credentials, recording how they are built and refreshed."""

        token = "reader-token"

        def __init__(self, **fields):
            """Record the fields the credentials are built with."""
            seen.update(fields)

        def refresh(self, request):
            """Note that the credentials were refreshed."""
            seen["refreshed"] = True

    monkeypatch.setattr(module, "default", lambda scopes: (Source(), "p"))
    monkeypatch.setattr(module, "Credentials", Reader)
    assert module.reader_token("proj", "alert-triage-reader") == "reader-token"
    assert seen["target_principal"] == "alert-triage-reader@proj.iam.gserviceaccount.com"
    assert seen["target_scopes"] == [
        "https://www.googleapis.com/auth/monitoring.read",
        "https://www.googleapis.com/auth/logging.read",
        "https://www.googleapis.com/auth/cloud-platform",
    ]
    assert seen["lifetime"] == 3600 and seen["refreshed"] is True
