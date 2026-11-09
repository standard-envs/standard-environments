import json
from datetime import UTC, datetime

import httpx
import pytest
from alert_triage.monitoring import MonitoringClient, MonitoringError
from at_support import DATA

PROBES = DATA / "monitoring"
PROJECT = "general-envs-poc-20260824"
BASE = "https://monitoring.test"


def _body(name: str) -> dict:
    """A recorded Monitoring API response by file name."""
    return json.loads((PROBES / name).read_text())


def _client(handler, seen: list[httpx.Request] | None = None) -> MonitoringClient:
    """A Monitoring client that sends every request through `handler`, and into `seen` when given."""

    def record(request: httpx.Request) -> httpx.Response:
        """Remember the request in `seen`, if any, and answer it with `handler`."""
        if seen is not None:
            seen.append(request)
        return handler(request)

    return MonitoringClient(PROJECT, token=lambda: "tok", base_url=BASE, transport=httpx.MockTransport(record))


def test_alerts_parse_the_recorded_window():
    """Alerts parse the recorded window."""
    client = _client(lambda r: httpx.Response(200, json=_body("alerts-2026-11-02_03.json")))
    alerts = client.alerts(opened_after=datetime(2026, 11, 2, tzinfo=UTC))
    assert len(alerts) == 47
    first = alerts[0]
    assert first.policy_display_name == "ge-dev-pg disk above 80 percent"
    assert first.state == "CLOSED"
    assert first.open_time == datetime(2026, 11, 3, 16, 25, 51, tzinfo=UTC)
    assert first.close_time == datetime(2026, 11, 3, 17, 10, 54, tzinfo=UTC)
    assert first.resource_type == "cloudsql_database"
    assert first.resource_labels["database_id"] == f"{PROJECT}:ge-dev-pg"
    assert first.metric_type == "cloudsql.googleapis.com/database/disk/utilization"


def test_alerts_follow_the_page_token_and_send_the_open_time_filter():
    """Alerts follow the page token and send the open time filter."""
    page1 = _body("alerts.json")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the follow-up page when a page token is sent, the first page otherwise."""
        if "pageToken" in request.url.params:
            return httpx.Response(200, json=_body("alerts-2026-11-02_03.json"))
        return httpx.Response(200, json=page1)

    alerts = _client(handler, seen).alerts(opened_after=datetime(2026, 11, 2, tzinfo=UTC))
    assert len(alerts) == 20 + 47
    assert seen[1].url.params["pageToken"] == page1["nextPageToken"]
    assert seen[0].url.params["filter"] == 'open_time >= "2026-11-02T00:00:00Z"'
    assert str(seen[0].url).startswith(f"{BASE}/v3/projects/{PROJECT}/alerts")
    assert seen[0].headers["authorization"] == "Bearer tok"


def test_an_empty_window_is_no_alerts():
    """An empty window is no alerts."""
    client = _client(lambda r: httpx.Response(200, json=_body("alerts-before-1015.json")))
    assert client.alerts(opened_after=datetime(2026, 10, 1, tzinfo=UTC)) == []


def test_an_api_refusal_raises_with_its_message():
    """An api refusal raises with its message."""
    client = _client(lambda r: httpx.Response(400, json=_body("alerts-wal.json")))
    with pytest.raises(MonitoringError, match="Presence filtering is only supported"):
        client.alerts(opened_after=datetime(2026, 11, 2, tzinfo=UTC))


def test_time_series_returns_points_oldest_first():
    """Time series returns points oldest first."""
    seen: list[httpx.Request] = []
    client = _client(lambda r: httpx.Response(200, json=_body("wal-timeseries-2026-11-03.json")), seen)
    metric = "cloudsql.googleapis.com/database/disk/bytes_used_by_data_type"
    series = client.time_series(
        f'metric.type = "{metric}"',
        start=datetime(2026, 11, 3, tzinfo=UTC),
        end=datetime(2026, 11, 4, tzinfo=UTC),
    )
    assert len(series) == 1
    points = series[0].points
    assert len(points) == 312
    assert points == sorted(points)
    assert points[-1] == (datetime(2026, 11, 3, 18, 0, tzinfo=UTC), 536871260)
    assert series[0].metric_labels == {"data_type": "Wal"}
    assert seen[0].url.params["interval.startTime"] == "2026-11-03T00:00:00Z"
    assert seen[0].url.params["interval.endTime"] == "2026-11-04T00:00:00Z"
    assert seen[0].url.params["filter"] == f'metric.type = "{metric}"'


def test_naive_datetimes_are_refused():
    """Naive datetimes are refused."""
    client = _client(lambda r: httpx.Response(200, json={}))
    with pytest.raises(ValueError, match="timezone"):
        client.alerts(opened_after=datetime(2026, 11, 2))


def test_interval_keeps_fractional_seconds():
    """Interval keeps fractional seconds."""
    seen: list[httpx.Request] = []
    client = _client(lambda r: httpx.Response(200, json={}), seen)
    start = datetime(2026, 11, 3, 17, 59, 59, 500000, tzinfo=UTC)
    client.time_series('metric.type = "x"', start=start, end=datetime(2026, 11, 3, 18, 1, tzinfo=UTC))
    assert seen[0].url.params["interval.startTime"] == "2026-11-03T17:59:59.500000Z"


def test_outage_samples_keep_false():
    """Outage samples keep false."""
    series = _series_from("uptime-check-passed-2026-11-03-outage.json")
    values = [value for s in series for _, value in s.points]
    assert values.count(False) == 32


def _series_from(name: str):
    """The series the client parses from a recorded response, asked over a fixed window."""
    client = _client(lambda r: httpx.Response(200, json=_body(name)))
    start = datetime(2026, 11, 5, 18, tzinfo=UTC)
    return client.time_series('metric.type = "x"', start=start, end=start)


def test_boolean_points_keep_their_value():
    """Boolean points keep their value."""
    series = _series_from("uptime-check-passed-2026-11-05.json")
    values = {value for s in series for _, value in s.points}
    assert values and all(isinstance(value, bool) for value in values)
    assert True in values


def test_double_points_parse_as_floats():
    """Double points parse as floats."""
    series = _series_from("memory-utilization-2026-11-05.json")
    values = [value for s in series for _, value in s.points]
    assert values and all(isinstance(value, float) and 0 <= value <= 1 for value in values)


def test_an_unsupported_value_type_raises():
    """An unsupported value type raises."""
    body = _body("memory-utilization-2026-11-05.json")
    body["timeSeries"][0]["points"][0]["value"] = {"stringValue": "up"}
    client = _client(lambda r: httpx.Response(200, json=body))
    start = datetime(2026, 11, 5, 18, tzinfo=UTC)
    with pytest.raises(MonitoringError, match="stringValue"):
        client.time_series('metric.type = "x"', start=start, end=start)


def test_the_client_closes_its_connection_pool():
    """The client closes its connection pool."""
    with _client(lambda r: httpx.Response(200, json={})) as client:
        assert not client.closed
    assert client.closed
