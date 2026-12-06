"""The eval's fake Cloud Resource Manager, driven by the plugin's own `IamClient` over the recorded policy."""

from __future__ import annotations

import json
import re

import httpx
import pytest
from at_support import DATA, PLUGIN, app_module
from step_world import step_module

Call, Log = app_module("exchange").Call, app_module("exchange").Log
FakeResourceManager = app_module("fake_resource_manager").ResourceManager
sign_in = app_module("fake_google_sign_in")
iam = step_module("graph.alert_triage.monitoring.iam")

PROJECT = "general-envs-poc-20260824"
HOST = "cloudresourcemanager.googleapis.com"
PATH = f"/v3/projects/{PROJECT}:getIamPolicy"
TOKEN = "ya29.reader-" + "0" * 20
NOW = 1794175346.0
RECORDED = json.loads((DATA / "iam" / "project-policy.json").read_text())


#: The recorded policy as it stands: its three `user:` members are already `user:principal@example.com`.
POLICY = RECORDED


class Wired:
    """A fake Resource Manager holding the recorded policy, and the plugin's client talking to it."""

    def __init__(self, tmp_path, authorized=lambda token: token == TOKEN, policy=POLICY) -> None:
        """Seed the project with the policy."""
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl", clock=lambda: NOW)
        self.fake = FakeResourceManager(self.log, project=PROJECT, authorized=authorized, policy=policy)

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Hand the request to the fake as the sidecar's server will."""
        url = request.url
        call = Call(request.method, url.host, url.path, dict(request.headers), request.content, url.query.decode())
        answer = self.fake.answer(call)
        return httpx.Response(answer.status, json=answer.body)

    def client(self, token: str = TOKEN, project: str = PROJECT):
        """The plugin's `IamClient` on the real host, its requests answered by the fake."""
        return iam.IamClient(project, token=lambda: token, transport=httpx.MockTransport(self.handler))

    def post(self, body: bytes = b"{}", *, header: str | None = f"Bearer {TOKEN}", path: str = PATH):
        """One `getIamPolicy` request with this body."""
        return self.fake.answer(Call("POST", HOST, path, {"authorization": header} if header else {}, body))

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def wired(tmp_path) -> Wired:
    """One fake Resource Manager per test."""
    return Wired(tmp_path)


def test_the_plugin_reads_every_binding_conditions_included(wired):
    """The plugin asks for version 3, which is the one that carries a binding's condition."""
    bindings = wired.client().bindings()

    assert bindings == POLICY["bindings"] and len(bindings) == 36
    assert sum("condition" in row for row in bindings) == 4
    assert "user:" in json.dumps(bindings) and "@example.com" in json.dumps(bindings)
    assert wired.logged() == [
        {"seq": 1, "time": NOW, "app": "resource_manager", "method": "getIamPolicy", "version": 3, "status": 200}
    ]


def test_the_answer_has_the_recorded_answers_fields(wired):
    """`bindings`, `etag` and `version`, as recorded from the project."""
    answer = wired.post(b'{"options": {"requestedPolicyVersion": 3}}').body

    assert {key: type(value) for key, value in answer.items()} == {key: type(v) for key, v in RECORDED.items()}
    assert (answer["etag"], answer["version"]) == (RECORDED["etag"], 3)


@pytest.mark.parametrize("body", [b"", b"{}", b'{"options": {}}', b'{"options": {"requestedPolicyVersion": 1}}'])
def test_a_version_below_3_leaves_the_conditions_out(wired, body):
    """IAM answers an older reader with version 1 and bindings that carry no condition."""
    answer = wired.post(body).body

    assert answer["version"] == 1 and len(answer["bindings"]) == 36
    assert not any("condition" in row for row in answer["bindings"])
    assert wired.fake.state()["policy"] == POLICY


@pytest.mark.parametrize(
    "body",
    [
        b"[]",
        b"not json",
        b'{"options": []}',
        b'{"options": {"requestedPolicyVersion": 2}}',
        b'{"options": {"requestedPolicyVersion": 4}}',
        b'{"options": {"requestedPolicyVersion": "3"}}',
        b'{"options": {"requestedPolicyVersion": true}}',
        b'{"options": {"requestedPolicyVersion": 3.5}}',
    ],
)
def test_a_request_that_is_malformed_is_400(wired, body):
    """The body is an object and the version one of 0, 1 and 3, written as a whole number."""
    assert wired.post(body).status == 400


def test_another_project_is_the_403_the_plugin_raises_by_its_message(wired):
    """`IamError` carries `error.message`, the refusal the plugin's own test holds."""
    with pytest.raises(iam.IamError, match="The caller does not have permission"):
        wired.client(project="another-project").bindings()
    assert wired.logged()[0] | {"seq": 0} == {
        "seq": 0,
        "time": NOW,
        "app": "resource_manager",
        "method": "getIamPolicy",
        "project": "another-project",
        "status": 403,
    }


