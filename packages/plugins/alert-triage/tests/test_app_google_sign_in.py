"""The eval's fake Google sign-in, driven by the plugin's own refresh and reader-token code."""

from __future__ import annotations

import json
import re
import threading
import time
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
import pytest
import requests
from at_support import PLUGIN, app_module
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from step_world import step_module

Call, Log = app_module("exchange").Call, app_module("exchange").Log
sign_in = app_module("fake_google_sign_in")
FakeGmail = app_module("fake_gmail").Gmail

consent = step_module("intake.gmail.consent")
gmail = step_module("intake.gmail.client")
reader = step_module("step.reader_token")

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE = KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()
PUBLIC = (
    KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
)
PROJECT = "eval-project"
JOB = f"ge-dev-plugin-run@{PROJECT}.iam.gserviceaccount.com"
READER = f"alert-triage-reader@{PROJECT}.iam.gserviceaccount.com"
MAILBOX = "alerts@example.com"
CLIENT = consent.OAuthClient(client_id="web.apps.googleusercontent.com", client_secret="client-secret-1")
REFRESH = "1//refresh-" + "0" * 20
MODIFY = "https://www.googleapis.com/auth/gmail.modify"
PLATFORM = "https://www.googleapis.com/auth/cloud-platform"
NOW = 1794175346.0


