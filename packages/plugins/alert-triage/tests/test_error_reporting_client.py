"""Error Reporting v1beta1 reader: one group's stats and events, over mocked answers."""

import json
from datetime import UTC, datetime

import httpx
import pytest
from alert_triage.monitoring.error_reporting import (
    ErrorReportingClient,
    ErrorReportingError,
    group_name,
)

PROJECT = "example-project"
GROUP = f"projects/{PROJECT}/groups/abc123"
GROUP_STATS = {
    "errorGroupStats": [
        {
            "group": {"name": GROUP, "groupId": "abc123", "resolutionStatus": "OPEN"},
            "count": "7",
            "affectedUsersCount": "2",
            "firstSeenTime": "2026-11-05T19:00:00Z",
            "lastSeenTime": "2026-11-05T19:30:00Z",
        }
    ],
    "nextPageToken": "next",
}
GROUP_STATS_2 = {
    "errorGroupStats": [
        {
            "group": {"name": GROUP, "groupId": "abc123", "resolutionStatus": "OPEN"},
            "count": "1",
            "affectedUsersCount": "1",
        }
    ]
}
EVENTS = {
    "errorEvents": [
        {
            "eventTime": "2026-11-05T19:30:00Z",
            "serviceContext": {"service": "ge-litellm-poc"},
            "message": "upstream refused",
            "context": {"httpRequest": {"url": "https://example.test"}},
        }
    ]
}


def _client(handler) -> ErrorReportingClient:
    """A client over one mocked transport."""
    return ErrorReportingClient(
        PROJECT,
        token=lambda: "reader-token",
        base_url="https://errorreporting.test",
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize(
    "value",
    [
        "abc123",
        GROUP,
        f"https://console.cloud.google.com/errors/abc123?project={PROJECT}",
        f"https://console.cloud.google.com/errors/detail/abc123?project={PROJECT}",
    ],
)
def test_a_group_id_resource_name_or_console_link_names_the_group(value):
    """The mail's console link, a bare id and a resource name all name the same group."""
    assert group_name(PROJECT, value) == GROUP


def test_a_group_link_with_no_error_id_is_refused():
    """A link that is not an Error Reporting group is refused before any request."""
    with pytest.raises(ValueError, match="not an Error Reporting group"):
        group_name(PROJECT, "https://console.cloud.google.com/errors/")
    with pytest.raises(ValueError, match="not an Error Reporting group"):
        group_name(PROJECT, "a/b/c")


def test_events_sends_the_period_the_tool_chose():
    """The tool widens the API period for an older alert; the request must carry it."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the group read, then one event with the chosen period asserted."""
        if request.url.path.endswith("/groups/abc123"):
            return httpx.Response(200, json={"name": GROUP, "groupId": "abc123"})
        assert request.url.params["timeRange.period"] == "PERIOD_30_DAYS"
        return httpx.Response(200, json=EVENTS)

    assert _client(handler).events(GROUP, period="PERIOD_30_DAYS")[0].message == "upstream refused"


def test_group_stats_can_read_a_regional_group_parent():
    """A regional group's statistics must go through its location, not the global default."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the regional parent's stats with one row."""
        assert request.url.path == "/v1beta1/projects/example-project/locations/us-central1/groupStats"
        return httpx.Response(200, json={"errorGroupStats": GROUP_STATS["errorGroupStats"]})

    rows = _client(handler).group_stats(parent="projects/example-project/locations/us-central1")
    assert rows[0].group.group_id == "abc123"


def test_group_stats_reads_every_page_with_the_bearer_token():
    """Paging follows nextPageToken and keeps the period; the token is the caller's."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the first page, then the page its token names."""
        seen.append(request)
        assert request.headers["authorization"] == "Bearer reader-token"
        assert request.url.path == f"/v1beta1/projects/{PROJECT}/groupStats"
        assert request.url.params["timeRange.period"] == "PERIOD_1_DAY"
        return httpx.Response(200, json=GROUP_STATS if "pageToken" not in request.url.params else GROUP_STATS_2)

    with _client(handler) as client:
        rows = client.group_stats()
    assert [row.count for row in rows] == [7, 1]
    assert [row.group.group_id for row in rows] == ["abc123", "abc123"]
    assert seen[1].url.params["pageToken"] == "next"


def test_events_reads_the_exact_group_then_its_events():
    """The group is read first (404 refuses before events), then its id selects the events."""
    paths: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the group get, then the events list."""
        paths.append((request.url.path, request.url.params.get("groupId")))
        if request.url.path == f"/v1beta1/{GROUP}":
            return httpx.Response(200, json={"name": GROUP, "groupId": "abc123", "resolutionStatus": "OPEN"})
        return httpx.Response(200, json=EVENTS)

    with _client(handler) as client:
        events = client.events("https://console.cloud.google.com/errors/abc123")
    assert [event.message for event in events] == ["upstream refused"]
    assert events[0].service == "ge-litellm-poc"
    assert events[0].event_time is not None
    assert paths == [
        (f"/v1beta1/{GROUP}", None),
        (f"/v1beta1/projects/{PROJECT}/events", "abc123"),
    ]


def test_a_missing_group_is_the_api_refusal():
    """A missing group raises the API's own message; no events call follows."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the group read."""
        return httpx.Response(404, json={"error": {"message": "Requested entity was not found."}})

    with _client(handler) as client, pytest.raises(ErrorReportingError, match="Requested entity"):
        client.events("missing")


def test_a_cross_project_refusal_surfaces():
    """A permission refusal is the API's message, never an empty answer."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the group read."""
        return httpx.Response(403, json={"error": {"message": "The caller does not have permission"}})

    with _client(handler) as client, pytest.raises(ErrorReportingError, match="does not have permission"):
        client.group("abc123")


def test_a_group_answer_keeps_the_tracking_issues():
    """A read-modify-write resolver needs the links it must put back unchanged."""
    body = {
        "name": GROUP,
        "groupId": "abc123",
        "resolutionStatus": "OPEN",
        "trackingIssues": [{"url": "https://issue.test/1"}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the group."""
        return httpx.Response(200, json=body)

    with _client(handler) as client:
        group = client.group("abc123")
    assert group.tracking_issues == ({"url": "https://issue.test/1"},)
    assert json.loads(json.dumps(group.tracking_issues)) == body["trackingIssues"]


@pytest.mark.parametrize(
    ("stamp", "instant"),
    [
        ("2026-11-05T19:00:00z", datetime(2026, 11, 5, 19, 0, 0, tzinfo=UTC)),
        ("2026-11-05t19:00:00z", datetime(2026, 11, 5, 19, 0, 0, tzinfo=UTC)),
        ("2026-11-05T19:00:00.5z", datetime(2026, 11, 5, 19, 0, 0, 500000, tzinfo=UTC)),
    ],
)
def test_group_stats_reads_a_lowercase_rfc3339_time(stamp, instant):
    """RFC 3339 allows a lowercase t or z; the reader parses it as the same instant."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer one group whose first and last seen times use the lowercase form."""
        row = GROUP_STATS["errorGroupStats"][0] | {"firstSeenTime": stamp, "lastSeenTime": stamp}
        return httpx.Response(200, json={"errorGroupStats": [row]})

    with _client(handler) as client:
        (row,) = client.group_stats()
    assert row.first_seen == instant
    assert row.last_seen == instant
