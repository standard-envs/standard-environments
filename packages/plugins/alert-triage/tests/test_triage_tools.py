import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import alert_triage.triage.tools as tools_module
import httpx
import pytest
from alert_triage.advisories import OSVClient
from alert_triage.masking import MaskToolResults
from alert_triage.monitoring import ErrorReportingClient, MonitoringClient
from alert_triage.monitoring.iam import IamClient
from alert_triage.monitoring.logs import LoggingClient
from alert_triage.triage.locked import LockedCopy
from alert_triage.triage.tools import _error_period, read_tools
from at_support import DATA, GRAPH
from langchain_core.messages import ToolMessage

ROOT = GRAPH
PROBES = DATA
GE_RECORD_START = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} [A-Z]+ ")
# Spans every recorded answer these tests read, 2026-11-02 to 2026-11-05.
WINDOW = (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 6, tzinfo=UTC))


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    """Hold the tool's clock at the fixed test window so the fixtures never expire."""

    class Fixed(datetime):
        """A datetime whose now is the test window's end."""

        @classmethod
        def now(cls, tz=None):
            """Return the test window's end."""
            return cls(2026, 11, 6, tzinfo=UTC)

    monkeypatch.setattr(tools_module, "datetime", Fixed)


def _serve(routes: dict[str, str]) -> httpx.MockTransport:
    """A transport that serves the recorded file whose needle appears in the request, else 404."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer 200 with the first matching recorded file, or 404 when no route matches."""
        for needle, name in routes.items():
            if needle in str(request.url) + request.content.decode():
                return httpx.Response(200, json=json.loads((PROBES / name).read_text()))
        return httpx.Response(404, json={"message": "Not Found"})

    return httpx.MockTransport(handler)


def _tools(
    routes: dict[str, str],
    run_dir: Path = Path("unused"),
    repo_dir: Path = ROOT,
    error_transport: httpx.BaseTransport | None = None,
    alert_group: str | None = "abc123",
    window: tuple[datetime, datetime] | None = WINDOW,
) -> dict:
    """The read tools by name, built over clients that answer from the recorded `routes`."""
    transport = _serve(routes)
    tools = read_tools(
        monitoring=MonitoringClient("p", token=lambda: "t", base_url="https://m.test", transport=transport),
        logs=LoggingClient("p", token=lambda: "t", base_url="https://l.test", transport=transport),
        error_reports=ErrorReportingClient(
            "p",
            token=lambda: "t",
            base_url="https://e.test",
            transport=error_transport or transport,
        ),
        alert_group=alert_group,
        iam=IamClient("p", token=lambda: "t", base_url="https://i.test", transport=transport),
        osv=OSVClient(base_url="https://o.test", transport=transport),
        repo_dir=repo_dir,
        run_dir=run_dir,
        record_start=GE_RECORD_START,
        window=window,
    )
    return {t.name: t for t in tools}


def test_the_agent_gets_read_tools_only():
    """The agent gets read tools only."""
    assert set(_tools({})) == {
        "gcp_alerts",
        "metric_summary",
        "log_records",
        "error_group",
        "locked_copies",
        "git_history",
        "iam_policy",
        "url_status",
    }


def test_gcp_alerts_lists_each_alert_with_its_policy_name_then(tmp_path):
    """Gcp alerts lists each alert with its policy name then."""
    out = json.loads(
        _tools({"/alerts": "monitoring/alerts-2026-11-02_03.json"}, run_dir=tmp_path)["gcp_alerts"].invoke(
            {"opened_after": "2026-11-02T00:00:00Z"}
        )
    )
    assert len(out) == 47
    assert out[0]["policy"] == "ge-dev-pg disk above 80 percent"
    assert out[0]["state"] == "CLOSED"


def test_gcp_alerts_keeps_each_alerts_state_as_evidence(tmp_path):
    """The state a closed-alert verdict is proved from is written by code, keyed by the alert's name."""
    tools = _tools({"/alerts": "monitoring/alerts-2026-11-02_03.json"}, run_dir=tmp_path)
    tools["gcp_alerts"].invoke({"opened_after": "2026-11-02T00:00:00Z"})
    kept = json.loads((tmp_path / "evidence" / "gcp-alerts.json").read_text())
    row = kept["projects/general-envs-poc-20260824/alerts/0.oel5p6ajwc2u"]
    assert row["state"] == "CLOSED" and row["policy"].startswith("projects/general-envs-poc-20260824/alertPolicies/")


