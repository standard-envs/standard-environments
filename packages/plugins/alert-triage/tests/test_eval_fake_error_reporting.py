"""The eval's fake Error Reporting, driven by the plugin's own client and a status-only update."""

from __future__ import annotations

import json

import httpx
import pytest
from alert_triage.monitoring import ErrorReportingClient, ErrorReportingError
from at_support import world_module

Call, Log = world_module("exchange").Call, world_module("exchange").Log
FakeErrorReporting = world_module("fake_error_reporting").ErrorReporting
sign_in = world_module("fake_google_sign_in")

PROJECT = "example-project"
HOST = "clouderrorreporting.googleapis.com"
GROUP = f"projects/{PROJECT}/groups/abc123"
TOKEN = "ya29.reader"
WRITER = "ya29.writer"
EVENTS = [
    {
        "eventTime": "2026-11-05T19:30:00Z",
        "serviceContext": {"service": "ge-litellm-poc"},
        "message": "upstream refused",
    }
]


class Wired:
    """One fake group and its events, with the plugin's client talking to it."""

    def __init__(
        self,
        tmp_path,
        authorized=lambda token: token == TOKEN,
        update_authorized=lambda token: token == WRITER,
    ) -> None:
        """Seed one open group with one event, separate read and writer tokens."""
        self.log = Log(tmp_path / "calls.jsonl")
        self.group = {
            "name": GROUP,
            "groupId": "abc123",
            "resolutionStatus": "OPEN",
            "trackingIssues": [{"url": "https://issue.test/1"}],
        }
        self.fake = FakeErrorReporting(
            self.log,
            project=PROJECT,
            authorized=authorized,
            update_authorized=update_authorized,
            groups=[self.group],
            events={GROUP: EVENTS},
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Hand the request to the fake as the sidecar's server will."""
        url = request.url
        call = Call(request.method, url.host, url.path, dict(request.headers), request.content, url.query.decode())
        answer = self.fake.answer(call)
        return httpx.Response(answer.status, json=answer.body)

    def client(self, token: str = TOKEN) -> ErrorReportingClient:
        """The plugin's client on the real host, its requests answered by the fake."""
        return ErrorReportingClient(PROJECT, token=lambda: token, transport=httpx.MockTransport(self.handler))

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def wired(tmp_path) -> Wired:
    """One fake per test."""
    return Wired(tmp_path)


def test_group_stats_and_events_come_from_the_named_group(wired):
    """The reader's two calls open the group the mail names and return its event."""
    with wired.client() as client:
        stats = client.group_stats()
        events = client.events(GROUP)
    assert stats[0].group.group_id == "abc123"
    assert stats[0].count == 1
    assert [event.message for event in events] == ["upstream refused"]


def test_a_status_update_keeps_everything_but_the_status(wired):
    """A read-modify-write may change resolutionStatus and no other field."""
    with wired.client() as client:
        current = client.group("abc123")
        body = {
            "name": current.name,
            "groupId": current.group_id,
            "resolutionStatus": "RESOLVED",
            "trackingIssues": [dict(issue) for issue in current.tracking_issues],
        }
        response = client._http.put(
            f"/v1beta1/{current.name}",
            json=body,
            headers={"Authorization": f"Bearer {WRITER}"},
        )
        assert response.status_code == 200, response.text
        after = client.group("abc123")
    assert after.resolution_status == "RESOLVED"
    assert after.tracking_issues == current.tracking_issues
    assert wired.logged()[-2]["method"] == "group.update"
    assert wired.fake.state()["groups"][GROUP]["trackingIssues"] == [{"url": "https://issue.test/1"}]


def test_a_status_update_that_changes_a_link_is_refused(wired):
    """The fake holds the resolver to the GET's other bytes, so a lost link cannot pass silently."""
    with wired.client() as client:
        response = client._http.put(
            f"/v1beta1/{GROUP}",
            json={
                "name": GROUP,
                "groupId": "abc123",
                "resolutionStatus": "RESOLVED",
                "trackingIssues": [{"url": "https://issue.test/2"}],
            },
            headers={"Authorization": f"Bearer {WRITER}"},
        )
    assert response.status_code == 400
    assert "only the resolution status" in response.text


def test_a_reader_token_cannot_update_a_group(wired):
    """Production keeps group updates on the resolver; the reader's token is refused."""
    with wired.client() as client:
        response = client._http.put(
            f"/v1beta1/{GROUP}",
            json={
                "name": GROUP,
                "groupId": "abc123",
                "resolutionStatus": "RESOLVED",
                "trackingIssues": [{"url": "https://issue.test/1"}],
            },
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 403


def test_affected_users_counts_distinct_users_not_services(wired):
    """Two users on one service are two; an event with no user is none."""
    wired.fake._events[GROUP] = [
        {**EVENTS[0], "context": {"user": "one@example.test"}},
        {**EVENTS[0], "context": {"user": "two@example.test"}},
        {**EVENTS[0], "context": {}},
    ]
    with wired.client() as client:
        (stats,) = client.group_stats()
    assert stats.affected_users == 2


def test_an_unauthorized_reader_is_refused(wired):
    """Another token reads nothing."""
    with wired.client("other") as client, pytest.raises(ErrorReportingError, match="authentication"):
        client.group_stats()


@pytest.mark.parametrize(
    "path",
    [
        "/v1beta1/projects/other/groupStats?groupId=abc123",
        "/v1beta1/projects/other/events?groupId=abc123",
        "/v1beta1/projects/other/groups/abc123",
    ],
)
def test_a_reader_token_cannot_cross_into_another_project(wired, path):
    """The reader is project-scoped in production; the fake refuses another project too."""
    with httpx.Client(transport=httpx.MockTransport(wired.handler)) as client:
        response = client.get(f"https://{HOST}{path}", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 403
    assert "PERMISSION_DENIED" in response.text


def _raw_stats(wired) -> dict:
    """The fake's groupStats entry for the group, read as the bytes the API would send."""
    with httpx.Client(transport=httpx.MockTransport(wired.handler)) as client:
        response = client.get(
            f"https://{HOST}/v1beta1/projects/{PROJECT}/groupStats?groupId=abc123",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    return response.json()["errorGroupStats"][0]


def test_first_and_last_seen_put_a_whole_second_before_its_fraction(wired):
    """The same second without a fraction is the earliest of the two, whatever the list order."""
    wired.fake._events[GROUP] = [
        {**EVENTS[0], "eventTime": "2026-11-05T19:30:00.5Z"},
        {**EVENTS[0], "eventTime": "2026-11-05T19:30:00Z"},
    ]
    stats = _raw_stats(wired)
    assert stats["firstSeenTime"] == "2026-11-05T19:30:00Z"
    assert stats["lastSeenTime"] == "2026-11-05T19:30:00.5Z"


def test_first_and_last_seen_accept_lowercase_rfc3339_separators(wired):
    """RFC 3339 allows a lowercase t and z; the fake reads them rather than failing the request."""
    wired.fake._events[GROUP] = [
        {**EVENTS[0], "eventTime": "2026-11-05T19:30:00.5Z"},
        {**EVENTS[0], "eventTime": "2026-11-05t19:30:00z"},
    ]
    stats = _raw_stats(wired)
    assert stats["firstSeenTime"] == "2026-11-05t19:30:00z"
    assert stats["lastSeenTime"] == "2026-11-05T19:30:00.5Z"


def test_first_and_last_seen_order_nanoseconds_past_microseconds(wired):
    """Times that differ only in digits 7 to 9 order by those digits, not by list position."""
    wired.fake._events[GROUP] = [
        {**EVENTS[0], "eventTime": "2026-11-05T19:30:00.123456999Z"},
        {**EVENTS[0], "eventTime": "2026-11-05T19:30:00.123456001Z"},
    ]
    stats = _raw_stats(wired)
    assert stats["firstSeenTime"] == "2026-11-05T19:30:00.123456001Z"
    assert stats["lastSeenTime"] == "2026-11-05T19:30:00.123456999Z"


def test_first_and_last_seen_compare_instants_across_offsets(wired):
    """A time with an offset is ordered by its instant, not by its wall-clock text."""
    wired.fake._events[GROUP] = [
        {**EVENTS[0], "eventTime": "2026-11-05T19:30:00-05:00"},
        {**EVENTS[0], "eventTime": "2026-11-05T20:00:00Z"},
    ]
    stats = _raw_stats(wired)
    assert stats["firstSeenTime"] == "2026-11-05T20:00:00Z"
    assert stats["lastSeenTime"] == "2026-11-05T19:30:00-05:00"


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-11-05T19:30:60Z",
        "2026-11-05 19:30:00Z",
        "2026-11-05T19:30:00",
        "2026-11-05T19:30:00١Z",
        "2026-11-05T19:30:00.١Z",
        "2026-11-05T19:30:00+05:75",
        "",
        1,
        True,
        [1],
        {"timestamp": "2026-11-05T19:30:00Z"},
    ],
)
def test_a_seeded_event_time_that_is_not_rfc3339_fails_when_the_fake_is_built(tmp_path, stamp):
    """A bad seed is refused when the fake is built, not as a failed request later."""
    with pytest.raises(ValueError):
        FakeErrorReporting(
            Log(tmp_path / "calls.jsonl"),
            project=PROJECT,
            authorized=lambda token: True,
            groups=[{"name": GROUP, "groupId": "abc123"}],
            events={GROUP: [{**EVENTS[0], "eventTime": stamp}]},
        )


def test_a_seeded_event_with_no_event_time_fails_when_the_fake_is_built(tmp_path):
    """An event with no eventTime is refused at build too, as an empty one is: the API always sets one."""
    row = {key: value for key, value in EVENTS[0].items() if key != "eventTime"}
    with pytest.raises(ValueError):
        FakeErrorReporting(
            Log(tmp_path / "calls.jsonl"),
            project=PROJECT,
            authorized=lambda token: True,
            groups=[{"name": GROUP, "groupId": "abc123"}],
            events={GROUP: [row]},
        )


def test_the_reader_and_writer_tokens_check_documented_scopes_and_return_403_on_wrong_scope(tmp_path):
    """E1: documented scopes pass, wrong scope is 403 ACCESS_TOKEN_SCOPE_INSUFFICIENT, other account is 401."""
    tokens = sign_in.GoogleSignIn(
        Log(tmp_path / "sign-in.jsonl"), clients={}, refresh_tokens={}, service_accounts={}, minters={}
    )
    reader_account = "alert-triage-reader@p.iam.gserviceaccount.com"
    writer_account = "alert-triage-resolver@p.iam.gserviceaccount.com"
    group = {
        "name": GROUP,
        "groupId": "abc123",
        "resolutionStatus": "OPEN",
        "trackingIssues": [{"url": "https://issue.test/1"}],
    }
    fake = FakeErrorReporting(
        Log(tmp_path / "calls.jsonl"),
        project=PROJECT,
        holder=tokens.holder,
        accounts=(reader_account,),
        update_accounts=(writer_account,),
        groups=[group],
        events={GROUP: EVENTS},
    )
    accepted = (
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/stackdriver-integration",
    )
    put_body = json.dumps({**group, "resolutionStatus": "RESOLVED"}).encode()
    wrong_writer = tokens.issue(writer_account, ["https://www.googleapis.com/auth/logging.read"])
    refused_writer = fake.answer(
        Call("PUT", HOST, f"/v1beta1/{GROUP}", {"authorization": f"Bearer {wrong_writer}"}, put_body)
    )
    assert (refused_writer.status, refused_writer.body["error"]["status"]) == (403, "PERMISSION_DENIED")
    assert refused_writer.body["error"]["details"][0]["reason"] == "ACCESS_TOKEN_SCOPE_INSUFFICIENT"
    assert fake.state()["groups"][GROUP]["resolutionStatus"] == "OPEN"

    for scope in accepted:
        reader = tokens.issue(reader_account, [scope])
        writer = tokens.issue(writer_account, [scope])
        headers = {"authorization": f"Bearer {reader}"}
        assert fake.answer(Call("GET", HOST, f"/v1beta1/projects/{PROJECT}/groupStats", headers, b"")).status == 200
        assert (
            fake.answer(Call("GET", HOST, f"/v1beta1/projects/{PROJECT}/events", headers, b"", "groupId=abc123")).status
            == 200
        )
        assert fake.answer(Call("GET", HOST, f"/v1beta1/{GROUP}", headers, b"")).status == 200
        assert fake.answer(Call("PUT", HOST, f"/v1beta1/{GROUP}", headers, put_body)).status == 403
        assert (
            fake.answer(Call("PUT", HOST, f"/v1beta1/{GROUP}", {"authorization": f"Bearer {writer}"}, put_body)).status
            == 200
        )

    wrong_scope = tokens.issue(
        reader_account,
        ["https://www.googleapis.com/auth/monitoring.read", "https://www.googleapis.com/auth/logging.read"],
    )
    bad_headers = {"authorization": f"Bearer {wrong_scope}"}
    for call in (
        Call("GET", HOST, f"/v1beta1/projects/{PROJECT}/groupStats", bad_headers, b""),
        Call("GET", HOST, f"/v1beta1/projects/{PROJECT}/events", bad_headers, b"", "groupId=abc123"),
        Call("GET", HOST, f"/v1beta1/{GROUP}", bad_headers, b""),
        Call("PUT", HOST, f"/v1beta1/{GROUP}", bad_headers, put_body),
    ):
        refused = fake.answer(call)
        assert (refused.status, refused.body["error"]["status"]) == (403, "PERMISSION_DENIED")
        assert refused.body["error"]["details"][0]["reason"] == "ACCESS_TOKEN_SCOPE_INSUFFICIENT"

    job = tokens.issue("job@p.iam.gserviceaccount.com", ["https://www.googleapis.com/auth/cloud-platform"])
    assert (
        fake.answer(
            Call("GET", HOST, f"/v1beta1/projects/{PROJECT}/groupStats", {"authorization": f"Bearer {job}"}, b"")
        ).status
        == 401
    )
