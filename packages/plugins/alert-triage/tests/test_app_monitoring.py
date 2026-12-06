"""The eval's fake Cloud Monitoring, driven by the plugin's own `MonitoringClient`."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from urllib.parse import urlencode

import httpx
import pytest
from alert_triage.monitoring import MonitoringClient, MonitoringError
from at_support import DATA, PLUGIN, app_module

Call, Log = app_module("exchange").Call, app_module("exchange").Log
FakeMonitoring = app_module("fake_monitoring").Monitoring
sign_in = app_module("fake_google_sign_in")

PROBES = DATA / "monitoring"
PROJECT = "general-envs-poc-20260824"
HOST = "monitoring.googleapis.com"
TOKEN = "ya29.reader-" + "0" * 20
READ = "https://www.googleapis.com/auth/monitoring.read"
WAL = "cloudsql.googleapis.com/database/disk/bytes_used_by_data_type"
MEMORY = json.loads((PROBES / "memory-utilization-2026-11-05.json").read_text())["timeSeries"]
NOW = 1794175346.0


def recorded(name: str) -> dict:
    """A recorded Monitoring answer by file name."""
    return json.loads((PROBES / name).read_text())


ALERTS = recorded("alerts-2026-11-02_03.json")["alerts"] + recorded("alerts.json")["alerts"]
SERIES = recorded("wal-timeseries-2026-11-03.json")["timeSeries"] + MEMORY


class Wired:
    """A fake Monitoring holding the recorded alerts and series, and the plugin's client talking to it."""

    def __init__(self, tmp_path, authorized=None, *, holder=None, accounts=None) -> None:
        """Seed the project with both recorded alert pages, the WAL series and the memory series."""
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl", clock=lambda: NOW)
        if authorized is None and holder is None:
            authorized = lambda token: token == TOKEN  # noqa: E731
        self.fake = FakeMonitoring(
            self.log,
            project=PROJECT,
            authorized=authorized,
            holder=holder,
            accounts=accounts,
            alerts=ALERTS,
            series=SERIES,
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Hand the request to the fake as the sidecar's server will."""
        url = request.url
        call = Call(request.method, url.host, url.path, dict(request.headers), request.content, url.query.decode())
        answer = self.fake.answer(call)
        return httpx.Response(answer.status, json=answer.body)

    def client(self, token: str = TOKEN) -> MonitoringClient:
        """The plugin's `MonitoringClient` on the real host, its requests answered by the fake."""
        return MonitoringClient(PROJECT, token=lambda: token, transport=httpx.MockTransport(self.handler))

    def get(self, kind: str, query: dict[str, str], *, project: str = PROJECT, header: str | None = f"Bearer {TOKEN}"):
        """One GET of `alerts` or `timeSeries` with this query."""
        headers = {"authorization": header} if header else {}
        return self.fake.answer(Call("GET", HOST, f"/v3/projects/{project}/{kind}", headers, b"", urlencode(query)))

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def wired(tmp_path) -> Wired:
    """One fake Monitoring per test."""
    return Wired(tmp_path)


def test_alerts_come_back_from_the_cutoff_on_newest_first(wired):
    """`open_time >=` keeps an alert opened on the cutoff's second and drops the one before it."""
    opened = sorted(datetime.fromisoformat(alert["openTime"]) for alert in ALERTS)
    cutoff = opened[-3]
    with wired.client() as client:
        every = client.alerts(opened_after=datetime(2026, 1, 1, tzinfo=UTC))
        late = client.alerts(opened_after=cutoff)

    assert len(every) == len(ALERTS)
    assert [alert.open_time for alert in every] == sorted(opened, reverse=True)
    assert [alert.open_time for alert in late] == sorted(opened[-3:], reverse=True)
    assert late[0].policy_display_name and late[0].name.startswith(f"projects/{PROJECT}/alerts/")
    assert wired.logged()[1] | {"seq": 0} == {
        "seq": 0,
        "time": NOW,
        "app": "monitoring",
        "method": "alerts.list",
        "filter": f'open_time >= "{cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")}"',
        "returned": 3,
        "names": [alert.name for alert in late],
        "status": 200,
    }


def test_a_window_with_no_alert_is_the_recorded_empty_body(wired):
    """Monitoring answers `{}` and not an empty list, which the plugin reads as no alerts."""
    answer = wired.get("alerts", {"filter": 'open_time >= "2027-01-01T00:00:00Z"'})

    assert answer.body == recorded("alerts-before-1015.json") == {}
    with wired.client() as client:
        assert client.alerts(opened_after=datetime(2027, 1, 1, tzinfo=UTC)) == []


@pytest.mark.parametrize(
    "text",
    [
        'open_time >= "2026-11-05T00:00:00.5Z"',
        'open_time >= "2026-11-05T00:00:00+00:00"',
        'open_time > "2026-11-05T00:00:00Z"',
        'open_time >= "2026-13-45T25:61:61Z"',
        'policy.displayName : "WAL"',
        'open_time >= "٢٠٢٦-11-05T00:00:00Z"',
    ],
)
def test_an_alerts_filter_the_fake_cannot_read_is_the_apis_400(wired, text):
    """A fractional cutoff is what the real API refused on 2026-11-05; the plugin raises the API's message."""
    answer = wired.get("alerts", {"filter": text})

    assert (answer.status, answer.body["error"]["status"]) == (400, "INVALID_ARGUMENT")
    assert set(answer.body["error"]) == set(recorded("alerts-wal.json")["error"])


def test_the_plugin_raises_the_refusals_own_message(wired):
    """`MonitoringError` carries `error.message`, which the agent then reads as tool text."""
    with wired.client("ya29.stranger") as client, pytest.raises(MonitoringError, match="invalid authentication"):
        client.alerts(opened_after=datetime(2026, 11, 1, tzinfo=UTC))


def test_a_series_is_found_by_its_metric_and_labels_and_cut_to_the_window(wired):
    """The window is (start, end]: the point ending on `start` is left out and the one on `end` kept."""
    ends = sorted(datetime.fromisoformat(p["interval"]["endTime"]) for p in SERIES[0]["points"])
    start, end = ends[10], ends[20]
    text = f'metric.type = "{WAL}" AND metric.labels.data_type = "Wal" resource.label.region="us-east1"'
    with wired.client() as client:
        found = client.time_series(text, start=start, end=end)
        other = client.time_series(
            f'  metric.type = "{WAL}" AND metric.labels.data_type = "Xlog" ', start=start, end=end
        )
        early = client.time_series(f'metric.type = "{WAL}"', start=datetime(2020, 1, 1, tzinfo=UTC), end=ends[0])

    assert [moment for moment, _ in found[0].points] == ends[11:21]
    assert (found[0].metric_type, found[0].metric_labels) == (WAL, {"data_type": "Wal"})
    assert other == [] and len(early[0].points) == 1
    assert [line["returned"] for line in wired.logged()] == [1, 0, 1]


def test_each_recorded_value_type_reaches_the_plugin_typed(wired):
    """INT64 arrives as a string and DOUBLE as a number, and the plugin's client reads both."""
    window = {"start": datetime(2026, 11, 1, tzinfo=UTC), "end": datetime(2026, 11, 10, tzinfo=UTC)}
    with wired.client() as client:
        wal = client.time_series(f'metric.type = "{WAL}"', **window)
        memory = client.time_series(f'metric.type = "{MEMORY[0]["metric"]["type"]}"', **window)

    assert type(wal[0].points[0][1]) is int and type(memory[0].points[0][1]) is float
    assert len(memory) == len(MEMORY)


@pytest.mark.parametrize(
    "query",
    [
        {"filter": 'resource.type = "cloudsql_database"'},
        {"filter": f'metric.type = "{WAL}" AND metric.type = "other"'},
        {"filter": f'metric.type != "{WAL}"'},
        {"filter": f'metric.type : "{WAL}"'},
        {"filter": f'metric.type = "{WAL}" OR resource.type = "x"'},
        {"filter": f'metric.type = "{WAL}" AND'},
        {"filter": f'metric.type = "{WAL}" AND metric.labels.data_type != "Wal"'},
        {"filter": f'metric.type = "{WAL}" AND resource.type != "cloudsql_database"'},
        {"filter": f'metric.type = "{WAL}" and resource.type = "cloudsql_database"'},
        {"filter": f'metric.type = "{WAL}"resource.type = "cloudsql_database"'},
        {"filter": f'metric.type = "{WAL}"AND resource.type = "cloudsql_database"'},
        {"filter": f'metric.type = "{WAL}" AND project = "p"'},
        {"filter": ""},
        {"interval.endTime": "yesterday"},
        {"interval.endTime": "2026-11-04T00:00:00"},
        {"interval.endTime": "20261104T000000Z"},
        {"interval.endTime": "2026-11-04 00:00:00Z"},
        {"interval.endTime": None},
        {"interval.startTime": "2026-11-05T00:00:00Z"},
        {"interval.startTime": "soon"},
    ],
)
def test_a_series_request_the_fake_cannot_read_is_400(wired, query):
    """A filter needs exactly one `metric.type =`, and the interval an end with a zone, not before its start."""
    asked = {"filter": f'metric.type = "{WAL}"', "interval.endTime": "2026-11-04T00:00:00Z", **query}
    answer = wired.get("timeSeries", {key: value for key, value in asked.items() if value is not None})

    assert (answer.status, answer.body["error"]["status"]) == (400, "INVALID_ARGUMENT")


def test_a_series_request_with_no_start_reads_the_point_at_its_end(wired):
    """An interval with only an end is that one moment: the point ending then comes back, and no other."""
    point = SERIES[0]["points"][0]
    asked = {"filter": f'metric.type = "{WAL}"', "interval.endTime": point["interval"]["endTime"]}
    answer = wired.get("timeSeries", asked)
    between = wired.get("timeSeries", {**asked, "interval.endTime": "2026-11-03T18:00:30Z"})

    assert [series["points"] for series in answer.body["timeSeries"]] == [[point]]
    assert (between.status, between.body) == (200, {})
    both = {**asked, "interval.startTime": asked["interval.endTime"]}
    assert wired.get("timeSeries", both).body == {}


@pytest.mark.parametrize("field", ["alerts", "series"])
def test_a_seed_time_with_no_zone_is_refused_when_the_world_is_built(tmp_path, field):
    """A time with no zone cannot be compared with a request's, so the scenario is refused before any call."""
    alert = {**ALERTS[0], "openTime": "2026-11-05T19:05:28"}
    point = {"interval": {"endTime": "2026-11-03T18:00:00"}, "value": {"int64Value": "1"}}
    seeds = (
        {"alerts": [alert], "series": []}
        if field == "alerts"
        else {"alerts": [], "series": [{**SERIES[0], "points": [point]}]}
    )
    log = Log(tmp_path / "calls.jsonl")

    with pytest.raises(ValueError, match="no zone"):
        FakeMonitoring(log, project=PROJECT, authorized=lambda _: True, **seeds)


@pytest.mark.parametrize("header", [None, TOKEN, f"Basic {TOKEN}", "Bearer ya29.stranger"])
def test_a_call_without_a_read_token_gets_nothing(wired, header):
    """No token, another scheme or a token the world did not issue is 401."""
    answer = wired.get("alerts", {}, header=header)

    assert answer.status == 401 and "alerts" not in answer.body


def test_what_the_fake_does_not_answer_is_a_logged_refusal(wired):
    """Another project is 403; a write, another path or another host is 404."""
    bearer = {"authorization": f"Bearer {TOKEN}"}
    asked = [
        Call("GET", HOST, "/v3/projects/another-project/alerts", bearer, b""),
        Call("POST", HOST, f"/v3/projects/{PROJECT}/timeSeries", bearer, b"{}"),
        Call("GET", HOST, f"/v3/projects/{PROJECT}/alertPolicies", bearer, b""),
        Call("GET", "logging.googleapis.com", f"/v3/projects/{PROJECT}/alerts", bearer, b""),
    ]

    assert [wired.fake.answer(call).status for call in asked] == [403, 404, 404, 404]
    assert [line["method"] for line in wired.logged()] == ["alerts.list", "unknown", "unknown", "unknown_host"]


def test_the_answers_have_the_fields_the_recorded_answers_have(wired):
    """An alert and a series go out as they were recorded, and a full page carries `totalSize`."""
    alerts = wired.get("alerts", {}).body
    window = {"interval.startTime": "2026-11-01T00:00:00Z", "interval.endTime": "2026-11-10T00:00:00Z"}
    series = wired.get("timeSeries", {"filter": f'metric.type = "{WAL}"', **window}).body

    assert set(alerts) == set(recorded("alerts-2026-11-02_03.json")) and alerts["totalSize"] == len(ALERTS)
    assert sorted(alerts["alerts"], key=json.dumps) == sorted(ALERTS, key=json.dumps)
    assert series["timeSeries"] == [SERIES[0]]


def test_nothing_a_caller_does_changes_what_the_fake_holds(wired):
    """A caller may write into an answer; the next answer and the state are as seeded."""
    first = wired.get("alerts", {})
    first.body["alerts"][0]["state"] = "changed"
    first.body["alerts"].clear()

    assert len(wired.get("alerts", {}).body["alerts"]) == len(ALERTS)
    assert "changed" not in json.dumps(wired.get("alerts", {}).body)
    assert wired.fake.state()["alerts"][0] == max(ALERTS, key=lambda alert: alert["openTime"])["name"]


def test_the_recorded_presence_filter_refusal_matches_alerts_wal_byte_for_byte(wired):
    """M4: `policy.displayName : "WAL"` returns the exact recorded 400 body from `alerts-wal.json`."""
    answer = wired.get("alerts", {"filter": 'policy.displayName : "WAL"'})

    assert (answer.status, answer.body) == (400, recorded("alerts-wal.json"))


def test_a_presence_filter_on_another_field_formats_its_member_and_value(wired):
    """Any non-label presence filter formats its own member path and escapes its value in the recorded template."""
    answer = wired.get("alerts", {"filter": 'resource.type : "cloudsql"'})
    escaped = wired.get("alerts", {"filter": 'resource.type : "a\\b\nc"'})

    assert answer.status == 400
    message = answer.body["error"]["message"]
    assert 'value: "resource"' in message and 'value: "type"' in message and 'values: "cloudsql"' in message
    assert 'Presence filtering is only supported for "metric.labels" and "resource.labels".' in message
    assert 'values: "a\\\\b\\nc"' in escaped.body["error"]["message"]


def test_the_reader_token_the_sign_in_fake_mints_is_the_one_it_takes(tmp_path):
    """Joined as the world joins them: documented scopes read, wrong scope is 403, another account is 401."""
    tokens = sign_in.GoogleSignIn(
        Log(tmp_path / "sign-in.jsonl"), clients={}, refresh_tokens={}, service_accounts={}, minters={}
    )
    reader_account = "alert-triage-reader@p.iam.gserviceaccount.com"
    wired = Wired(tmp_path, holder=tokens.holder, accounts=(reader_account,))
    accepted = (
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/monitoring",
        READ,
    )
    series_query = {"filter": f'metric.type = "{WAL}"', "interval.endTime": "2026-11-04T00:00:00Z"}
    for scope in accepted:
        token = tokens.issue(reader_account, [scope])
        assert wired.get("alerts", {}, header=f"Bearer {token}").status == 200
        assert wired.get("timeSeries", series_query, header=f"Bearer {token}").status == 200

    wrong_scope = tokens.issue(reader_account, ["https://www.googleapis.com/auth/logging.read"])
    for kind, query in (("alerts", {}), ("timeSeries", series_query)):
        refused = wired.get(kind, query, header=f"Bearer {wrong_scope}")
        assert (refused.status, refused.body["error"]["status"]) == (403, "PERMISSION_DENIED")
        assert refused.body["error"]["details"][0]["reason"] == "ACCESS_TOKEN_SCOPE_INSUFFICIENT"

    job = tokens.issue("job@p.iam.gserviceaccount.com", ["https://www.googleapis.com/auth/cloud-platform"])
    assert wired.get("alerts", {}, header=f"Bearer {job}").status == 401
    assert wired.get("alerts", {}, header="Bearer ya29.stranger").status == 401


def test_token_check_requires_exactly_one_auth_mode(tmp_path):
    """Passing neither or both of `authorized` and `holder` fails when the fake is built."""
    log = Log(tmp_path / "calls.jsonl")
    with pytest.raises(ValueError, match="either authorized or holder"):
        FakeMonitoring(log, project=PROJECT, alerts=[], series=[])
    with pytest.raises(ValueError, match="either authorized or holder"):
        FakeMonitoring(log, project=PROJECT, authorized=lambda _: True, holder=lambda _: None, alerts=[], series=[])


def test_the_fake_answers_only_for_the_host_its_contract_names():
    """`HOSTS` is the contract's `Fake answers for:` line."""
    contract = (PLUGIN / "evals" / "apps" / "contracts" / "cloud-monitoring.md").read_text()
    named = re.search(r"^\*\*Fake answers for:\*\* (.+)$", contract, re.MULTILINE)

    assert named is not None and tuple(named[1].split(", ")) == FakeMonitoring.HOSTS


def test_the_log_holds_the_filters_and_never_a_token(wired):
    """A verifier reads which cutoff and which metric were asked for; a token is in no line."""
    wired.get("alerts", {"filter": 'open_time >= "2026-11-05T00:00:00Z"'})
    wired.get("timeSeries", {"filter": f'metric.type = "{WAL}"', "interval.endTime": "2026-11-04T00:00:00Z"})
    wired.get("alerts", {}, header="Bearer ya29.stranger")

    text = wired.log.path.read_text()
    assert WAL in text and "2026-11-05T00:00:00Z" in text
    assert TOKEN not in text and "ya29." not in text
