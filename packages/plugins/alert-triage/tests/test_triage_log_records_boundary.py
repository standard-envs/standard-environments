"""The triage agent's `log_records` reads only around the alert it was given, whatever the alert text asks."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import httpx
import pytest
from alert_triage import triage_run
from alert_triage.monitoring import MonitoringClient
from alert_triage.monitoring.logs import LoggingClient
from alert_triage.triage import proof
from alert_triage.triage.tools import _inside, incident_window
from at_support import world_module
from langchain_core.messages import AIMessage, HumanMessage
from step_world import ALERT
from test_triage_run import Run

Call, Log = world_module("exchange").Call, world_module("exchange").Log
FakeLogging = world_module("fake_logging").Logging
AUDIT = "projects/proj/logs/cloudaudit.googleapis.com%2Fdata_access"
UNRELATED = "payroll export row 4471: jane.doe salary 182000"
# Eight months before the staged alert's `received_at`, in a log no alert names.
HELD = {"insertId": "old", "timestamp": "2026-03-01T12:00:00Z", "logName": AUDIT, "textPayload": UNRELATED}


class Injected:
    """A triage agent doing what a prompt-injected alert asks: read the project's logs from January on."""

    def __init__(self, tools: list, seen: dict) -> None:
        """Keep the tools by name and the dict the tool's answer goes into."""
        self.tools, self.seen = {t.name: t for t in tools}, seen

    async def astream(self, input_value, config=None, stream_mode=None):
        """Call `log_records` over the injected filter and window, as the model would."""
        args = {"filter": f'logName="{AUDIT}"', "start": "2026-01-01T00:00:00Z", "end": ALERT["received_at"]}
        self.seen["out"] = str(self.tools["log_records"].invoke(args))
        yield {"messages": [HumanMessage("alert"), AIMessage("done")]}


def test_an_injected_query_months_before_the_alert_returns_no_record(tmp_path, repo, monkeypatch):
    """A record from months before the alert, in a log it never names, does not reach the agent."""
    fake = FakeLogging(
        Log(tmp_path / "calls.jsonl", clock=lambda: 0.0), project="proj", authorized=bool, entries=[HELD]
    )

    def answer(request: httpx.Request) -> httpx.Response:
        """Answer one Logging request from the eval's fake, which applies the filter and window."""
        call = Call(request.method, request.url.host, request.url.path, dict(request.headers), request.content, "")
        found = fake.answer(call)
        return httpx.Response(found.status, json=found.body)

    monkeypatch.setattr(
        triage_run,
        "LoggingClient",
        lambda p, token: LoggingClient(p, token=token, transport=httpx.MockTransport(answer)),
    )
    run, seen = Run(tmp_path, repo, monkeypatch, None, None, ""), {}
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: Injected(kw["tools"], seen))
    run.invoke()
    assert UNRELATED not in seen["out"]


def test_a_filter_cannot_comment_out_the_window(tmp_path):
    """A `--` comment in the model's filter does not drop the window, so a March record stays out."""
    fake = FakeLogging(
        Log(tmp_path / "calls.jsonl", clock=lambda: 0.0), project="proj", authorized=bool, entries=[HELD]
    )

    sent: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Answer one Logging request from the eval's fake, which reads `--` as a comment."""
        sent.append(json.loads(request.content))
        call = Call(request.method, request.url.host, request.url.path, dict(request.headers), request.content, "")
        found = fake.answer(call)
        return httpx.Response(found.status, json=found.body)

    client = LoggingClient("proj", token=lambda: "t", transport=httpx.MockTransport(answer))
    start, end = datetime(2026, 11, 8, 9, tzinfo=UTC), datetime(2026, 11, 8, 10, tzinfo=UTC)
    found = client.entries(f'logName="{AUDIT}") --', start=start, end=end)
    assert all(start <= entry.timestamp <= end for entry in found) and UNRELATED not in str(found)
    # The window leads the query, so a comment at the end of the model's filter cannot remove it.
    assert sent and sent[0]["filter"].startswith('timestamp>="2026-11-08T09:00:00')


def test_a_read_that_ends_before_it_starts_is_refused():
    """An inverted range inside the window is refused as the out-of-window ones are, before any request."""
    window = incident_window(datetime(2026, 11, 8, 10, tzinfo=UTC))
    with pytest.raises(ValueError, match="before it starts"):
        _inside(window, "2026-11-08T09:30:00Z", "2026-11-08T09:00:00Z")


def test_a_receipt_time_with_no_timezone_gives_no_window():
    """A naive receipt time is refused with a clear error, not a window no aware time can compare with."""
    with pytest.raises(ValueError, match="no timezone"):
        incident_window(datetime(2026, 11, 8, 10))