class Wired:
    """A fake sign-in with its log, reachable over httpx as the plugin's refresh reaches Google."""

    def __init__(self, tmp_path, clock=lambda: NOW) -> None:
        """One web client, the mailbox's refresh token, the job's key, and the job as the reader's only minter."""
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl", clock=clock)
        self.fake = sign_in.GoogleSignIn(
            self.log,
            clients={CLIENT.client_id: CLIENT.client_secret, "desktop.apps.googleusercontent.com": "client-secret-2"},
            refresh_tokens={REFRESH: sign_in.Grant(CLIENT.client_id, MAILBOX, tuple(consent.GMAIL_SCOPE.split()))},
            service_accounts={JOB: PUBLIC},
            minters={READER: [JOB]},
            clock=clock,
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Hand the request to the fake as the sidecar's server will."""
        url = request.url
        call = Call(request.method, url.host, url.path, dict(request.headers), request.content, url.query.decode())
        answer = self.fake.answer(call)
        return httpx.Response(answer.status, json=answer.body)

    def http(self) -> httpx.Client:
        """An httpx client whose every request the fake answers."""
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def post(self, form: dict[str, str]) -> object:
        """One form posted to the token endpoint."""
        return self.fake.answer(Call("POST", "oauth2.googleapis.com", "/token", {}, urlencode(form).encode()))

    def mint(self, bearer: str | None, body: object, target: str = READER) -> object:
        """One impersonation request for `target`."""
        headers = {"authorization": f"Bearer {bearer}"} if bearer else {}
        path = f"/v1/projects/-/serviceAccounts/{target}:generateAccessToken"
        return self.fake.answer(Call("POST", "iamcredentials.googleapis.com", path, headers, json.dumps(body).encode()))

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def wired(tmp_path) -> Wired:
    """One fake sign-in per test."""
    return Wired(tmp_path)


def assertion(key: rsa.RSAPrivateKey = KEY, **changed: object) -> str:
    """The job's signed request for its own token, as google-auth builds one, with any claim replaced."""
    claims = {"iss": JOB, "scope": PLATFORM, "aud": sign_in.TOKEN_URI, "iat": int(NOW), "exp": int(NOW) + 3600}
    kept = {name: value for name, value in {**claims, **changed}.items() if value is not None}
    return jwt.encode(kept, key, algorithm="RS256")


def refresh_form(**changed: str) -> dict[str, str]:
    """The plugin's refresh form, with any field replaced."""
    form = {
        "grant_type": "refresh_token",
        "refresh_token": REFRESH,
        "client_id": CLIENT.client_id,
        "client_secret": CLIENT.client_secret,
    }
    return {**form, **changed}


def test_the_plugins_refresh_gets_a_token_the_gmail_fake_takes(wired, tmp_path):
    """The stored refresh token becomes an access token of the mailbox, and Gmail answers a call that carries it."""
    mailbox = FakeGmail(
        Log(tmp_path / "gmail.jsonl"),
        address=MAILBOX,
        authorized=lambda token: wired.fake.allows(token, MODIFY, account=MAILBOX),
        labels=[],
        clock=lambda: NOW,
    )

    def answered(request: httpx.Request) -> httpx.Response:
        """Hand a Gmail request to the mailbox."""
        url = request.url
        call = Call(request.method, url.host, url.path, dict(request.headers), request.content, url.query.decode())
        answer = mailbox.answer(call)
        return httpx.Response(answer.status, json=answer.body)

    with wired.http() as http:
        token = consent.access_token(http, CLIENT, REFRESH)
        scopes = consent.granted_scopes(http, CLIENT, REFRESH)
    with gmail.GmailClient(token=lambda: token, transport=httpx.MockTransport(answered)) as client:
        address = client.address()

    assert address == MAILBOX
    another = wired.fake.issue("someone-else@example.com", [MODIFY])
    stranger = gmail.GmailClient(token=lambda: another, transport=httpx.MockTransport(answered))
    with stranger as client, pytest.raises(gmail.GmailError):
        client.address()
    assert consent.FILTER_SCOPE in scopes
    held = wired.fake.holder(token)
    assert (held.account, held.expiry) == (MAILBOX, NOW + 3599)
    assert [(line["method"], line["account"], line["status"]) for line in wired.logged()] == [
        ("refresh", MAILBOX, 200),
        ("refresh", MAILBOX, 200),
    ]


@pytest.mark.parametrize(
    ("changed", "status", "error"),
    [
        ({"refresh_token": "1//stranger"}, 400, "invalid_grant"),
        ({"client_secret": "wrong"}, 401, "invalid_client"),
        ({"client_id": "stranger.apps.googleusercontent.com"}, 401, "invalid_client"),
        ({"client_id": "desktop.apps.googleusercontent.com", "client_secret": "client-secret-2"}, 400, "invalid_grant"),
        ({"grant_type": "authorization_code"}, 400, "unsupported_grant_type"),
        ({"grant_type": ""}, 400, "unsupported_grant_type"),
    ],
)
def test_a_refresh_google_would_refuse_issues_nothing(wired, changed, status, error):
    """A token another client was issued, a wrong secret and the unbuilt code exchange each get OAuth's refusal."""
    answer = wired.post(refresh_form(**changed))

    assert (answer.status, answer.body["error"]) == (status, error)
    assert wired.fake.state() == {"issued": []}


def test_the_plugin_reports_a_refused_refresh_by_its_error(wired):
    """`ConsentError` carries the `error` field, which is what renewal posts to Slack."""
    with wired.http() as http, pytest.raises(consent.ConsentError, match="token refresh refused: invalid_grant"):
        consent.access_token(http, CLIENT, "1//stranger")


def test_a_body_that_is_not_a_form_is_refused_and_logged(wired):
    """Bytes that are not text have no grant type, so they get the same refusal as an unknown one."""
    answer = wired.fake.answer(Call("POST", "oauth2.googleapis.com", "/token", {}, b"\xff\xfe"))

    assert (answer.status, answer.body["error"]) == (400, "unsupported_grant_type")
    assert [line["status"] for line in wired.logged()] == [400]


def test_the_job_mints_the_readers_token_with_the_plugins_own_code(tmp_path, monkeypatch):
    """`reader_token` runs google-auth for real: the job's key gets its token, and that mints the reader's."""
    wired = Wired(tmp_path, clock=time.time)
    key_file = tmp_path / "job.json"
    key_file.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": PROJECT,
                "private_key_id": "k1",
                "private_key": PRIVATE,
                "client_email": JOB,
                "client_id": "1",
                "token_uri": sign_in.TOKEN_URI,
            }
        )
    )
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key_file))

    def send(self, request, **kwargs):
        """Answer what google-auth sends with the fake, where the sidecar's server will stand."""
        url = urlsplit(request.url)
        body = request.body.encode() if isinstance(request.body, str) else request.body or b""
        headers = {name.lower(): value for name, value in request.headers.items()}
        answer = wired.fake.answer(Call(request.method, url.hostname, url.path, headers, body, url.query))
        response = requests.Response()
        response.status_code, response._content, response.request = (
            answer.status,
            json.dumps(answer.body).encode(),
            request,
        )
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)

    token = reader.reader_token(PROJECT, "alert-triage-reader")

    held = wired.fake.holder(token)
    assert (held.account, list(held.scopes)) == (READER, reader.SCOPES)
    assert [(line["method"], line["status"]) for line in wired.logged()] == [
        ("service_account", 200),
        ("impersonate", 200),
    ]
    assert wired.logged()[1] | {"seq": 0, "time": 0} == {
        "seq": 0,
        "time": 0,
        "app": "google_sign_in",
        "method": "impersonate",
        "as": JOB,
        "target": READER,
        "scopes": reader.SCOPES,
        "status": 200,
    }


