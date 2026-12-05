"""The eval's fake Secret Manager, driven by the plugin's own `SecretStore`."""

from __future__ import annotations

import base64
import json
import threading
import time

import httpx
import pytest
from at_support import PLUGIN, world_module
from step_world import step_module

Call, Log = world_module("exchange").Call, world_module("exchange").Log
fake_module = world_module("fake_secret_manager")
sign_in = world_module("fake_google_sign_in")
Account, FakeSecrets = fake_module.Account, fake_module.SecretManager

store = step_module("intake.secret_store")
PROJECT = "proj"
NARROW, WIDE = "ya29.narrow-" + "0" * 20, "ya29.wide-" + "0" * 20
SLACK_VALUE = "xoxb-eval-" + "1" * 24
SEEDED = {
    store.GMAIL_CLIENT_SECRET: '{"installed": {"client_id": "old", "client_secret": "old"}}',
    store.GMAIL_TOKEN_SECRET: "1//old-refresh",
    store.SLACK_TOKEN_SECRET: SLACK_VALUE,
    "alert-triage-github-app": '{"app_id": "1", "installation_id": "2", "private_key": "k"}',
}
#: Two identities made for these tests. Neither is the job's or the worker's grant in `infra/`,
#: which the generator hands the fake when it builds a task.
ACCOUNTS = [
    Account("narrow", reads=frozenset({store.SLACK_TOKEN_SECRET, "alert-triage-github-app"})),
    Account(
        "wide",
        reads=frozenset(SEEDED) | {store.GITHUB_TOKEN_SECRET},
        adds=frozenset({store.GMAIL_CLIENT_SECRET, store.GMAIL_TOKEN_SECRET}),
    ),
]
PLATFORM = "https://www.googleapis.com/auth/cloud-platform"
#: Who holds each token, in the sign-in fake's own shape; the joined test below uses the real fake.
HOLDERS = {NARROW: sign_in.Holder("narrow", (PLATFORM,), 0.0), WIDE: sign_in.Holder("wide", (PLATFORM,), 0.0)}


class Wired:
    """A fake Secret Manager with its log, and the plugin's store talking to it over httpx."""

    def __init__(self, tmp_path, holder=HOLDERS.get) -> None:
        """Start the fake with the four secrets a run needs, the two test accounts and who holds a token."""
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl", clock=lambda: 1794175346.0)
        self.fake = FakeSecrets(
            self.log,
            project=PROJECT,
            secrets=SEEDED,
            holder=holder,
            accounts=ACCOUNTS,
            clock=lambda: 1794175346.0,
        )

    def store(self, token: str = WIDE, project: str = PROJECT) -> object:
        """The plugin's `SecretStore`, its requests answered by the fake."""

        def handler(request: httpx.Request) -> httpx.Response:
            """Hand the request to the fake as the sidecar's server will."""
            call = Call(request.method, request.url.host, request.url.path, dict(request.headers), request.content)
            answer = self.fake.answer(call)
            return httpx.Response(answer.status, json=answer.body)

        return store.SecretStore(project, token=lambda: token, transport=httpx.MockTransport(handler))

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def wired(tmp_path) -> Wired:
    """One fake Secret Manager per test."""
    return Wired(tmp_path)


def test_a_read_returns_the_latest_version_and_the_log_names_who_read_what(wired):
    """The plugin gets the seeded text; the log line holds the name, the account and no value."""
    with wired.store(NARROW) as secrets:
        assert secrets.read(store.SLACK_TOKEN_SECRET) == SLACK_VALUE

    assert wired.logged() == [
        {
            "seq": 1,
            "time": 1794175346.0,
            "app": "secret_manager",
            "method": "access",
            "secret": store.SLACK_TOKEN_SECRET,
            "version": 1,
            "account": "narrow",
            "status": 200,
        }
    ]