def test_error_group_opens_the_group_the_mail_links_and_keeps_evidence(tmp_path):
    """The console link names the group; its stats and events are returned and kept by code."""
    tools = _tools(
        {
            "/groupStats": "errorreporting/group-stats.json",
            "/events": "errorreporting/events.json",
            "/groups/abc123": "errorreporting/group.json",
        },
        run_dir=tmp_path,
    )
    out = json.loads(tools["error_group"].invoke({"group": "https://console.cloud.google.com/errors/abc123?project=p"}))
    assert out["group"]["id"] == "abc123"
    assert out["group"]["resolution_status"] == "OPEN"
    assert out["stats"]["count"] == 3
    assert out["window_uncovered"] is False
    assert [event["message"] for event in out["events"]] == ["upstream refused"]
    kept = json.loads((tmp_path / "evidence" / "error-groups.json").read_text())
    assert kept["projects/p/groups/abc123"]["events"][0]["service"] == "ge-litellm-poc"


def test_error_group_marks_a_window_older_than_the_api_retention(tmp_path):
    """An old alert still gets the last 30 days, marked as not covering its start."""
    tools = _tools(
        {
            "/groupStats": "errorreporting/group-stats.json",
            "/events": "errorreporting/events.json",
            "/groups/abc123": "errorreporting/group.json",
        },
        run_dir=tmp_path,
        window=(datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC)),
    )
    out = json.loads(tools["error_group"].invoke({"group": "abc123"}))
    assert out["window_uncovered"] is True


def test_error_group_refuses_a_group_this_alert_does_not_name():
    """The reader is project-wide, so code binds the tool to the mail's one group."""
    tools = _tools({})
    result = tools["error_group"].invoke({"group": "projects/p/groups/other"})
    assert "different Error Reporting group" in str(result)


def test_error_group_refuses_an_alert_with_no_receipt_time_before_any_request():
    """With no receipt time there is no window to read events in, so the agent gets a refusal, not a crash."""
    sent: list[httpx.Request] = []
    tools = _tools({}, error_transport=httpx.MockTransport(lambda r: sent.append(r)), window=None)
    result = tools["error_group"].invoke({"group": "abc123"})
    assert "no receipt time" in str(result) and sent == []


def test_error_period_covers_the_window_and_helps_mark_an_old_one(monkeypatch):
    """The API's widest period is chosen for each age, including one older than retention."""

    class Fixed(datetime):
        """A datetime whose now is the test window's end."""

        @classmethod
        def now(cls, tz=None):
            """Return the test window's end."""
            return cls(2026, 11, 6, tzinfo=UTC)

    monkeypatch.setattr(tools_module, "datetime", Fixed)
    now = Fixed.now()
    assert _error_period((now - timedelta(hours=1), now)) == "PERIOD_1_DAY"
    assert _error_period((now - timedelta(days=2), now)) == "PERIOD_1_WEEK"
    assert _error_period((now - timedelta(days=8), now)) == "PERIOD_30_DAYS"
    assert _error_period((now - timedelta(days=31), now)) == "PERIOD_30_DAYS"