@pytest.mark.parametrize(
    "bad",
    [
        "not.a.jwt",
        "",
        pytest.param({"key": "other"}, id="another key"),
        pytest.param({"iss": "stranger@eval-project.iam.gserviceaccount.com"}, id="unknown account"),
        pytest.param({"aud": "https://example.com/token"}, id="another audience"),
        pytest.param({"exp": int(NOW) - 1, "iat": int(NOW) - 3600}, id="expired"),
        pytest.param({"iat": int(NOW) + 60, "exp": int(NOW) + 3600}, id="not yet issued"),
        pytest.param({"exp": int(NOW) + 3601}, id="good for more than an hour"),
        pytest.param({"exp": "soon"}, id="a date that is no number"),
        pytest.param({"scope": ""}, id="no scope"),
        pytest.param({"exp": None}, id="no expiry"),
        pytest.param({"iat": None}, id="no issue time"),
        pytest.param({"scope": "   "}, id="a blank scope"),
        pytest.param({"nbf": int(NOW) + 60}, id="not valid until later on the fake's clock"),
        pytest.param({"nbf": "soon"}, id="a start that is no number"),
        pytest.param(jwt.api_jws.encode(b'{"iss": ["a"]}', KEY, algorithm="RS256"), id="an issuer that is no name"),
    ],
)
def test_an_assertion_google_would_not_take_gets_no_token(wired, bad):
    """Another key, account or audience, dates off this fake's clock, or no scope: each is `invalid_grant`."""
    if isinstance(bad, dict):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if bad.pop("key", None) else KEY
        bad = assertion(key, **bad)
    answer = wired.post({"grant_type": sign_in.JWT_BEARER, "assertion": bad})

    assert (answer.status, answer.body["error"]) == (400, "invalid_grant")
    assert wired.fake.state() == {"issued": []}


def test_only_an_account_named_as_minter_gets_another_accounts_token(wired):
    """The mailbox's token, a stranger's, none at all and an unlisted target are refused; the job is not."""
    job = wired.fake.issue(JOB, [PLATFORM])
    mailbox = wired.fake.issue(MAILBOX, [MODIFY])
    body = {"scope": reader.SCOPES, "lifetime": "3600s"}

    statuses = [
        wired.mint(None, body).status,
        wired.mint("ya29.stranger", body).status,
        wired.mint(mailbox, body).status,
        wired.mint(job, body, target=JOB).status,
        wired.mint(job, body).status,
    ]

    assert statuses == [401, 401, 403, 403, 200]
    assert [held["account"] for held in wired.fake.state()["issued"]] == [JOB, MAILBOX, READER]


def test_a_minter_whose_token_lacks_the_cloud_scope_mints_nothing(wired):
    """IAM Credentials takes a token scoped to `cloud-platform` or `iam`, so a job that asked less is refused."""
    narrow = wired.fake.issue(JOB, [reader.SCOPES[0]])
    iam = wired.fake.issue(JOB, ["https://www.googleapis.com/auth/iam"])
    body = {"scope": reader.SCOPES}

    assert [wired.mint(narrow, body).status, wired.mint(iam, body).status] == [403, 200]


def test_one_token_says_nothing_of_another(tmp_path):
    """The sandbox holds the reader's token, so the job's must not be a count away from it."""
    first, second = Wired(tmp_path / "a"), Wired(tmp_path / "b")
    tokens = [world.fake.issue(JOB, [PLATFORM]) for world in (first, second, first)]

    assert len(set(tokens)) == 3 and all(re.fullmatch(r"ya29\.[A-Za-z0-9_-]{40,}", token) for token in tokens)