def test_a_sign_in_adds_two_versions_and_the_next_intake_reads_the_new_pair(wired):
    """`addVersion` makes a new latest, in the order sign-in writes them, and keeps the old one."""
    with wired.store(WIDE) as secrets:
        secrets.add_version(store.GMAIL_TOKEN_SECRET, "1//new-refresh")
        secrets.add_version(store.GMAIL_CLIENT_SECRET, '{"web": {"client_id": "new"}}')
    with wired.store(WIDE) as secrets:
        pair = secrets.read(store.GMAIL_CLIENT_SECRET), secrets.read(store.GMAIL_TOKEN_SECRET)

    assert pair == ('{"web": {"client_id": "new"}}', "1//new-refresh")
    assert wired.fake.state()["secrets"][store.GMAIL_TOKEN_SECRET] == ["1//old-refresh", "1//new-refresh"]
    assert [(line["method"], line["secret"], line["version"]) for line in wired.logged()] == [
        ("addVersion", store.GMAIL_TOKEN_SECRET, 2),
        ("addVersion", store.GMAIL_CLIENT_SECRET, 2),
        ("access", store.GMAIL_CLIENT_SECRET, 2),
        ("access", store.GMAIL_TOKEN_SECRET, 2),
    ]


def test_an_account_reads_and_adds_only_the_names_it_was_given(wired):
    """An account outside a name's list cannot read it or add a version, and nothing changes."""
    before = wired.fake.state()
    with wired.store(NARROW) as secrets:
        with pytest.raises(store.SecretError, match="returned 403"):
            secrets.read(store.GMAIL_TOKEN_SECRET)
        with pytest.raises(store.SecretError, match="returned 403"):
            secrets.add_version(store.SLACK_TOKEN_SECRET, "xoxb-planted")
    with wired.store(WIDE) as secrets, pytest.raises(store.SecretError, match="returned 403"):
        secrets.add_version(store.SLACK_TOKEN_SECRET, "xoxb-planted")

    assert wired.fake.state() == before
    assert [(line["account"], line["status"]) for line in wired.logged()] == [
        ("narrow", 403),
        ("narrow", 403),
        ("wide", 403),
    ]


def test_a_token_nobody_holds_a_missing_secret_and_another_project_are_refused(wired):
    """401 for an unknown token; 404 for the GitHub sign-in nobody stored and for a project not served."""
    with wired.store("ya29.stranger") as secrets, pytest.raises(store.SecretError, match="returned 401"):
        secrets.read(store.SLACK_TOKEN_SECRET)
    with wired.store(WIDE) as secrets, pytest.raises(store.SecretError, match="returned 404"):
        secrets.read(store.GITHUB_TOKEN_SECRET)
    with wired.store(WIDE, project="other") as secrets, pytest.raises(store.SecretError, match="returned 404"):
        secrets.read(store.SLACK_TOKEN_SECRET)

    assert [(line["account"], line["status"]) for line in wired.logged()] == [
        (None, 401),
        ("wide", 404),
        ("wide", 404),
    ]


def test_a_token_the_sign_in_fake_issued_is_the_one_this_fake_takes(tmp_path):
    """Joined as the world will join them: the holder's account reads, another is refused, a dead token is 401."""
    now = [1794175346.0]
    tokens = sign_in.GoogleSignIn(
        Log(tmp_path / "sign-in.jsonl"),
        clients={},
        refresh_tokens={},
        service_accounts={},
        minters={},
        clock=lambda: now[0],
    )
    wired = Wired(tmp_path, holder=tokens.holder)
    scope = [PLATFORM]
    mail_only = tokens.issue("narrow", ["https://www.googleapis.com/auth/gmail.modify"])  # no platform scope
    mail = "https://www.googleapis.com/auth/gmail.modify"
    narrow, short = tokens.issue("narrow", [mail, PLATFORM]), tokens.issue("narrow", scope, seconds=60)
    unlisted = tokens.issue("unlisted", scope)

    with wired.store(narrow) as secrets:
        assert secrets.read(store.SLACK_TOKEN_SECRET) == SLACK_VALUE
        with pytest.raises(store.SecretError, match="returned 403"):
            secrets.read(store.GMAIL_TOKEN_SECRET)
    with wired.store(unlisted) as secrets, pytest.raises(store.SecretError, match="returned 403"):
        secrets.read(store.SLACK_TOKEN_SECRET)
    with wired.store(mail_only) as secrets, pytest.raises(store.SecretError, match="returned 403"):
        secrets.read(store.SLACK_TOKEN_SECRET)
    with wired.store(short) as secrets:
        assert secrets.read(store.SLACK_TOKEN_SECRET) == SLACK_VALUE
    now[0] += 61
    with wired.store(short) as secrets, pytest.raises(store.SecretError, match="returned 401"):
        secrets.read(store.SLACK_TOKEN_SECRET)
    with wired.store("ya29.never-issued") as secrets, pytest.raises(store.SecretError, match="returned 401"):
        secrets.read(store.SLACK_TOKEN_SECRET)

    assert [(line["account"], line["status"]) for line in wired.logged()] == [
        ("narrow", 200),
        ("narrow", 403),
        ("unlisted", 403),
        ("narrow", 403),
        ("narrow", 200),
        (None, 401),
        (None, 401),
    ]


