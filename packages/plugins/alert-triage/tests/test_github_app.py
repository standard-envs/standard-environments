import json

import httpx
import jwt
import pytest
from at_support import DATA
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from step_world import step_module

app_module = step_module("step.github_app")
redact_module = step_module("graph.alert_triage.redact")
READ, WRITE = app_module.READ, app_module.WRITE
GithubApp, GithubAppError = app_module.GithubApp, app_module.GithubAppError
redact = redact_module.redact

PROBES = DATA / "github-app"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
CREDENTIALS = json.dumps({"app_id": "42", "installation_id": 169715718, "private_key": PEM})


@pytest.fixture(autouse=True)
def nothing_remembered(monkeypatch):
    """Start each test with no minted token remembered by the redactor."""
    monkeypatch.setattr(redact_module, "_known", set())


def _app(handler) -> GithubApp:
    """A GitHub App built from the test credentials, answering through `handler`."""
    return GithubApp(CREDENTIALS, base_url="https://g.test", transport=httpx.MockTransport(handler))


def _minted(value: str = "0a1b2c3d4e5f") -> httpx.Response:
    """GitHub's recorded token response, carrying `value` as the token."""
    recorded = json.loads((PROBES / "access-token-scoped.json").read_text())
    return httpx.Response(recorded["status"], json={**recorded["body"], "token": value})


def test_a_token_is_scoped_to_one_repository_and_the_asked_permissions():
    """A token is scoped to one repository and the asked permissions."""
    seen = []

    def handler(request):
        """Record the request and answer with a minted token."""
        seen.append(request)
        return _minted()

    assert _app(handler).token("davidbzyk/general-environments", READ) == "0a1b2c3d4e5f"
    assert seen[0].url.path == "/app/installations/169715718/access_tokens"
    assert json.loads(seen[0].content) == {
        "repositories": ["general-environments"],
        "permissions": {"contents": "read", "pull_requests": "read"},
    }


def test_the_request_is_signed_as_the_app():
    """The request is signed as the app."""
    seen = []

    def handler(request):
        """Record the request and answer with a minted token."""
        seen.append(request)
        return _minted()

    _app(handler).token("davidbzyk/general-environments", WRITE)
    assert json.loads(seen[0].content)["permissions"] == {
        "contents": "write",
        "pull_requests": "write",
    }
    signed = seen[0].headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(signed, KEY.public_key(), algorithms=["RS256"])
    assert claims["iss"] == "42"
    assert claims["exp"] - claims["iat"] <= 600


def test_a_minted_token_is_masked_by_value():
    """A minted token is masked by value."""
    _app(lambda request: _minted()).token("davidbzyk/general-environments", READ)
    assert redact("clone with 0a1b2c3d4e5f failed") == "clone with [redacted] failed"


def test_a_refused_token_names_the_status():
    """A refused token names the status."""
    handler = lambda request: httpx.Response(422, json={"message": "no access"})  # noqa: E731
    with pytest.raises(GithubAppError, match="422"):
        _app(handler).token("davidbzyk/general-environments", READ)
