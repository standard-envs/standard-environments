"""Exercise the real vault sessions with synthetic metadata and data responses."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from inspect import getattr_static
from threading import Barrier, local
from uuid import uuid4

import google.auth
import pytest
from google.auth import compute_engine
from google.auth.compute_engine import _metadata
from google.auth.exceptions import RefreshError
from requests import PreparedRequest, Response, Session

from ge_core.adapters.factory import build_secret_store
from ge_core.adapters.kms_secrets import KmsSecretStore
from ge_core.config import SecretsBackend, SecretsSettings, Settings
from ge_core.gcp_batch.objects import GcsNamedObjectStore

_WORKERS = 12
_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_PROJECT = "vault-test"
_URLS = {
    "gcs": "https://storage.googleapis.com/vault-test/secrets/test",
    "kms": "https://cloudkms.googleapis.com/v1/projects/vault-test/locations/test/"
    "keyRings/test/cryptoKeys/test:decrypt",
}


def _expiry(delta: timedelta) -> datetime:
    """Return a UTC expiry in the naive format used by Google Auth."""
    return datetime.now(UTC).replace(tzinfo=None) + delta


class _Metadata:
    """Count each call made by the SDK and return a token unique to the exchange."""

    def __init__(self) -> None:
        """Start with cold SDK credentials and healthy metadata."""
        self.accounts: list[str] = []
        self.tokens: list[str] = []
        self.fail = False

    def account(self, request, *, service_account: str) -> dict[str, str]:
        """Return VM service account info with no network access."""
        self.accounts.append(service_account)
        return {"email": "vm@vault-test.iam.gserviceaccount.com"}

    def token(self, request, *, service_account: str, scopes) -> tuple[str, datetime]:
        """Produce a new token or raise a simulated metadata error."""
        assert scopes == (_SCOPE,)
        token = f"synthetic-{uuid4().hex}"
        self.tokens.append(token)
        if self.fail:
            raise RefreshError("metadata failed")
        return token, _expiry(timedelta(hours=1))


@pytest.fixture(params=["gcs", "kms"])
def vault_transport(
    request, monkeypatch, tmp_path
) -> Iterator[tuple[Session, str, compute_engine.Credentials, _Metadata]]:
    """Build both vault SDK sessions and expose one transport for testing."""
    metadata = _Metadata()
    sources = []

    def adc(*, scopes, quota_project_id):
        """Return a distinct GCE credential with the factory's scoping."""
        assert scopes == (_SCOPE,)
        assert quota_project_id == _PROJECT
        credential = compute_engine.Credentials(
            scopes=scopes,
            quota_project_id=quota_project_id,
            universe_domain="googleapis.com",
        )
        sources.append(credential)
        return credential, _PROJECT

    def unexpected_send(*args, **kwargs):
        """Abort an unexpected attempt to open a socket."""
        raise AssertionError("unexpected provider request")

    def skip_regional_lookup(*args, **kwargs):
        """Keep the independent SDK regional lookup offline."""
        return None

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(google.auth, "default", adc)
    monkeypatch.setattr(_metadata, "get_service_account_info", metadata.account)
    monkeypatch.setattr(_metadata, "get_service_account_token", metadata.token)
    monkeypatch.setattr(
        compute_engine.Credentials,
        "_maybe_start_regional_access_boundary_refresh",
        skip_regional_lookup,
    )
    monkeypatch.setattr(Session, "send", unexpected_send)
    vault = build_secret_store(
        Settings(
            secrets=SecretsSettings(
                backend=SecretsBackend.KMS,
                kms_key=f"projects/{_PROJECT}/locations/test/keyRings/test/cryptoKeys/test",
                vault_bucket=_PROJECT,
            )
        )
    )
    assert isinstance(vault, KmsSecretStore)
    assert isinstance(vault._objects, GcsNamedObjectStore)
    gcs = vault._objects._client._http
    kms = vault._session
    assert len(sources) == 2 and sources[0] is not sources[1]
    gcs_source = vault._objects._client._credentials
    kms_source = next(source for source in sources if source is not gcs_source)
    session, method, source = {
        "kms": (kms, "POST", kms_source),
        "gcs": (gcs, "GET", gcs_source),
    }[request.param]
    try:
        yield session, method, source, metadata
    finally:
        gcs.close()
        kms.close()


def _align_validity_checks(monkeypatch) -> None:
    """Make every worker see the original state on its first validity check."""
    checked = local()
    first_checks = Barrier(_WORKERS, timeout=0.75)
    valid = getattr_static(compute_engine.Credentials, "valid").fget

    def synchronized_validity(credential):
        """Read validity and pause once per caller before that decision is used."""
        value = valid(credential)
        if not getattr(checked, "done", False):
            checked.done = True
            first_checks.wait()
        return value

    monkeypatch.setattr(
        compute_engine.Credentials, "valid", property(synchronized_validity)
    )