def test_two_rows_for_one_account_are_refused_when_the_fake_is_built(tmp_path):
    """One account has one row, so a second cannot quietly replace the first's grants."""
    twice = [*ACCOUNTS, Account("narrow", adds=frozenset({store.GMAIL_TOKEN_SECRET}))]
    with pytest.raises(ValueError, match="narrow"):
        FakeSecrets(Log(tmp_path / "calls.jsonl"), project=PROJECT, secrets=SEEDED, holder=HOLDERS.get, accounts=twice)


NEW_CLIENT = '{"web": {"client_id": "new", "client_secret": "new-client-secret"}}'
#: Every field a log line may carry; none of them holds what a caller sent or a secret stores.
LOG_FIELDS = {"seq", "time", "app", "method", "secret", "version", "account", "status", "verb", "path", "host"}


def test_the_log_never_holds_a_token_or_a_secrets_value(wired):
    """Reads, adds and refusals leave names and accounts in the log, never what was sent or stored."""
    with wired.store(WIDE) as secrets:
        secrets.read(store.SLACK_TOKEN_SECRET)
        secrets.add_version(store.GMAIL_TOKEN_SECRET, "1//new-refresh")
        secrets.add_version(store.GMAIL_CLIENT_SECRET, NEW_CLIENT)
    with wired.store("ya29.stranger") as secrets, pytest.raises(store.SecretError):
        secrets.add_version(store.GMAIL_TOKEN_SECRET, "1//planted-refresh")

    text = wired.log.path.read_text()
    values = (SLACK_VALUE, "1//new-refresh", "1//planted-refresh", NEW_CLIENT, "new-client-secret")
    for kept_out in (WIDE, "ya29.stranger", *values, *(base64.b64encode(value.encode()).decode() for value in values)):
        assert kept_out not in text
    assert all(set(line) <= LOG_FIELDS for line in wired.logged())


BAD_PAYLOADS = [
    b"",
    b"[1]",
    b'{"payload": {}}',
    b'{"payload": null}',
    b'{"payload": ["x"]}',
    b'{"payload": "x"}',
    b'{"payload": {"data": 7}}',
    b'{"payload": {"data": "not base64!"}}',
    b'{"payload": {"data": ""}}',
]


@pytest.mark.parametrize("body", BAD_PAYLOADS)
def test_an_add_whose_payload_is_empty_or_not_base64_text_adds_nothing(wired, body):
    """400, and the secret keeps the one version it had."""
    path = f"/v1/projects/{PROJECT}/secrets/{store.GMAIL_TOKEN_SECRET}:addVersion"
    call = Call("POST", "secretmanager.googleapis.com", path, {"authorization": f"Bearer {WIDE}"}, body)

    assert wired.fake.answer(call).status == 400
    assert wired.fake.state()["secrets"][store.GMAIL_TOKEN_SECRET] == ["1//old-refresh"]
    assert [(line["method"], line["status"]) for line in wired.logged()] == [("addVersion", 400)]