@pytest.mark.parametrize("header", [None, TOKEN, f"Basic {TOKEN}", "Bearer ya29.stranger"])
def test_a_call_without_a_read_token_gets_nothing(wired, header):
    """No token, another scheme or a token the world did not issue is 401."""
    answer = wired.post(header=header)

    assert answer.status == 401 and "bindings" not in answer.body


def test_what_the_fake_does_not_answer_is_a_logged_404(wired):
    """The plugin never writes a policy; another verb, call or host is not this fake's."""
    bearer = {"authorization": f"Bearer {TOKEN}"}
    asked = [
        Call("GET", HOST, PATH, bearer, b""),
        Call("POST", HOST, f"/v3/projects/{PROJECT}:setIamPolicy", bearer, b"{}"),
        Call("POST", HOST, f"/v1/projects/{PROJECT}:getIamPolicy", bearer, b"{}"),
        Call("POST", "iam.googleapis.com", PATH, bearer, b"{}"),
    ]

    assert [wired.fake.answer(call).status for call in asked] == [404, 404, 404, 404]
    assert [line["method"] for line in wired.logged()] == ["unknown", "unknown", "unknown", "unknown_host"]
    assert wired.fake.state()["policy"] == POLICY


def test_nothing_a_caller_does_changes_the_policy(wired):
    """A caller may write into an answer or into the state it read; the next answer is as seeded."""
    first = wired.post(b'{"options": {"requestedPolicyVersion": 3}}')
    first.body["bindings"].clear()
    wired.fake.state()["policy"]["bindings"].clear()

    assert wired.client().bindings() == POLICY["bindings"]


def test_a_policy_with_no_bindings_reads_as_none(tmp_path):
    """A project nobody was granted anything on has no `bindings` key, which the plugin reads as an empty list."""
    wired = Wired(tmp_path, policy={"version": 1, "etag": "BwY="})

    assert wired.client().bindings() == [] and wired.post().body == {"version": 1, "etag": "BwY="}


def test_the_world_decides_which_token_reads_the_policy(tmp_path):
    """The fake takes the world's check: `cloud-platform` reads, and the reader's documented scopes now include it."""
    tokens = sign_in.GoogleSignIn(
        Log(tmp_path / "sign-in.jsonl"), clients={}, refresh_tokens={}, service_accounts={}, minters={}
    )
    platform = "https://www.googleapis.com/auth/cloud-platform"
    wired = Wired(tmp_path, authorized=lambda token: tokens.allows(token, platform))
    wide = tokens.issue("job@p.iam.gserviceaccount.com", [platform])
    reader = tokens.issue("alert-triage-reader@p.iam.gserviceaccount.com", step_module("step.reader_token").SCOPES)

    assert [wired.post(header=f"Bearer {token}").status for token in (wide, reader)] == [200, 200]


def test_the_fake_answers_only_for_the_host_its_contract_names():
    """`HOSTS` is the contract's `Fake answers for:` line."""
    contract = (PLUGIN / "evals" / "apps" / "contracts" / "resource-manager.md").read_text()
    named = re.search(r"^\*\*Fake answers for:\*\* (.+)$", contract, re.MULTILINE)

    assert named is not None and tuple(named[1].split(", ")) == FakeResourceManager.HOSTS


def test_a_whole_number_written_as_a_float_is_the_version_it_names(wired):
    """Google reads `3.0` in a whole-number field as 3; the log holds the number, not what was sent."""
    answer = wired.post(b'{"options": {"requestedPolicyVersion": 3.0}}')

    assert answer.status == 200 and answer.body == POLICY
    assert wired.logged()[0]["version"] == 3 and type(wired.logged()[0]["version"]) is int


def test_a_refused_version_is_not_copied_into_the_log(wired):
    """What a caller writes where the version belongs may be anything, a token included; the log names none of it."""
    wired.post(b'{"options": {"requestedPolicyVersion": "ya29.pasted-by-mistake"}}')

    assert wired.logged()[0]["version"] == "invalid" and "ya29." not in wired.log.path.read_text()


def test_the_log_never_holds_a_token_or_a_member(wired):
    """A verifier learns that the policy was read and at which version; who holds what stays in the state."""
    wired.post(b'{"options": {"requestedPolicyVersion": 3}}')
    wired.post(header="Bearer ya29.stranger")

    text = wired.log.path.read_text()
    members = {member for row in POLICY["bindings"] for member in row["members"]}
    assert TOKEN not in text and "ya29." not in text and not any(member in text for member in members)
    assert "serviceAccount:" not in text and "user:" not in text
