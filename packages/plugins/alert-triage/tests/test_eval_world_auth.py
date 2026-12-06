"""HTTP auth scheme matching across the eval world fakes: case-insensitive per RFC 9110 section 11.1."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from at_support import world_module

exchange = world_module("exchange")
Call, Log, TokenCheck = exchange.Call, exchange.Log, exchange.TokenCheck
ErrorReporting = world_module("fake_error_reporting").ErrorReporting
GithubGit = world_module("fake_github_git").GithubGit
GithubRest = world_module("fake_github_rest").GithubRest
Gmail = world_module("fake_gmail").Gmail
GoogleSignIn = world_module("fake_google_sign_in").GoogleSignIn
Logging = world_module("fake_logging").Logging
Monitoring = world_module("fake_monitoring").Monitoring
ResourceManager = world_module("fake_resource_manager").ResourceManager
secret_manager = world_module("fake_secret_manager")
Account, SecretManager = secret_manager.Account, secret_manager.SecretManager
Slack = world_module("fake_slack").Slack

TOKEN = "ya29.test-token"
PROJECT = "example-project"


@pytest.mark.parametrize(
    ("header", "schemes", "want"),
    [
        ("Bearer abc", ("bearer",), "abc"),
        ("bearer abc", ("bearer",), "abc"),
        ("BEARER abc", ("bearer",), "abc"),
        ("Bearer  abc", ("bearer",), "abc"),
        ("bearer   xyz", ("bearer",), "xyz"),
        ("Bearer   ", ("bearer",), ""),
        ("tOkEn gho_1", ("bearer", "token"), "gho_1"),
        ("basic dXNlcjpwYXNz", ("basic",), "dXNlcjpwYXNz"),
        ("Digest abc", ("bearer",), None),
        ("Bearer", ("bearer",), None),
        ("", ("bearer",), None),
    ],
)
def test_auth_credential_matches_scheme_case_insensitively(header: str, schemes: tuple[str, ...], want: str | None):
    """`auth_credential` matches any listed scheme ignoring ASCII case and requires a space before the value."""
    assert exchange.auth_credential(header, *schemes) == want


def test_token_check_accepts_lowercase_bearer():
    """`TokenCheck` authenticates `bearer` and `BEARER` headers and still rejects another scheme."""
    held = SimpleNamespace(account="reader@example.iam", scopes=("https://www.googleapis.com/auth/cloud-platform",))
    check = TokenCheck(None, lambda tok: held if tok == TOKEN else None, ("reader@example.iam",))
    for scheme in ("bearer", "BEARER"):
        ok, got = check.check(Call("GET", "example", "/", {"authorization": f"{scheme} {TOKEN}"}, b""))
        assert (ok, got) == (True, held)
    assert check.check(Call("GET", "example", "/", {"authorization": f"Basic {TOKEN}"}, b"")) == (False, None)


def test_all_world_fakes_accept_lowercase_auth_schemes(tmp_path: Path):
    """Every world fake accepts lowercase `bearer`, `token`, or `basic` auth schemes consistently."""
    log = Log(tmp_path / "calls.jsonl")
    scopes = ("https://www.googleapis.com/auth/cloud-platform",)
    held = SimpleNamespace(account="reader@example.iam", scopes=scopes)

    def holder(tok: str):
        """Return `held` for `TOKEN`."""
        return held if tok == TOKEN else None

    mon = Monitoring(log, project=PROJECT, holder=holder, accounts=["reader@example.iam"], alerts=[], series=[])
    assert (
        mon.answer(
            Call(
                "GET",
                "monitoring.googleapis.com",
                f"/v3/projects/{PROJECT}/alerts",
                {"authorization": f"bearer {TOKEN}"},
                b"",
            )
        ).status
        == 200
    )

    logs = Logging(log, project=PROJECT, holder=holder, accounts=["reader@example.iam"], entries=[])
    body = json.dumps({"resourceNames": [f"projects/{PROJECT}"]}).encode()
    assert (
        logs.answer(
            Call("POST", "logging.googleapis.com", "/v2/entries:list", {"authorization": f"bearer {TOKEN}"}, body)
        ).status
        == 200
    )

    err = ErrorReporting(log, project=PROJECT, holder=holder, accounts=["reader@example.iam"], groups=[], events={})
    assert (
        err.answer(
            Call(
                "GET",
                "clouderrorreporting.googleapis.com",
                f"/v1beta1/projects/{PROJECT}/groupStats",
                {"authorization": f"bearer {TOKEN}"},
                b"",
            )
        ).status
        == 200
    )

    gmail = Gmail(log, address="me@example.com", authorized=TOKEN.__eq__, labels=["Aikidio"])
    assert (
        gmail.answer(
            Call("GET", "gmail.googleapis.com", "/gmail/v1/users/me/labels", {"authorization": f"bearer {TOKEN}"}, b"")
        ).status
        == 200
    )

    sm = SecretManager(
        log, project=PROJECT, secrets={"s": "v"}, holder=holder, accounts=[Account("reader@example.iam", reads=("s",))]
    )
    assert (
        sm.answer(
            Call(
                "GET",
                "secretmanager.googleapis.com",
                f"/v1/projects/{PROJECT}/secrets/s/versions/latest:access",
                {"authorization": f"bearer {TOKEN}"},
                b"",
            )
        ).status
        == 200
    )

    rm = ResourceManager(log, project=PROJECT, authorized=TOKEN.__eq__, policy={"bindings": []})
    assert (
        rm.answer(
            Call(
                "POST",
                "cloudresourcemanager.googleapis.com",
                f"/v3/projects/{PROJECT}:getIamPolicy",
                {"authorization": f"bearer {TOKEN}"},
                b"{}",
            )
        ).status
        == 200
    )

    slack = Slack(log, token="xoxb-test", channels=["C1"])
    msg = json.dumps({"channel": "C1", "text": "hi"}).encode()
    slack_reply = slack.answer(
        Call("POST", "slack.com", "/api/chat.postMessage", {"authorization": "bearer xoxb-test"}, msg)
    )
    assert slack_reply.status == 200
    assert slack_reply.body["ok"] is True

    rest = GithubRest(
        log,
        app_id="1",
        public_key="",
        installations={1: ["o/r"]},
        users={"gho_x": {"login": "o", "id": 1, "name": "O"}},
    )
    for scheme in ("bearer", "TOKEN"):
        assert (
            rest.answer(Call("GET", "api.github.com", "/user", {"authorization": f"{scheme} gho_x"}, b"")).status == 200
        )

    sign_in = GoogleSignIn(log, clients={}, refresh_tokens={}, service_accounts={}, minters={"target@iam": ["job@iam"]})
    job_tok = sign_in._issue("job@iam", ["https://www.googleapis.com/auth/cloud-platform"], 3600)
    imp_body = json.dumps({"scope": ["https://www.googleapis.com/auth/cloud-platform"]}).encode()
    imp_path = "/v1/projects/-/serviceAccounts/target@iam:generateAccessToken"
    assert (
        sign_in.answer(
            Call("POST", "iamcredentials.googleapis.com", imp_path, {"authorization": f"bearer {job_tok}"}, imp_body)
        ).status
        == 200
    )

    git_fake = GithubGit(
        log,
        root=tmp_path / "git",
        access=lambda secret, repo: "read" if secret == "gho_x" else None,
        workflows=lambda secret, repo: None,
    )
    basic = base64.b64encode(b"x-access-token:gho_x").decode()
    assert git_fake._secret(f"basic {basic}") == "gho_x"
    assert git_fake._secret(f"BASIC {basic}") == "gho_x"
    assert git_fake._secret(f"bearer {basic}") == ""