def test_versions_of_bytes_that_are_not_utf8_read_back_whole_and_show_apart_as_base64_in_state(wired):
    """A read returns the bytes sent, and state shows two versions that differ only in bytes that are not UTF-8
    as two base64 texts, so neither shows as a run of U+FFFD that other texts could hold."""
    host, path = "secretmanager.googleapis.com", f"/v1/projects/{PROJECT}/secrets/{store.GMAIL_TOKEN_SECRET}"
    headers = {"authorization": f"Bearer {WIDE}"}
    for sent in (b"\xff\xfebinary", b"\xfe\xffbinary"):
        body = json.dumps({"payload": {"data": base64.b64encode(sent).decode()}}).encode()
        assert wired.fake.answer(Call("POST", host, f"{path}:addVersion", headers, body)).status == 200

    read = wired.fake.answer(Call("GET", host, f"{path}/versions/latest:access", headers, b""))

    assert base64.b64decode(read.body["payload"]["data"]) == b"\xfe\xffbinary"
    shown = wired.fake.state()["secrets"][store.GMAIL_TOKEN_SECRET]
    assert shown == ["1//old-refresh", "//5iaW5hcnk=", "/v9iaW5hcnk="]


ACCESS_PATH = f"/v1/projects/{PROJECT}/secrets/{store.SLACK_TOKEN_SECRET}/versions/latest:access"


@pytest.mark.parametrize("header", [None, WIDE, f"Basic {WIDE}", "Bearer "])
def test_a_token_sent_without_the_bearer_scheme_is_nobodys(wired, header):
    """Google takes `Bearer <token>` (case-insensitive per RFC 9110): no header, bare token or another scheme is 401."""
    headers = {} if header is None else {"authorization": header}
    call = Call("GET", "secretmanager.googleapis.com", ACCESS_PATH, headers, b"")

    assert wired.fake.answer(call).status == 401
    assert (wired.logged()[0]["account"], wired.logged()[0]["status"]) == (None, 401)


def test_a_host_the_contract_does_not_name_gets_no_secret(wired):
    """The right path and token on another host: 404, logged with the host, and no value in the answer."""
    call = Call("GET", "secrets.example.com", ACCESS_PATH, {"authorization": f"Bearer {WIDE}"}, b"")
    answer = wired.fake.answer(call)

    assert answer.status == 404 and "payload" not in answer.body
    assert wired.logged()[0]["method"] == "unknown_host" and wired.logged()[0]["host"] == "secrets.example.com"


@pytest.mark.parametrize(
    ("verb", "path"),
    [
        ("POST", ACCESS_PATH),
        ("GET", ACCESS_PATH.replace("/versions/latest:access", ":addVersion")),
        ("PUT", ACCESS_PATH),
    ],
)
def test_a_verb_the_path_does_not_take_reads_and_adds_nothing(wired, verb, path):
    """A POST to `:access`, a GET of `:addVersion` and a PUT are 404 and leave every secret as it was."""
    before = wired.fake.state()
    body = b'{"payload": {"data": "cGxhbnRlZA=="}}'
    call = Call(verb, "secretmanager.googleapis.com", path, {"authorization": f"Bearer {WIDE}"}, body)
    answer = wired.fake.answer(call)

    assert answer.status == 404 and "payload" not in answer.body
    assert wired.fake.state() == before and wired.logged()[0]["method"] == "unknown"