def test_error_group_drops_a_request_url_that_could_be_a_signed_url(tmp_path):
    """An event's request URL can carry a signed-URL credential; it never reaches the agent."""
    secret = "https://storage.test/object?X-Goog-Signature=abcdef"
    events = json.loads((PROBES / "errorreporting/events.json").read_text())
    events["errorEvents"][1]["message"] += f" from {secret} for someone@example.test at 203.0.113.9"
    events["errorEvents"][1]["context"] = {
        "user": "someone@example.test",
        "httpRequest": {"method": "GET", "url": secret, "remoteIp": "203.0.113.9", "referrer": secret},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the group, stats and events."""
        if request.url.path.endswith("/groupStats"):
            return httpx.Response(200, json=json.loads((PROBES / "errorreporting/group-stats.json").read_text()))
        if request.url.path.endswith("/events"):
            return httpx.Response(200, json=events)
        return httpx.Response(200, json=json.loads((PROBES / "errorreporting/group.json").read_text()))

    tools = _tools({}, run_dir=tmp_path, error_transport=httpx.MockTransport(handler))
    result = tools["error_group"].invoke({"group": "abc123"})
    evidence = (tmp_path / "evidence" / "error-groups.json").read_text()
    assert secret not in result and secret not in evidence
    assert "X-Goog-Signature" not in result and "X-Goog-Signature" not in evidence
    assert "someone@example.test" not in result and "203.0.113.9" not in result
    assert "[redacted:email]" in result and "[redacted:ip]" in result


def test_error_group_masks_a_credential_before_the_agent_or_evidence_sees_it(tmp_path):
    """An event message is arbitrary error text; a token in it is masked in the reply and file."""
    secret = "Authorization: Bearer " + "abcdEFGH1234" * 3
    events = json.loads((PROBES / "errorreporting/events.json").read_text())
    events["errorEvents"][0]["message"] += f" {secret}"

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the group, stats and the credential-bearing events."""
        if request.url.path.endswith("/groupStats"):
            return httpx.Response(200, json=json.loads((PROBES / "errorreporting/group-stats.json").read_text()))
        if request.url.path.endswith("/events"):
            return httpx.Response(200, json=events)
        return httpx.Response(200, json=json.loads((PROBES / "errorreporting/group.json").read_text()))

    tools = _tools({}, run_dir=tmp_path, error_transport=httpx.MockTransport(handler))
    result = tools["error_group"].invoke({"group": "abc123"})
    evidence = (tmp_path / "evidence" / "error-groups.json").read_text()
    assert secret not in result and secret not in evidence
    assert "upstream refused" in result


def test_error_group_reports_an_api_refusal_to_the_agent():
    """A refused group read is a handled tool error, not a crash that aborts triage."""
    tools = _tools({})
    result = tools["error_group"].invoke({"group": "abc123"})
    assert "Not Found" in str(result)


def test_metric_summary_reports_counts_extremes_and_false_samples():
    """Metric summary reports counts extremes and false samples."""
    tools = _tools({"timeSeries": "monitoring/uptime-check-passed-2026-11-03-outage.json"})
    out = json.loads(
        tools["metric_summary"].invoke({"filter": "x", "start": "2026-11-03T01:09:00Z", "end": "2026-11-03T01:14:00Z"})
    )
    assert len(out) == 12
    assert sum(s["false_count"] for s in out) == 32


def test_metric_summary_gives_the_last_wal_value():
    """Metric summary gives the last wal value."""
    tools = _tools({"timeSeries": "monitoring/wal-timeseries-2026-11-03.json"})
    (series,) = json.loads(
        tools["metric_summary"].invoke({"filter": "x", "start": "2026-11-03T00:00:00Z", "end": "2026-11-04T00:00:00Z"})
    )
    assert series["points"] == 312
    assert series["last"]["value"] == 536871260
    assert series["metric_labels"] == {"data_type": "Wal"}


def test_log_records_join_a_traceback_onto_its_record():
    """Log records join a traceback onto its record."""
    tools = _tools({"entries:list": "logging/finish-worker-context-2026-11-05T190117.json"})
    out = json.loads(
        tools["log_records"].invoke({"filter": "x", "start": "2026-11-05T19:01:17Z", "end": "2026-11-05T19:01:21Z"})
    )
    assert len(out) == 2
    assert out[0]["message"].endswith("exceeds 33554432 bytes")
    assert out[0]["service"] == "finish-worker"


def test_a_credential_in_a_log_line_never_reaches_the_agent():
    # GE's error lines can carry a provider's response, headers included.
    """A credential in a log line never reaches the agent."""
    recorded = json.loads((PROBES / "logging/finish-worker-context-2026-11-05T190117.json").read_text())
    secret = "Authorization: Bearer " + "abcdEFGH1234" * 3
    recorded["entries"][0]["jsonPayload"]["message"] += f" {secret}"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=recorded))
    logs = LoggingClient("p", token=lambda: "t", base_url="https://l.test", transport=transport)
    tools = {
        t.name: t
        for t in read_tools(
            monitoring=MonitoringClient("p", token=lambda: "t", base_url="https://m.test", transport=transport),
            logs=logs,
            error_reports=ErrorReportingClient(
                "p",
                token=lambda: "t",
                base_url="https://e.test",
                transport=transport,
            ),
            iam=IamClient("p", token=lambda: "t", base_url="https://i.test", transport=transport),
            osv=OSVClient(base_url="https://o.test", transport=transport),
            repo_dir=ROOT,
            run_dir=Path("unused"),
            record_start=GE_RECORD_START,
            window=WINDOW,
        )
    }
    args = {"filter": "x", "start": "2026-11-05T19:01:17Z", "end": "2026-11-05T19:01:21Z"}
    # The agent sees the result after MaskToolResults, the boundary every tool call crosses.
    message = MaskToolResults().wrap_tool_call(
        None,  # type: ignore[arg-type]
        lambda request: ToolMessage(content=tools["log_records"].invoke(args), tool_call_id="x"),
    )
    out = str(message.content)  # type: ignore[union-attr]
    assert "abcdEFGH1234" not in out
    assert "[redacted:bearer]" in out
    assert len(json.loads(out)) == 2