def _response(request: PreparedRequest, status: int) -> Response:
    """Build a provider response and echo the observed authorization header."""
    assert request.headers["x-goog-user-project"] == _PROJECT
    assert "cred-type/mds" in request.headers["x-goog-api-client"]
    response = Response()
    response.status_code = status
    response.request = request
    authorization = request.headers["authorization"]
    assert isinstance(authorization, str)
    response._content = authorization.encode()
    return response


def _request(session: Session, method: str) -> Response:
    """Make a request to the factory session's synthetic service endpoint."""
    url = _URLS["kms" if method == "POST" else "gcs"]
    return session.request(method, url)


def _burst(session: Session, method: str) -> list[Response]:
    """Start twelve overlapped requests through the thread-shared session."""
    with ThreadPoolExecutor(_WORKERS) as executor:
        futures = [executor.submit(_request, session, method) for _ in range(_WORKERS)]
        return [future.result(timeout=1) for future in futures]


def _prime(session: Session, method: str, metadata: _Metadata, monkeypatch) -> str:
    """Warm the session by making a successful request through Google Auth."""

    def send(self, request: PreparedRequest, **kwargs) -> Response:
        """Allow the SDK's first authorized request to complete."""
        return _response(request, 200)

    monkeypatch.setattr(Session, "send", send)
    response = _request(session, method)
    assert response.status_code == 200
    assert response.text == f"Bearer {metadata.tokens[0]}"
    metadata.accounts.clear()
    metadata.tokens.clear()
    return response.text


@pytest.mark.parametrize("state", ["cold", "stale", "warm"])
def test_vault_refresh_coalesces_preparation(vault_transport, monkeypatch, state):
    """One stale or cold refresh supplies every caller and data requests overlap."""
    session, method, source, metadata = vault_transport
    warm_authorization = (
        _prime(session, method, metadata, monkeypatch) if state != "cold" else ""
    )
    if state == "stale":
        source.expiry = _expiry(timedelta(seconds=1))
    _align_validity_checks(monkeypatch)
    sends = Barrier(_WORKERS, timeout=0.75)

    def send(self, request: PreparedRequest, **kwargs) -> Response:
        """Wait for all HTTP requests so a lock around send fails the test."""
        sends.wait()
        return _response(request, 200)

    monkeypatch.setattr(Session, "send", send)
    responses = _burst(session, method)
    expected_refreshes = 0 if state == "warm" else 1
    assert len(metadata.accounts) == len(metadata.tokens) == expected_refreshes
    authorization = (
        f"Bearer {metadata.tokens[0]}" if expected_refreshes else warm_authorization
    )
    assert [(r.status_code, r.text) for r in responses] == [
        (200, authorization)
    ] * _WORKERS


@pytest.mark.parametrize("warm", [False, True])
def test_vault_refresh_recovers_after_failure(vault_transport, monkeypatch, warm):
    """A failed refresh propagates and a later request can renew the token."""
    session, method, _, metadata = vault_transport
    old_authorization = _prime(session, method, metadata, monkeypatch) if warm else ""
    sent: list[str] = []

    def send(self, request: PreparedRequest, **kwargs) -> Response:
        """Reject the initial token even though it is locally valid."""
        authorization = request.headers["authorization"]
        assert isinstance(authorization, str)
        sent.append(authorization)
        return _response(request, 401 if authorization == old_authorization else 200)

    monkeypatch.setattr(Session, "send", send)
    metadata.fail = True
    with pytest.raises(RefreshError, match="metadata failed"):
        _request(session, method)

    metadata.fail = False
    response = _request(session, method)
    assert response.status_code == 200
    assert len(metadata.accounts) == len(metadata.tokens) == 2
    assert response.text == f"Bearer {metadata.tokens[-1]}"
    assert sent == ([old_authorization, response.text] if warm else [response.text])


def test_vault_refresh_shares_replacement_after_401(vault_transport, monkeypatch):
    """Overlapping rejections of a valid token share its replacement."""
    session, method, _, metadata = vault_transport
    old_authorization = _prime(session, method, metadata, monkeypatch)
    rejections = Barrier(_WORKERS, timeout=0.75)
    retries = Barrier(_WORKERS, timeout=0.75)

    def send(self, request: PreparedRequest, **kwargs) -> Response:
        """Return 401 to each original request and admit parallel retries."""
        if request.headers["authorization"] == old_authorization:
            rejections.wait()
            return _response(request, 401)
        retries.wait()
        return _response(request, 200)

    monkeypatch.setattr(Session, "send", send)
    responses = _burst(session, method)
    assert len(metadata.accounts) == len(metadata.tokens) == 1
    body = f"Bearer {metadata.tokens[0]}"
    assert [(response.status_code, response.text) for response in responses] == [
        (200, body)
    ] * _WORKERS