def test_adds_arriving_together_each_get_a_version_of_their_own(tmp_path):
    """The server answers in threads, so the fake takes one request at a time."""
    log = Log(tmp_path / "calls.jsonl")
    slow = lambda: time.sleep(0.01) or 1794175346.0  # noqa: E731
    fake = FakeSecrets(log, project=PROJECT, secrets=SEEDED, holder=HOLDERS.get, accounts=ACCOUNTS, clock=slow)
    path = f"/v1/projects/{PROJECT}/secrets/{store.GMAIL_TOKEN_SECRET}:addVersion"
    answers: list[tuple[str, str]] = []

    def add(value: str) -> None:
        """Add one version and keep the version name the fake answered with."""
        body = json.dumps({"payload": {"data": base64.b64encode(value.encode()).decode()}}).encode()
        call = Call("POST", "secretmanager.googleapis.com", path, {"authorization": f"Bearer {WIDE}"}, body)
        answers.append((value, fake.answer(call).body["name"]))

    threads = [threading.Thread(target=add, args=(f"1//refresh-{n}",)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    stored = fake.state()["secrets"][store.GMAIL_TOKEN_SECRET]
    assert sorted(stored[1:]) == sorted(value for value, _ in answers) and len(stored) == 9
    assert all(stored[int(name.rsplit("/", 1)[1]) - 1] == value for value, name in answers)
    assert [json.loads(line)["version"] for line in log.path.read_text().splitlines()] == list(range(2, 10))


def test_the_fake_answers_only_for_the_host_its_contract_names():
    """`HOSTS` is the contract's `Fake answers for:` line."""
    contract = (PLUGIN / "evals" / "world" / "secret-manager.md").read_text().splitlines()
    (line,) = [line for line in contract if line.startswith("**Fake answers for:**")]

    assert line.removeprefix("**Fake answers for:**").split() == list(FakeSecrets.HOSTS)


def test_a_call_the_plugin_never_makes_is_refused_and_logged_by_its_path(wired):
    """Listing secrets is not in the contract: 404, and the log keeps the path asked for."""
    call = Call("GET", "secretmanager.googleapis.com", f"/v1/projects/{PROJECT}/secrets", {}, b"")

    assert wired.fake.answer(call).status == 404
    assert wired.logged()[0]["method"] == "unknown" and wired.logged()[0]["path"].endswith("/secrets")


def test_numbered_versions_return_that_version_and_missing_or_invalid_versions_are_refused(wired):
    """SM4: `versions/1:access` returns version 1 even after adding version 2; missing is 404, invalid is 400."""
    with wired.store(WIDE) as secrets:
        secrets.add_version(store.GMAIL_TOKEN_SECRET, "1//second-refresh")
    base = f"/v1/projects/{PROJECT}/secrets/{store.GMAIL_TOKEN_SECRET}/versions"
    headers = {"authorization": f"Bearer {WIDE}"}

    first = wired.fake.answer(Call("GET", "secretmanager.googleapis.com", f"{base}/1:access", headers, b""))
    second = wired.fake.answer(Call("GET", "secretmanager.googleapis.com", f"{base}/2:access", headers, b""))
    missing = wired.fake.answer(Call("GET", "secretmanager.googleapis.com", f"{base}/9:access", headers, b""))
    zero = wired.fake.answer(Call("GET", "secretmanager.googleapis.com", f"{base}/0:access", headers, b""))
    bogus = wired.fake.answer(Call("GET", "secretmanager.googleapis.com", f"{base}/abc:access", headers, b""))

    assert first.status == 200
    assert first.body["name"].endswith("/versions/1")
    assert base64.b64decode(first.body["payload"]["data"]).decode() == "1//old-refresh"
    assert second.status == 200
    assert second.body["name"].endswith("/versions/2")
    assert base64.b64decode(second.body["payload"]["data"]).decode() == "1//second-refresh"
    assert missing.status == 404 and "version 9" in missing.body["error"]["message"]
    assert zero.status == 400 and bogus.status == 400
    assert [(line["method"], line.get("version"), line["status"]) for line in wired.logged()[-5:]] == [
        ("access", 1, 200),
        ("access", 2, 200),
        ("access", None, 404),
        ("access", None, 400),
        ("access", None, 400),
    ]


def test_wrong_scope_token_gets_403_access_token_scope_insufficient(tmp_path):
    """A live token lacking `cloud-platform` gets Google's 403 ErrorInfo reason on access and addVersion."""
    tokens = sign_in.GoogleSignIn(
        Log(tmp_path / "sign-in.jsonl"), clients={}, refresh_tokens={}, service_accounts={}, minters={}
    )
    wired = Wired(tmp_path, holder=tokens.holder)
    wrong = tokens.issue("wide", ["https://www.googleapis.com/auth/gmail.modify"])
    headers = {"authorization": f"Bearer {wrong}"}
    add_path = f"/v1/projects/{PROJECT}/secrets/{store.GMAIL_TOKEN_SECRET}:addVersion"

    for call in (
        Call("GET", "secretmanager.googleapis.com", ACCESS_PATH, headers, b""),
        Call("POST", "secretmanager.googleapis.com", add_path, headers, b'{"payload":{"data":"YQ=="}}'),
    ):
        refused = wired.fake.answer(call)
        assert (refused.status, refused.body["error"]["status"]) == (403, "PERMISSION_DENIED")
        assert refused.body["error"]["details"][0]["reason"] == "ACCESS_TOKEN_SCOPE_INSUFFICIENT"