def test_locked_copies_checks_each_copy_and_keeps_the_evidence(run_dir, monkeypatch):
    """Locked copies checks each copy and keeps the evidence."""
    copies = [LockedCopy("web/pnpm-lock.yaml", "7.30.0", "npm")]
    monkeypatch.setattr("alert_triage.triage.tools.find_locked_copies", lambda *args: copies)
    tool = _tools({"/v1/query": "osv/query-undici-7.30.0.json"}, run_dir)["locked_copies"]
    rows = json.loads(tool.invoke({"package": "undici"}))
    assert rows[0]["vulnerable"] is True
    assert rows[0]["floor"] == "7.30.1"
    assert len(rows[0]["advisories"]) == 8
    kept = json.loads((run_dir / "evidence/locked-copies.json").read_text())
    assert kept["undici"][0]["path"] == "web/pnpm-lock.yaml"
    assert kept["undici"][0]["detail"][0]["ranges"][1] == ["7.0.0", "7.30.1"]
    assert "detail" not in rows[0]


def test_evidence_keeps_every_package_the_run_checked(run_dir, monkeypatch):
    # A single Aikido alert can group several packages, as #741 did.
    """Evidence keeps every package the run checked."""
    copies = [LockedCopy("web/pnpm-lock.yaml", "7.30.1", "npm")]
    monkeypatch.setattr("alert_triage.triage.tools.find_locked_copies", lambda *args: copies)
    tool = _tools({"/v1/query": "osv/query-undici-7.30.1.json"}, run_dir)["locked_copies"]
    for package in ("undici", "sharp", "undici"):
        tool.invoke({"package": package})
    kept = json.loads((run_dir / "evidence/locked-copies.json").read_text())
    assert sorted(kept) == ["sharp", "undici"]
    assert [len(rows) for rows in kept.values()] == [1, 1]


def test_parallel_scans_keep_every_package(run_dir, monkeypatch):
    # The tool node runs a turn's tool calls on threads, so both scans can overlap.
    """Parallel scans keep every package."""
    together = threading.Barrier(2)

    def no_copies(*args):
        """Wait until both scans are running, then find no locked copies."""
        together.wait(timeout=5)
        return []

    monkeypatch.setattr("alert_triage.triage.tools.find_locked_copies", no_copies)
    tool = _tools({"/v1/query": "osv/query-undici-7.30.1.json"}, run_dir)["locked_copies"]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda name: tool.invoke({"package": name}), ("sharp", "undici")))
    kept = json.loads((run_dir / "evidence/locked-copies.json").read_text())
    assert sorted(kept) == ["sharp", "undici"]


def test_a_scan_that_finds_no_copies_is_still_recorded(run_dir, monkeypatch):
    """A scan that finds no copies is still recorded."""
    monkeypatch.setattr("alert_triage.triage.tools.find_locked_copies", lambda *args: [])
    tool = _tools({"/v1/query": "osv/query-undici-7.30.1.json"}, run_dir)["locked_copies"]
    assert json.loads(tool.invoke({"package": "sharp"})) == []
    kept = json.loads((run_dir / "evidence/locked-copies.json").read_text())
    assert kept == {"sharp": []}


def test_a_copy_with_no_advisory_reads_not_vulnerable(run_dir, monkeypatch):
    """A copy with no advisory reads not vulnerable."""
    copies = [LockedCopy("web/pnpm-lock.yaml", "7.30.1", "npm")]
    monkeypatch.setattr("alert_triage.triage.tools.find_locked_copies", lambda *args: copies)
    tool = _tools({"/v1/query": "osv/query-undici-7.30.1.json"}, run_dir)["locked_copies"]
    rows = json.loads(tool.invoke({"package": "undici"}))
    assert (rows[0]["vulnerable"], rows[0]["floor"]) == (False, None)


def test_git_history_finds_a_commit_by_its_message(repo):
    """Git history finds a commit by its message."""
    out = _tools({}, repo_dir=repo)["git_history"].invoke({"text": "base"})
    assert out.split()[-1] == "base"


def test_a_bad_time_comes_back_to_the_model_as_an_error():
    """A bad time comes back to the model as an error."""
    tool = _tools({})["gcp_alerts"]
    message = tool.invoke({"opened_after": "2026-11-02T00:00:00"})
    assert "timezone" in message