def test_changing_an_answer_does_not_change_the_next_one(wired):
    """A caller may write into the body it was given; the refusal the fake keeps is its own."""
    mailbox = wired.fake.issue(MAILBOX, [PLATFORM])
    first = wired.mint(mailbox, {"scope": reader.SCOPES})
    first.body["error"]["message"] = "changed"

    assert wired.mint(mailbox, {"scope": reader.SCOPES}).body["error"]["message"] != "changed"


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"scope": []},
        {"scope": "a b"},
        {"scope": [1]},
        {"scope": ["a"], "lifetime": "0s"},
        {"scope": ["a"], "lifetime": "3601s"},
        {"scope": ["a"], "lifetime": "1h"},
        {"scope": ["a"], "lifetime": "٣s"},
        {"scope": ["a"], "lifetime": "9" * 5000 + "s"},
        {"scope": [""]},
        {"scope": ["a", " "]},
        {"scope": ["a b"]},
    ],
)
def test_an_impersonation_request_that_is_malformed_is_400(wired, body):
    """Scopes must be a list of names and the lifetime ASCII seconds of an hour at most."""
    job = wired.fake.issue(JOB, [PLATFORM])

    assert wired.mint(job, body).status == 400
    assert len(wired.fake.state()["issued"]) == 1


def test_a_token_stops_working_when_it_expires(tmp_path):
    """A token lives 3599 seconds; after that no fake takes it, and it cannot mint."""
    now = [NOW]
    wired = Wired(tmp_path, clock=lambda: now[0])
    token = wired.post(refresh_form()).body["access_token"]
    job = wired.fake.issue(JOB, [PLATFORM], seconds=60)

    now[0] = NOW + 3598
    assert wired.fake.allows(token, MODIFY) and not wired.fake.allows(token, PLATFORM)
    assert wired.mint(job, {"scope": reader.SCOPES}).status == 401
    now[0] = NOW + 3599
    assert not wired.fake.allows(token, MODIFY) and wired.fake.holder(token) is None
    assert [(held["account"], held["live"]) for held in wired.fake.state()["issued"]] == [
        (MAILBOX, False),
        (JOB, False),
    ]


def test_refreshes_arriving_together_each_get_their_own_token(tmp_path):
    """The server answers in threads, so the fake takes one request at a time: eight tokens, all different."""

    def slow() -> float:
        """A clock slow enough for two unguarded requests to overlap."""
        time.sleep(0.01)
        return NOW

    wired = Wired(tmp_path, clock=slow)
    tokens: list[str] = []
    threads = [
        threading.Thread(target=lambda: tokens.append(wired.post(refresh_form()).body["access_token"]))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(set(tokens)) == 8 and len(wired.fake.state()["issued"]) == 8


def test_what_the_fake_does_not_answer_is_a_logged_404(wired):
    """The consent page is opened by a browser, never the plugin; another host or path is not this fake's."""
    asked = [
        ("GET", "accounts.google.com", "/o/oauth2/v2/auth"),
        ("GET", "oauth2.googleapis.com", "/token"),
        ("POST", "iamcredentials.googleapis.com", f"/v1/projects/-/serviceAccounts/{READER}:signBlob"),
        ("POST", "www.googleapis.com", "/token"),
    ]
    statuses = [wired.fake.answer(Call(verb, host, path, {}, b"")).status for verb, host, path in asked]

    assert statuses == [404, 404, 404, 404]
    assert [line["method"] for line in wired.logged()] == ["unknown", "unknown", "unknown", "unknown_host"]


def test_the_fake_answers_only_for_the_hosts_its_contract_names():
    """`HOSTS` is the contract's `Fake answers for:` line."""
    contract = (PLUGIN / "evals" / "apps" / "contracts" / "google-sign-in.md").read_text()
    named = re.search(r"^\*\*Fake answers for:\*\* (.+)$", contract, re.MULTILINE)

    assert named is not None and tuple(named[1].split(", ")) == sign_in.GoogleSignIn.HOSTS


def test_the_log_and_the_state_never_hold_a_token_or_a_secret(wired):
    """A verifier learns who was issued what, and nothing it could sign in with."""
    token = wired.post(refresh_form()).body["access_token"]
    job = wired.post({"grant_type": sign_in.JWT_BEARER, "assertion": assertion()}).body["access_token"]
    minted = wired.mint(job, {"scope": reader.SCOPES}).body["accessToken"]
    wired.post(refresh_form(client_secret="wrong"))

    seen = wired.log.path.read_text() + json.dumps(wired.fake.state())
    for secret in (token, job, minted, REFRESH, CLIENT.client_secret, "wrong", "ya29."):
        assert secret not in seen
