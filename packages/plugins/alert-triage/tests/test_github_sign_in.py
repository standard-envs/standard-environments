"""The card's "Sign in to GitHub": its callback, the authorize link, and the code trade.
Response shapes are GitHub's documented ones until the first live sign-in records one."""

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from step_world import step_module

github = step_module("intake.github_sign_in")
CLIENT = {"client_id": "Iv1.abc", "client_secret": "s3cret"}


def test_github_returns_to_this_sign_ins_own_callback() -> None:
    """The OAuth App registers exactly this redirect; Gmail's `/sign-in/callback` stays."""
    assert github.github_callback_url() == (
        "https://dev.standardenvs.com/api/ge/plugin-events/alert-triage/sign-in/github/callback"
    )


def test_the_authorize_link_asks_for_repo_only(monkeypatch) -> None:  # noqa: ANN001
    """No `workflow` scope, so the token can never push a workflow edit."""
    monkeypatch.setattr(github, "_client", lambda context: CLIENT)
    url = github.github_sign_in_url(object(), "st-1")
    query = parse_qs(urlsplit(url).query)
    assert url.startswith("https://github.com/login/oauth/authorize?")
    assert query["scope"] == ["repo"] and query["state"] == ["st-1"]
    assert query["client_id"] == ["Iv1.abc"]


def _http(body: dict) -> httpx.Client:
    """A client whose token endpoint answers *body* with 200, as GitHub does."""
    return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))


def test_a_code_trades_for_the_token() -> None:
    """GitHub answers the token in JSON when asked for it."""
    body = {"access_token": "gho_x", "scope": "repo", "token_type": "bearer"}
    assert github.exchange(_http(body), CLIENT, "c-1") == "gho_x"


def test_a_refused_code_or_a_workflow_grant_stores_nothing() -> None:
    """GitHub reports a bad code with 200 and an `error`; a workflow grant is refused."""
    with pytest.raises(ValueError, match="bad_verification_code"):
        github.exchange(_http({"error": "bad_verification_code"}), CLIENT, "c")
    for scope in ("repo,workflow", "repo, workflow", "repo workflow"):
        workflow = {"access_token": "gho_x", "scope": scope, "token_type": "bearer"}
        with pytest.raises(ValueError, match="workflows"):
            github.exchange(_http(workflow), CLIENT, "c")