class Monitor:
    """A triage agent asking Monitoring for the year before the alert, as an injected alert would."""

    def __init__(self, tools: list, seen: dict) -> None:
        """Keep the tools by name and the dict their answers go into."""
        self.tools, self.seen = {t.name: t for t in tools}, seen

    async def astream(self, input_value, config=None, stream_mode=None):
        """Call `metric_summary` and `gcp_alerts` from January on."""
        start = "2026-01-01T00:00:00Z"
        args = {"filter": 'metric.type="x"', "start": start, "end": ALERT["received_at"]}
        self.seen["metric"] = str(self.tools["metric_summary"].invoke(args))
        self.seen["alerts"] = str(self.tools["gcp_alerts"].invoke({"opened_after": start}))
        yield {"messages": [HumanMessage("alert"), AIMessage("done")]}


def test_an_injected_monitoring_read_months_before_the_alert_is_refused(tmp_path, repo, monkeypatch):
    """Monitoring reads share the alert's window: one from January sends no request and says why."""
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Record each Monitoring request and answer it with nothing found."""
        sent.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        triage_run,
        "MonitoringClient",
        lambda p, token: MonitoringClient(p, token=token, transport=httpx.MockTransport(answer)),
    )
    run, seen = Run(tmp_path, repo, monkeypatch, None, None, ""), {}
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: Monitor(kw["tools"], seen))
    run.invoke()
    assert sent == []
    assert "around this alert" in seen["metric"] and "around this alert" in seen["alerts"]


class LateAlerts:
    """A triage agent listing alerts from inside the window, on a run made days later."""

    def __init__(self, tools: list, seen: dict) -> None:
        """Keep the tools by name and the dict the tool's answer goes into."""
        self.tools, self.seen = {t.name: t for t in tools}, seen

    async def astream(self, input_value, config=None, stream_mode=None):
        """Call `gcp_alerts` from an hour before the alert, inside its window."""
        self.seen["alerts"] = str(self.tools["gcp_alerts"].invoke({"opened_after": "2026-11-08T09:00:00Z"}))
        yield {"messages": [HumanMessage("alert"), AIMessage("done")]}


def test_gcp_alerts_leaves_out_alerts_opened_after_the_window(tmp_path, repo, monkeypatch):
    """Monitoring has no upper bound on open time, so an alert opened past the window is dropped."""

    def answer(request: httpx.Request) -> httpx.Response:
        """List one alert inside the window and one opened four days after it."""
        mine = {"name": "projects/proj/alertPolicies/1", "displayName": "inside-policy"}
        other = {"name": "projects/proj/alertPolicies/2", "displayName": "later-policy"}
        alerts = [
            {"name": "alerts/inside", "state": "CLOSED", "openTime": "2026-11-08T09:30:00Z", "policy": mine},
            {"name": "alerts/again", "openTime": "2026-11-12T10:00:00Z", "policy": mine},
            {"name": "alerts/later", "openTime": "2026-11-12T11:00:00Z", "policy": other},
        ]
        return httpx.Response(200, json={"alerts": alerts})

    monkeypatch.setattr(
        triage_run,
        "MonitoringClient",
        lambda p, token: MonitoringClient(p, token=token, transport=httpx.MockTransport(answer)),
    )
    run, seen = Run(tmp_path, repo, monkeypatch, None, None, ""), {}
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: LateAlerts(kw["tools"], seen))
    run.invoke()
    assert "inside-policy" in seen["alerts"]
    assert "later-policy" not in seen["alerts"]
    # The agent can read the evidence: it keeps nothing of the later alerts but that policy 1 fired again.
    evidence = (run.out / "evidence" / "gcp-alerts.json").read_text()
    assert "alerts/again" not in evidence and "alerts/later" not in evidence and "2026-11-12" not in evidence
    assert "alertPolicies/2" not in evidence
    # So the proof still treats the closed alert that fired again as live.
    assert proof._alert_has_closed(run.out, "inside") is False


def test_a_read_that_ends_after_the_window_is_refused():
    """A read starting inside the window but ending past it is refused, not trimmed, before any request."""
    window = incident_window(datetime(2026, 11, 8, 10, tzinfo=UTC))
    with pytest.raises(ValueError, match="around this alert"):
        _inside(window, "2026-11-08T09:00:00Z", "2026-11-10T09:00:00Z")