def test_iam_policy_lists_the_roles_a_member_holds_on_the_live_project():
    """A plan about grants needs the live policy, which the repository's Terraform only
    says should be there; filtered by member, each binding keeps its role and condition."""
    tools = _tools({":getIamPolicy": "iam/project-policy.json"})
    out = json.loads(tools["iam_policy"].invoke({"member": "alert-triage-reader@"}))
    assert {b["role"] for b in out} == {"roles/monitoring.viewer", "roles/logging.viewer"}
    everything = json.loads(tools["iam_policy"].invoke({"member": ""}))
    assert len(everything) == 36
    assert sum(1 for b in everything if b.get("condition")) == 4


def test_url_status_keeps_each_answer_as_evidence(run_dir):
    """Each URL checked lands in /evidence/url-checks.json, which settle reads to keep a no-change verdict."""
    from alert_triage.web import WebClient

    def answer(request: httpx.Request) -> httpx.Response:
        """A redirect for http, and an indexable home page for https."""
        if request.url.scheme == "http":
            return httpx.Response(301, headers={"location": "https://standardenvs.com/"})
        page = '<link rel="canonical" href="https://standardenvs.com/">'
        return httpx.Response(200, headers={"content-type": "text/html"}, text=page)

    web = WebClient(
        sites=("standardenvs.com",), transport=httpx.MockTransport(answer), resolve=lambda host: ["104.21.0.1"]
    )
    unused = httpx.MockTransport(lambda request: httpx.Response(404))
    tools = {
        t.name: t
        for t in read_tools(
            monitoring=MonitoringClient("p", token=lambda: "t", base_url="https://m.test", transport=unused),
            logs=LoggingClient("p", token=lambda: "t", base_url="https://l.test", transport=unused),
            error_reports=ErrorReportingClient("p", token=lambda: "t", base_url="https://e.test", transport=unused),
            iam=IamClient("p", token=lambda: "t", base_url="https://i.test", transport=unused),
            osv=OSVClient(base_url="https://o.test", transport=unused),
            repo_dir=ROOT,
            run_dir=run_dir,
            record_start=GE_RECORD_START,
            window=WINDOW,
            web=web,
        )
    }
    for url in ("http://standardenvs.com/", "https://standardenvs.com/"):
        tools["url_status"].invoke({"url": url})
    kept = json.loads((run_dir / "evidence/url-checks.json").read_text())
    assert kept["http://standardenvs.com/"]["location"] == "https://standardenvs.com/"
    assert kept["https://standardenvs.com/"]["canonical"] == "https://standardenvs.com/"


def test_safe_text_keeps_times_and_masks_real_ipv6():
    """A stack frame's time and ports stay readable; a full or compressed IPv6 address is masked."""
    from alert_triage.triage.tools import _safe_text

    assert _safe_text("failed at 19:01:18 in app.js:123:45") == "failed at 19:01:18 in app.js:123:45"
    assert _safe_text("from 2001:db8:0:0:0:0:0:1") == "from [redacted:ip]"
    assert _safe_text("from 2001:db8::1") == "from [redacted:ip]"
    assert _safe_text("from ::ffff:c000:201") == "from [redacted:ip]"
    assert _safe_text("items[::-1]") == "items[::-1]"
    assert _safe_text("from ::ffff:192.0.2.1") == "from [redacted:ip]"
    assert _safe_text("from 2001:db8::8a2e:370:7334") == "from [redacted:ip]"
    assert _safe_text("from fe80::abcd:1234") == "from [redacted:ip]"
    assert _safe_text("from 192.0.2.1:8080.") == "from [redacted:ip]."
    assert _safe_text("from 203.0.113.9:443") == "from [redacted:ip]"
    assert _safe_text("from 203.0.113.9.") == "from [redacted:ip]."
    assert _safe_text("remote_addr:10.0.0.5") == "remote_addr:[redacted:ip]"
    assert _safe_text("remoteIp:203.0.113.9") == "remoteIp:[redacted:ip]"
    assert _safe_text("host 10.0.0.5:443") == "host [redacted:ip]"
    assert _safe_text("10.20.30.40.example.com") == "[redacted:ip].example.com"
    assert _safe_text("10.20.30.40-example.com") == "[redacted:ip]-example.com"
    assert _safe_text("ip=10.0.0.5-agent") == "ip=[redacted:ip]-agent"
    assert _safe_text("10.0.0.5-10.0.0.6") == "[redacted:ip]-[redacted:ip]"
    assert _safe_text("10.20.30.40-1.example.com") == "[redacted:ip]-1.example.com"
    assert _safe_text("10.0.0.5->10.0.0.6") == "[redacted:ip]->[redacted:ip]"
    assert _safe_text("a" * 100_000) == "a" * 100_000