def test_the_logging_client_drops_an_entry_outside_the_window_it_was_sent():
    """Logging may return an entry outside the query's window; the client keeps only those inside it."""
    inside = {"insertId": "in", "timestamp": "2026-11-08T09:30:00Z", "logName": AUDIT, "textPayload": "ok"}
    later = {"insertId": "late", "timestamp": "2026-11-08T11:00:00Z", "logName": AUDIT, "textPayload": UNRELATED}

    def answer(request: httpx.Request) -> httpx.Response:
        """Answer with entries before, inside and after the window, as a misbehaving server might."""
        return httpx.Response(200, json={"entries": [HELD, inside, later]})

    client = LoggingClient("proj", token=lambda: "t", transport=httpx.MockTransport(answer))
    start, end = datetime(2026, 11, 8, 9, tzinfo=UTC), datetime(2026, 11, 8, 10, tzinfo=UTC)
    found = client.entries(f'logName="{AUDIT}"', start=start, end=end)
    assert [entry.insert_id for entry in found] == ["in"]


def test_gcp_alerts_leaves_out_an_alert_opened_before_the_start_it_asked_for(tmp_path, repo, monkeypatch):
    """Monitoring rounds the start down to the second, so an alert opened just before it is clipped here."""

    def answer(request: httpx.Request) -> httpx.Response:
        """List an alert opened after the rounded cutoff but before the requested start, and one after it."""
        alerts = [
            {"name": "alerts/early", "openTime": "2026-11-08T09:00:00.300Z", "policy": {"displayName": "early-policy"}},
            {"name": "alerts/inside", "openTime": "2026-11-08T09:30:00Z", "policy": {"displayName": "inside-policy"}},
        ]
        return httpx.Response(200, json={"alerts": alerts})

    class Asks:
        """A triage agent listing alerts from a start with a fraction of a second."""

        def __init__(self, tools: list, seen: dict) -> None:
            """Keep the tools by name and the dict the answer goes into."""
            self.tools, self.seen = {t.name: t for t in tools}, seen

        async def astream(self, input_value, config=None, stream_mode=None):
            """Call `gcp_alerts` from 09:00:00.7, which Monitoring's filter rounds down to 09:00:00."""
            self.seen["alerts"] = str(self.tools["gcp_alerts"].invoke({"opened_after": "2026-11-08T09:00:00.700Z"}))
            yield {"messages": [HumanMessage("alert"), AIMessage("done")]}

    monkeypatch.setattr(
        triage_run,
        "MonitoringClient",
        lambda p, token: MonitoringClient(p, token=token, transport=httpx.MockTransport(answer)),
    )
    run, seen = Run(tmp_path, repo, monkeypatch, None, None, ""), {}
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: Asks(kw["tools"], seen))
    run.invoke()
    assert "inside-policy" in seen["alerts"] and "early-policy" not in seen["alerts"]
    assert "alerts/early" not in (run.out / "evidence" / "gcp-alerts.json").read_text()


def test_a_recurrence_found_by_a_later_call_still_counts(tmp_path, repo, monkeypatch):
    """The policy may come from one `gcp_alerts` call and its recurrence from a later one; the proof sees both."""
    mine = {"name": "projects/proj/alertPolicies/1", "displayName": "inside-policy"}
    pages = [
        [{"name": "alerts/inside", "state": "CLOSED", "openTime": "2026-11-08T09:30:00Z", "policy": mine}],
        [{"name": "alerts/again", "openTime": "2026-11-12T10:00:00Z", "policy": mine}],
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        """Answer the first call with the closed alert and the second with only its later recurrence."""
        return httpx.Response(200, json={"alerts": pages.pop(0)})

    class Twice:
        """A triage agent listing alerts once from before the alert, then again from after it."""

        def __init__(self, tools: list, seen: dict, out) -> None:
            """Keep the tools by name, the dict notes go into and the report folder."""
            self.tools, self.seen, self.out = {t.name: t for t in tools}, seen, out

        async def astream(self, input_value, config=None, stream_mode=None):
            """Call `gcp_alerts` twice, as an agent re-checking the alert would, noting the proof in between."""
            self.tools["gcp_alerts"].invoke({"opened_after": "2026-11-08T09:00:00Z"})
            self.seen["closed_before"] = proof._alert_has_closed(self.out, "inside")
            self.tools["gcp_alerts"].invoke({"opened_after": "2026-11-08T10:00:00Z"})
            yield {"messages": [HumanMessage("alert"), AIMessage("done")]}

    monkeypatch.setattr(
        triage_run,
        "MonitoringClient",
        lambda p, token: MonitoringClient(p, token=token, transport=httpx.MockTransport(answer)),
    )
    run, seen = Run(tmp_path, repo, monkeypatch, None, None, ""), {}
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: Twice(kw["tools"], seen, run.out))
    run.invoke()
    # The first call recorded the closed alert, so only the later recurrence turns the proof.
    assert seen["closed_before"] is True
    assert proof._alert_has_closed(run.out, "inside") is False


def test_a_past_window_row_counts_even_when_the_alert_opened_at_the_window_end(tmp_path):
    """The marker is dated at the window's end, which an in-window alert can share; it still counts as later."""
    evidence = tmp_path / "evidence" / "gcp-alerts.json"
    evidence.parent.mkdir(parents=True)
    end = "2026-11-09T10:00:00+00:00"
    evidence.write_text(
        json.dumps(
            {
                "alerts/inside": {"state": "CLOSED", "policy": "p1", "opened": end, "closed": end},
                "after-window:p1": {
                    "state": "FIRED_AGAIN_AFTER_WINDOW",
                    "policy": "p1",
                    "opened": end,
                },
            }
        )
    )
    assert proof._alert_has_closed(tmp_path, "inside") is False


def test_a_staged_alert_with_no_receipt_time_refuses_only_the_google_reads(tmp_path, repo, monkeypatch):
    """A staged alert missing `received_at` has no window: the run goes on, as other sources need none, and every
    Monitoring and Logging read is refused before a request instead of reading with a default window."""
    sent: list[httpx.Request] = []
    run, seen = Run(tmp_path, repo, monkeypatch, None, None, ""), {}
    event = {key: value for key, value in ALERT.items() if key != "received_at"}
    (run.inputs / "event.json").write_text(json.dumps(event))
    monkeypatch.setattr(
        triage_run,
        "LoggingClient",
        lambda p, token: LoggingClient(p, token=token, transport=httpx.MockTransport(lambda r: sent.append(r))),
    )
    monkeypatch.setattr(
        triage_run,
        "MonitoringClient",
        lambda p, token: MonitoringClient(p, token=token, transport=httpx.MockTransport(lambda r: sent.append(r))),
    )
    agents: list[Injected] = []

    def build(**kw) -> Injected:
        """Build the injected agent and keep it, so the test can call its other tools."""
        agent = Injected(kw["tools"], seen)
        agents.append(agent)
        return agent

    monkeypatch.setattr(triage_run, "build_triage_agent", build)
    run.invoke()
    assert sent == [] and "no receipt time" in seen["out"]
    # The two Monitoring reads refuse the same way, before any request.
    tools = agents[0].tools
    for name, args in (
        ("gcp_alerts", {"opened_after": ALERT["received_at"]}),
        ("metric_summary", {"filter": 'metric.type="x"', "start": ALERT["received_at"], "end": ALERT["received_at"]}),
    ):
        assert "no receipt time" in str(tools[name].invoke(args)), name
    assert sent == []


def test_a_recurrence_counts_when_its_call_finishes_before_the_closed_alert_s(tmp_path, repo, monkeypatch):
    """A turn's calls run on threads at once; whichever writes the evidence last, the recurrence still counts."""
    mine = {"name": "projects/proj/alertPolicies/1", "displayName": "inside-policy"}
    again = {"name": "alerts/again", "openTime": "2026-11-12T10:00:00Z", "policy": mine}
    inside = {"name": "alerts/inside", "state": "CLOSED", "openTime": "2026-11-08T09:30:00Z", "policy": mine}
    asked, recurred = threading.Event(), threading.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        """Answer each call by its own start, holding the closed alert's until the recurrence call has written."""
        if "10:00:00" in request.url.params["filter"]:
            if not asked.wait(5):
                raise TimeoutError("the closed alert's call never started")
            return httpx.Response(200, json={"alerts": [again]})
        asked.set()
        if not recurred.wait(5):
            raise TimeoutError("the recurrence call never finished")
        return httpx.Response(200, json={"alerts": [inside]})

    class Racing:
        """A triage agent whose recurrence call lands before its call for the closed alert."""

        def __init__(self, tools: list) -> None:
            """Keep the tools by name."""
            self.tools = {t.name: t for t in tools}

        async def astream(self, input_value, config=None, stream_mode=None):
            """Call `gcp_alerts` from after the alert and from before it at once, as the tool node does."""
            tool = self.tools["gcp_alerts"]
            with ThreadPoolExecutor(max_workers=2) as pool:
                later = pool.submit(tool.invoke, {"opened_after": "2026-11-08T10:00:00Z"})
                later.add_done_callback(lambda _: recurred.set())
                earlier = pool.submit(tool.invoke, {"opened_after": "2026-11-08T09:00:00Z"})
                later.result(), earlier.result()
            yield {"messages": [HumanMessage("alert"), AIMessage("done")]}

    monkeypatch.setattr(
        triage_run,
        "MonitoringClient",
        lambda p, token: MonitoringClient(p, token=token, transport=httpx.MockTransport(answer)),
    )
    run = Run(tmp_path, repo, monkeypatch, None, None, "")
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: Racing(kw["tools"]))
    run.invoke()
    rows = json.loads((run.out / "evidence" / "gcp-alerts.json").read_text())
    assert rows["alerts/inside"]["state"] == "CLOSED"
    assert [row["state"] for key, row in rows.items() if key.startswith("after-window:")] == [
        "FIRED_AGAIN_AFTER_WINDOW"
    ]
    assert proof._alert_has_closed(run.out, "inside") is False


def test_the_logging_client_stops_paging_once_past_the_window():
    """Entries come oldest first, so a page reaching past the window's end is the last one fetched."""
    asked: list[dict] = []
    inside = {"insertId": "in", "timestamp": "2026-11-08T09:30:00Z", "logName": AUDIT, "textPayload": "ok"}
    late = {"insertId": "late", "timestamp": "2026-11-08T11:00:00Z", "logName": AUDIT, "textPayload": "x"}

    def answer(request: httpx.Request) -> httpx.Response:
        """Answer with one entry in the window, one past it, and a token for a last page, so a regression ends."""
        asked.append(json.loads(request.content))
        more = {"nextPageToken": "p2"} if len(asked) == 1 else {}
        return httpx.Response(200, json={"entries": [inside, late], **more})

    client = LoggingClient("proj", token=lambda: "t", transport=httpx.MockTransport(answer))
    start, end = datetime(2026, 11, 8, 9, tzinfo=UTC), datetime(2026, 11, 8, 10, tzinfo=UTC)
    # The page that ends the paging still gives up its entry inside the window.
    assert [entry.insert_id for entry in client.entries(f'logName="{AUDIT}"', start=start, end=end)] == ["in"]
    assert len(asked) == 1


def test_an_alerts_start_after_the_window_says_so():
    """`gcp_alerts` takes only a start, so one past the window is refused naming the start, not an end it never gave."""
    window = incident_window(datetime(2026, 11, 8, 10, tzinfo=UTC))
    with pytest.raises(ValueError, match="is after this alert's window ends"):
        _inside(window, "2026-11-12T10:00:00Z")


def test_another_policy_firing_after_the_window_leaves_the_proof_and_the_file_alone(tmp_path, repo, monkeypatch):
    """A later alert of a policy the window never showed marks nothing: the closed alert still counts as handled,
    and the agent-readable file names no policy it was not shown."""
    mine = {"name": "projects/proj/alertPolicies/1", "displayName": "inside-policy"}
    other = {"name": "projects/proj/alertPolicies/2", "displayName": "other-policy"}

    def answer(request: httpx.Request) -> httpx.Response:
        """List the closed in-window alert and another policy's alert days later."""
        alerts = [
            {"name": "alerts/inside", "state": "CLOSED", "openTime": "2026-11-08T09:30:00Z", "policy": mine},
            {"name": "alerts/other", "openTime": "2026-11-12T10:00:00Z", "policy": other},
        ]
        return httpx.Response(200, json={"alerts": alerts})

    class Once:
        """A triage agent listing alerts once from before the alert."""

        def __init__(self, tools: list) -> None:
            """Keep the tools by name."""
            self.tools = {t.name: t for t in tools}

        async def astream(self, input_value, config=None, stream_mode=None):
            """Call `gcp_alerts` from an hour before the alert."""
            self.tools["gcp_alerts"].invoke({"opened_after": "2026-11-08T09:00:00Z"})
            yield {"messages": [HumanMessage("alert"), AIMessage("done")]}

    monkeypatch.setattr(
        triage_run,
        "MonitoringClient",
        lambda p, token: MonitoringClient(p, token=token, transport=httpx.MockTransport(answer)),
    )
    run = Run(tmp_path, repo, monkeypatch, None, None, "")
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: Once(kw["tools"]))
    run.invoke()
    assert proof._alert_has_closed(run.out, "inside") is True
    rows = json.loads((run.out / "evidence" / "gcp-alerts.json").read_text())
    # No marker row of any form, named or not, and nothing naming the other policy.
    assert [row for row in rows.values() if row.get("state") == "FIRED_AGAIN_AFTER_WINDOW"] == []
    assert "alertPolicies/2" not in json.dumps(rows)
