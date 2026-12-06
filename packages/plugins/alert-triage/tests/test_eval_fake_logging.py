"""The eval's fake Cloud Logging, driven by the plugin's own `LoggingClient` over the recorded entries."""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import re2
from alert_triage.monitoring.logs import LoggingClient, LoggingError, merge_continuations
from at_support import DATA, PLUGIN, world_module

Call, Log = world_module("exchange").Call, world_module("exchange").Log
FakeLogging = world_module("fake_logging").Logging
filters = world_module("logging_filter")
sign_in = world_module("fake_google_sign_in")

PROBES = DATA / "logging"
PROJECT = "general-envs-poc-20260824"
HOST = "logging.googleapis.com"
TOKEN = "ya29.reader-" + "0" * 20
READ = "https://www.googleapis.com/auth/logging.read"
DOCKER = f"projects/{PROJECT}/logs/gcplogs-docker-driver"
NOW = 1794175346.0
WINDOW = {"start": datetime(2026, 11, 5, 18, 0, tzinfo=UTC), "end": datetime(2026, 11, 5, 20, 0, tzinfo=UTC)}
RECORD_START = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} [A-Z]+ ")


def recorded(name: str) -> dict:
    """A recorded Logging answer by file name."""
    return json.loads((PROBES / name).read_text())


def _entries() -> list[dict]:
    """Every recorded entry once: the three files overlap, and `ping` repeats its `insertId`."""
    names = (
        "error-lines-2026-11-05T1854.json",
        "finish-worker-context-2026-11-05T190117.json",
        "text-payload-mixed-sources-2026-11-05T1900.json",
    )
    seen = {(e["insertId"], e["timestamp"]): e for name in names for e in recorded(name)["entries"]}
    return list(seen.values())


ENTRIES = _entries()
METRIC_FILTERS = [metric["filter"] for metric in recorded("metrics.json")["metrics"]]
SERVICE = 'jsonPayload.container.metadata."com.docker.compose.service"'


def message(entry: dict) -> str:
    """An entry's Docker-driver message, or nothing."""
    return entry.get("jsonPayload", {}).get("message", "")


class Wired:
    """A fake Logging holding the recorded entries, and the plugin's client talking to it."""

    def __init__(self, tmp_path, authorized=None, *, holder=None, accounts=None) -> None:
        """Seed the project with every recorded entry."""
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl", clock=lambda: NOW)
        if authorized is None and holder is None:
            authorized = lambda token: token == TOKEN  # noqa: E731
        self.fake = FakeLogging(
            self.log, project=PROJECT, authorized=authorized, holder=holder, accounts=accounts, entries=ENTRIES
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Hand the request to the fake as the sidecar's server will."""
        url = request.url
        call = Call(request.method, url.host, url.path, dict(request.headers), request.content, url.query.decode())
        answer = self.fake.answer(call)
        return httpx.Response(answer.status, json=answer.body)

    def client(self, token: str = TOKEN) -> LoggingClient:
        """The plugin's `LoggingClient` on the real host, its requests answered by the fake."""
        return LoggingClient(PROJECT, token=lambda: token, transport=httpx.MockTransport(self.handler))

    def post(self, body: object, *, header: str | None = f"Bearer {TOKEN}"):
        """One `entries:list` request with this body."""
        headers = {"authorization": header} if header else {}
        return self.fake.answer(Call("POST", HOST, "/v2/entries:list", headers, json.dumps(body).encode()))

    def ids(self, text: str) -> list[str]:
        """The `insertId`s a raw filter returns."""
        answer = self.post({"resourceNames": [f"projects/{PROJECT}"], "filter": text})
        assert answer.status == 200, answer.body
        return [entry["insertId"] for entry in answer.body.get("entries", [])]

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def wired(tmp_path) -> Wired:
    """One fake Logging per test."""
    return Wired(tmp_path)


def test_the_error_metrics_own_filter_finds_the_recorded_error_lines(wired):
    """The filter of the `GE error log lines` metric, sent by the plugin's client, returns the ERROR records."""
    with wired.client() as client:
        found = client.entries(METRIC_FILTERS[0], **WINDOW)

    errors = [e for e in ENTRIES if re.search(r"^[^ ]+ [^ ]+ ERROR |^ERROR:", message(e))]
    assert errors and [entry.message for entry in found] == [message(e) for e in sorted(errors, key=_when)]
    assert {entry.service for entry in found} == {"finish-worker"}
    line = wired.logged()[0]
    assert line["method"] == "entries.list" and METRIC_FILTERS[0] in line["filter"]
    named = [{"insertId": e["insertId"], "timestamp": e["timestamp"]} for e in sorted(errors, key=_when)]
    assert line["returned"] == named  # an entry is named by its id and time together, since ids repeat


#: Python keeps six digits of a second and Logging nine, so a window ending on an entry's own time needs one more.
MICRO = timedelta(microseconds=1)


def _when(entry: dict) -> datetime:
    """An entry's time."""
    return datetime.fromisoformat(entry["timestamp"])


SERVICES = {"api", "worker", "score-worker", "finish-worker", "identity-sync"}
#: What each recorded metric's last term asks of a message, written here in Python, in the file's order.
METRIC_RULES = [
    lambda text: re.search(r"^[^ ]+ [^ ]+ ERROR |^ERROR:", text) is not None,
    lambda text: " WARNING [ge_api.db.session] job failed " in text,
    lambda text: "batch event missed" in text.lower() or "cloud run event missed" in text.lower(),
    lambda text: "process_cpu percent=" in text,
    lambda text: re.search(r"Workflow task exceeded|workflow didn.t yield", text) is not None,
]


@pytest.mark.parametrize("number", range(5))
def test_every_log_based_metrics_filter_in_the_project_finds_what_its_rule_in_python_finds(wired, number):
    """The agent is told to read a metric's filter from the repository and send it; each is held to its entries."""
    assert len(METRIC_FILTERS) == len(METRIC_RULES)
    want = [
        entry["insertId"]
        for entry in ENTRIES
        if entry["logName"] == DOCKER
        and _service(entry) in SERVICES
        and "message" in entry.get("jsonPayload", {})
        and METRIC_RULES[number](message(entry))
    ]

    assert sorted(wired.ids(METRIC_FILTERS[number])) == sorted(want)


def test_a_traceback_comes_back_whole_and_in_order_for_the_plugin_to_merge(wired):
    """One line per entry, oldest first: the plugin's own merge then makes the recording's two records."""
    context = recorded("finish-worker-context-2026-11-05T190117.json")["entries"]
    container = context[0]["jsonPayload"]["container"]["id"]
    with wired.client() as client:
        text = f'logName="{DOCKER}" AND jsonPayload.container.id="{container}"'
        found = client.entries(text, start=min(map(_when, context)), end=max(map(_when, context)) + MICRO)

    assert [entry.timestamp for entry in found] == sorted(entry.timestamp for entry in found)
    assert len(found) == len({(e["insertId"], e["timestamp"]) for e in context})
    assert len(merge_continuations(found, RECORD_START)) == 2


def test_the_window_keeps_an_entry_on_either_edge(wired):
    """The plugin's wrapper is `timestamp>=` and `timestamp<=`; the end is rounded up past the entry's nanoseconds."""
    times = sorted(_when(entry) for entry in ENTRIES)
    with wired.client() as client:
        found = client.entries("textPayload:* OR jsonPayload.message:*", start=times[3], end=times[5] + MICRO)

    assert [entry.timestamp for entry in found] == [moment for moment in times if times[3] <= moment <= times[5]]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", lambda e: True),
        ("textPayload:*", lambda e: "textPayload" in e),
        ("NOT textPayload:*", lambda e: "textPayload" not in e),
        ("-textPayload:*", lambda e: "textPayload" not in e),
        ('textPayload="ping"', lambda e: e.get("textPayload") == "ping"),
        ('textPayload="PING"', lambda e: e.get("textPayload") == "ping"),
        ('textPayload!="ping"', lambda e: e.get("textPayload") not in (None, "ping")),
        ("ping", lambda e: "ping" in json.dumps(e).lower()),
        ('"ingest failed"', lambda e: "ingest failed" in message(e)),
        ("severity>=INFO", lambda e: e.get("severity") == "INFO"),
        ("severity>INFO", lambda e: False),
        ("severity=INFO AND resource.type=project", lambda e: e.get("severity") == "INFO" and _project(e)),
        ("severity=INFO resource.type=project", lambda e: e.get("severity") == "INFO" and _project(e)),
        ('resource.type="gce_instance" OR severity=INFO', lambda e: _gce(e) or e.get("severity") == "INFO"),
        (
            'resource.type="gce_instance" AND (severity=INFO OR jsonPayload.message:"ERROR")',
            lambda e: _gce(e) and (e.get("severity") == "INFO" or "ERROR" in message(e)),
        ),
        (f'{SERVICE}=("api" OR "finish-worker")', lambda e: _service(e) == "finish-worker"),
        (f'{SERVICE}!="finish-worker"', lambda e: _service(e) not in (None, "finish-worker")),
        ('jsonPayload.message:("ingest failed" OR "Traceback")', lambda e: _has(e, "ingest failed", "Traceback")),
        ('jsonPayload.message=~"^Traceback"', lambda e: message(e).startswith("Traceback")),
        ('jsonPayload.message!~"ERROR"', lambda e: "message" in e.get("jsonPayload", {}) and "ERROR" not in message(e)),
        ('timestamp>="2026-11-05T19:01:19Z"', lambda e: _when(e) >= datetime(2026, 11, 5, 19, 1, 19, tzinfo=UTC)),
        ('timestamp<"2026-11-05T19:00:01+00:00"', lambda e: _when(e) < datetime(2026, 11, 5, 19, 0, 1, tzinfo=UTC)),
        ("jsonPayload.container:finish-worker", lambda e: "finish-worker" in json.dumps(e.get("jsonPayload", {}))),
        ('labels."no.such.label"="x"', lambda e: False),
    ],
)
def test_a_filter_returns_what_the_same_rule_written_in_python_returns(wired, text, expected):
    """Each form the plugin, the recordings or the skill use, checked against the rule written out by hand."""
    want = [entry["insertId"] for entry in sorted(ENTRIES, key=_when) if expected(entry)]

    assert sorted(wired.ids(text)) == sorted(want)


def _project(entry: dict) -> bool:
    """Whether an entry's resource is the project."""
    return entry["resource"]["type"] == "project"


def _gce(entry: dict) -> bool:
    """Whether an entry's resource is a VM."""
    return entry["resource"]["type"] == "gce_instance"


def _service(entry: dict) -> str | None:
    """The compose service of a Docker-driver entry."""
    metadata = entry.get("jsonPayload", {}).get("container", {}).get("metadata", {})
    return metadata.get("com.docker.compose.service")


def _has(entry: dict, *texts: str) -> bool:
    """Whether an entry's message holds any of the texts."""
    return any(text in message(entry) for text in texts)


def test_the_recorded_unparseable_filter_gets_the_recorded_refusal(wired):
    """A comparison with no value ends at the filter's end, which is the body Logging itself gave."""
    answer = wired.post({"resourceNames": [f"projects/{PROJECT}"], "filter": "logName="})

    assert (answer.status, answer.body) == (400, recorded("invalid-filter.json"))


@pytest.mark.parametrize(
    "text",
    [
        'jsonPayload.message=~"("',
        'logName="a" AND',
        'logName="a" OR',
        '(logName="a"',
        'logName="a")',
        "logName=()",
        "logName=(a OR)",
        "AND",
        'textPayload=~"a{1001}"',
        "= 3",
        'logName="a" AND OR logName="b"',
        "NOT",
        "jsonPayload.message=~ERROR",
        "textPayload!~boom",
        "insertId=abc:def",
        "jsonPayload.foo/bar=1",
        "jsonPayload.w=a,b",
        "jsonPayload.w=a=b",
        "jsonPayload.w:x~y",
        "jsonPayload.n=5<6",
        "jsonPayload.message=*",
        "jsonPayload.message:boo*",
        "jsonPayload.message!=*",
    ],
)
def test_a_filter_the_reader_cannot_take_is_a_400_the_plugin_raises(wired, text):
    """The agent reads `Unparseable filter` as tool text and can write the filter again."""
    with wired.client() as client, pytest.raises(LoggingError, match="Unparseable filter: syntax error at line 1"):
        client.entries(text, **WINDOW)
    assert wired.logged()[0]["status"] == 400


def test_newest_first_is_given_when_asked(wired):
    """`orderBy` takes Logging's two orders."""
    answer = wired.post({"resourceNames": [f"projects/{PROJECT}"], "orderBy": "timestamp desc"})

    times = [_when(entry) for entry in answer.body["entries"]]
    assert times == sorted(times, reverse=True) and len(times) == len(ENTRIES)


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ([], 400),
        ({}, 400),
        ({"resourceNames": []}, 400),
        ({"resourceNames": f"projects/{PROJECT}"}, 400),
        ({"resourceNames": [f"projects/{PROJECT}"], "filter": 7}, 400),
        ({"resourceNames": [f"projects/{PROJECT}"], "orderBy": "severity"}, 400),
        ({"resourceNames": [f"projects/{PROJECT}"], "orderBy": ["timestamp asc"]}, 400),
        ({"resourceNames": [f"projects/{PROJECT}"], "orderBy": {"timestamp": "asc"}}, 400),
        ({"resourceNames": ["projects/another-project"]}, 403),
        ({"resourceNames": [f"projects/{PROJECT}", "projects/another-project"]}, 403),
    ],
)
def test_a_request_that_is_malformed_or_for_another_project_is_refused(wired, body, status):
    """The body names this project alone, a text filter and one of the two orders."""
    assert wired.post(body).status == status


@pytest.mark.parametrize("header", [None, TOKEN, f"Basic {TOKEN}", "Bearer ya29.stranger"])
def test_a_call_without_a_read_token_gets_nothing(wired, header):
    """No token, another scheme or a token the world did not issue is 401."""
    answer = wired.post({"resourceNames": [f"projects/{PROJECT}"]}, header=header)

    assert answer.status == 401 and "entries" not in answer.body


def test_what_the_fake_does_not_answer_is_a_logged_404(wired):
    """Another verb, another path and another host are not this fake's."""
    bearer = {"authorization": f"Bearer {TOKEN}"}
    asked = [
        Call("GET", HOST, "/v2/entries:list", bearer, b""),
        Call("GET", HOST, f"/v2/projects/{PROJECT}/metrics", bearer, b""),
        Call("POST", "monitoring.googleapis.com", "/v2/entries:list", bearer, b"{}"),
    ]

    assert [wired.fake.answer(call).status for call in asked] == [404, 404, 404]
    assert [line["method"] for line in wired.logged()] == ["unknown", "unknown", "unknown_host"]


def test_an_entry_goes_out_as_it_was_recorded_and_nothing_matching_is_an_empty_body(wired):
    """Every field of a recorded entry is kept; the plugin reads a body with no `entries` as none."""
    everything = wired.post({"resourceNames": [f"projects/{PROJECT}"]}).body["entries"]
    nothing = wired.post({"resourceNames": [f"projects/{PROJECT}"], "filter": 'logName="none"'})

    assert sorted(everything, key=json.dumps) == sorted(ENTRIES, key=json.dumps)
    assert nothing.body == {}
    with wired.client() as client:
        assert client.entries('logName="none"', **WINDOW) == []


def test_nothing_a_caller_does_changes_what_the_fake_holds(wired):
    """A caller may write into an answer; the next answer is as seeded."""
    first = wired.post({"resourceNames": [f"projects/{PROJECT}"]})
    first.body["entries"][0]["insertId"] = "changed"
    first.body["entries"].clear()

    again = wired.post({"resourceNames": [f"projects/{PROJECT}"]}).body["entries"]
    assert len(again) == len(ENTRIES) and "changed" not in json.dumps(again)
    assert wired.fake.state() == {"entries": sorted(ENTRIES, key=_when)}


def test_a_seed_time_with_no_zone_is_refused_when_the_world_is_built(tmp_path):
    """A time with no zone cannot be ordered with the others, so the scenario is refused before any call."""
    entry = {**ENTRIES[0], "timestamp": "2026-11-05T19:00:00"}

    with pytest.raises(ValueError, match="no zone"):
        FakeLogging(Log(tmp_path / "calls.jsonl"), project=PROJECT, authorized=lambda _: True, entries=[entry])


def test_the_reader_token_the_sign_in_fake_mints_is_the_one_it_takes(tmp_path):
    """Joined as the world joins them: documented scopes read, wrong scope is 403, another account is 401."""
    tokens = sign_in.GoogleSignIn(
        Log(tmp_path / "sign-in.jsonl"), clients={}, refresh_tokens={}, service_accounts={}, minters={}
    )
    reader_account = "alert-triage-reader@p.iam.gserviceaccount.com"
    wired = Wired(tmp_path, holder=tokens.holder, accounts=(reader_account,))
    body = {"resourceNames": [f"projects/{PROJECT}"]}
    accepted = (
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/cloud-platform.read-only",
        "https://www.googleapis.com/auth/logging.admin",
        READ,
    )
    for scope in accepted:
        token = tokens.issue(reader_account, [scope])
        assert wired.post(body, header=f"Bearer {token}").status == 200

    wrong_scope = tokens.issue(reader_account, ["https://www.googleapis.com/auth/monitoring.read"])
    refused = wired.post(body, header=f"Bearer {wrong_scope}")
    assert (refused.status, refused.body["error"]["status"]) == (403, "PERMISSION_DENIED")
    assert refused.body["error"]["details"][0]["reason"] == "ACCESS_TOKEN_SCOPE_INSUFFICIENT"

    job = tokens.issue("job@p.iam.gserviceaccount.com", ["https://www.googleapis.com/auth/cloud-platform"])
    assert wired.post(body, header=f"Bearer {job}").status == 401
    assert wired.post(body, header="Bearer ya29.stranger").status == 401


def test_the_fake_answers_only_for_the_host_its_contract_names():
    """`HOSTS` is the contract's `Fake answers for:` line."""
    contract = (PLUGIN / "evals" / "world" / "cloud-logging.md").read_text()
    named = re.search(r"^\*\*Fake answers for:\*\* (.+)$", contract, re.MULTILINE)

    assert named is not None and tuple(named[1].split(", ")) == FakeLogging.HOSTS


def test_the_log_holds_the_filter_and_what_came_back_and_never_a_token(wired):
    """A verifier reads which filter was sent and which entries it returned; a token is in no line."""
    wired.ids('textPayload="ping"')
    wired.post({"resourceNames": [f"projects/{PROJECT}"]}, header="Bearer ya29.stranger")

    first = wired.logged()[0]
    assert first["filter"] == 'textPayload="ping"' and {r["insertId"] for r in first["returned"]} == {"ping"}
    assert TOKEN not in wired.log.path.read_text() and "ya29." not in wired.log.path.read_text()


SMALL = [
    {
        "insertId": "a",
        "severity": "ERROR",
        "jsonPayload": {
            "t": "boom",
            "n": 5,
            "v": "10",
            "w": "Beta",
            "m": "tab\there",
            "timestamp": "2026-11-05T19:00:00Z",
            "foo/bar": 1,
        },
    },
    {
        "insertId": "b",
        "severity": "INFO",
        "jsonPayload": {
            "t": "boom",
            "n": 7,
            "tags": ["prod", "web", None],
            "gone": None,
            "ok": True,
            "items": [{"name": "worker"}, {"name": "api"}],
            "deep": [["hit"], [7]],
        },
    },
    {
        "insertId": "c",
        "jsonPayload": {"n": 5.5, "street": "Straße", "t": "calm * sea"},
        "timestamp": "2026-11-05T19:00:00.123456789Z",
        "receiveTimestamp": "2026-11-05T19:00:01.5Z",
    },
]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("severity=ERROR OR jsonPayload.t:calm AND jsonPayload.n=5", ["a"]),
        ("jsonPayload.n=5 AND severity=ERROR OR severity=INFO", ["a"]),
        ("severity=ERROR OR (jsonPayload.t:boom AND jsonPayload.n=7)", ["a", "b"]),
        ("severity=INFO OR NOT jsonPayload.t:boom", ["b", "c"]),
        ("jsonPayload.n=5.0", ["a"]),
        ("jsonPayload.n!=5.0", ["b", "c"]),
        ('jsonPayload.n="5"', ["a"]),
        ("jsonPayload.n=five", []),
        ("severity=DEFAULT", ["c"]),
        ("severity<=DEBUG", ["c"]),
        ("severity<ERROR", ["b", "c"]),
        ("severity!=DEFAULT", ["a", "b"]),
        ('timestamp>"2026-11-05T19:00:00.123456Z"', ["c"]),
        ('timestamp="2026-11-05T19:00:00.123456788Z"', []),
        ('timestamp="2026-11-05T19:00:00.123456789Z"', ["c"]),
        ('timestamp<="2026-11-05T19:00:00.123456788Z"', []),
        ('jsonPayload.v<"2"', ["a"]),
        ("jsonPayload.v>2", []),
        ("jsonPayload.w>alpha", ["a"]),
        ("jsonPayload.n>four", []),
        ("jsonPayload.v!=11", ["a"]),
        ('jsonPayload.v!~"x"', ["a"]),
        ('jsonPayload.m:"\\t"', ["a"]),
        ('jsonPayload.m:"tab\\there"', ["a"]),
        ('jsonPayload.m:"\\n"', []),
        ('receiveTimestamp="2026-11-05T19:00:01.500+00:00"', ["c"]),
        ('receiveTimestamp!="2026-11-05T19:00:01.500+00:00"', []),
        ('jsonPayload.t:"*"', ["c"]),
        ("jsonPayload.t:*", ["a", "b", "c"]),
        ("jsonPayload.tags=prod", ["b"]),
        ("jsonPayload.tags=web", ["b"]),
        ("jsonPayload.tags=pro", []),
        ("jsonPayload.tags!=prod", ["b"]),
        ('jsonPayload.tags=~"^we"', ["b"]),
        ("jsonPayload.gone=NULL_VALUE", ["b"]),
        ("jsonPayload.gone=x", []),
        ("jsonPayload.gone:*", ["b"]),
        ('jsonPayload.gone="NULL_VALUE"', []),
        ("jsonPayload.tags=NULL_VALUE", ["b"]),
        ("jsonPayload.tags!=NULL_VALUE", ["b"]),
        ("jsonPayload.n!=NULL_VALUE", ["a", "b", "c"]),
        ("jsonPayload.gone!=NULL_VALUE", []),
        ("jsonPayload.n>NULL_VALUE", []),
        ("jsonPayload.street=STRASSE", ["c"]),
        ("jsonPayload.street!=STRASSE", []),
        ("jsonPayload.street:strasse", ["c"]),
        ("STRASSE", ["c"]),
        ("jsonPayload.street>=strasse", ["c"]),
        ("jsonPayload.items.name=worker", ["b"]),
        ("jsonPayload.items.name=api", ["b"]),
        ("jsonPayload.items.name=db", []),
        ("jsonPayload.items.name:*", ["b"]),
        ('jsonPayload.n=~"^5$"', []),
        ('jsonPayload.n!~"^9$"', []),
        ("jsonPayload.ok=TRUE", ["b"]),
        ("jsonPayload.ok!=bogus", []),
        ('timestamp!="bogus"', []),
        ('timestamp>"bogus"', []),
        ("severity!=LOUD", []),
        ("severity>=LOUD", []),
        ('jsonPayload."foo/bar"=1', ["a"]),
        ('timestamp<="2026-11-05T19:00:00.123456789Z"', ["c"]),
        ('timestamp>="2026-11-05T19:00:00.123456789Z"', ["c"]),
        ("jsonPayload.tags=None", []),
        ('jsonPayload.tags=~"None"', []),
        ("jsonPayload.n!=five", []),
        ('jsonPayload.timestamp="2026-11-05T19:00:00+00:00"', []),
        ('jsonPayload.timestamp="2026-11-05t19:00:00z"', ["a"]),
        ('jsonPayload.timestamp>"2026-11-05T18:59:59+00:00"', ["a"]),
        ('jsonPayload.timestamp>"2026-11-05T19:00:00+00:00"', ["a"]),
        ("severity:*", ["a", "b"]),
        ("NOT severity:*", ["c"]),
        ("jsonPayload.n=NULL_VALUE", []),
        ("jsonPayload.tags=(prod AND web)", ["b"]),
        ("jsonPayload.tags=(prod AND db)", []),
        ("jsonPayload.tags:(pro AND we)", ["b"]),
        ('timestamp!="2026-11-05T19:00:00"', []),
        ('timestamp>"2026-11-05T18:00:00"', []),
        ('timestamp<"2026-11-05T20:00:00"', []),
        ("jsonPayload.w=be\u00adta", ["a"]),
        ("be\u200bta", ["a"]),
        ('timestamp=~"2026-11-05"', []),
        ('timestamp!~"2026-11-05"', []),
        ("-- a note on boom\nseverity=ERROR", ["a"]),
        ("severity=ERROR -- calm is elsewhere", ["a"]),
        ("severity=ERROR -- the first\n-- the second\nAND jsonPayload.t:boom", ["a"]),
        ("-- nothing but a note", ["a", "b", "c"]),
        ('jsonPayload.t:"--"', []),
        ('timestamp>="2026-11-05 19:00:00+00:00"', []),
        ('timestamp!="2026-11-05 19:00:00+00:00"', []),
        ("jsonPayload.n:5", ["a"]),
        ("jsonPayload.n:7.0", ["b"]),
        ("jsonPayload.n:.", []),
        ("jsonPayload.ok:ru", []),
        ("jsonPayload.ok:TRUE", ["b"]),
        ("jsonPayload.v:1", ["a"]),
        ("rue", []),
        ("jsonPayload.t:(calm sea)", ["c"]),
        ("jsonPayload.t:(sea calm)", ["c"]),
        ("jsonPayload.t:(calm boom)", []),
        ('jsonPayload.tags=("prod" "web")', ["b"]),
        ('timestamp="2026-W45-4T19:00:00+00:00"', []),
        ('timestamp!="2026-W45-4T19:00:00+00:00"', []),
        ('timestamp>"20261105T180000Z"', []),
        ('timestamp>"2026-11-05t18:00:00z"', ["c"]),
        ('jsonPayload.tags=("db" OR ("prod" AND "web"))', ["b"]),
        ('jsonPayload.tags=("db" OR ("prod" AND "api"))', []),
        ("jsonPayload.t:((calm sea) OR boom)", ["a", "b", "c"]),
        ('receiveTimestamp=~"2026"', []),
        ('severity=~"ERR"', []),
        ('severity!~"ERR"', []),
        ('timestamp:"2026-11-05"', []),
        ('timestamp:"19:00"', []),
        ('timestamp:"2026-11-05T19:00:00.123456789+00:00"', ["c"]),
        ("severity:ERR", []),
        ("severity=ERROR-- a note\njsonPayload.n=5", ["a"]),
        ("severity=ERROR--", ["a"]),
        ("boom-- calm", ["a", "b"]),
        ('jsonPayload.t:"calm-- sea"', []),
        ("severity:error", ["a"]),
        ("severity:DEFAULT", ["c"]),
        ('jsonPayload.tags=("prod" OR "db" AND "web")', ["b"]),
        ('jsonPayload.tags=("prod" OR "db" AND "api")', []),
        ('jsonPayload.tags=("api" AND "db" OR "prod")', []),
        ('jsonPayload.tags=(NOT "db")', ["a", "b", "c"]),
        ('jsonPayload.tags=(NOT "prod")', ["a", "c"]),
        ("jsonPayload.n=(-5 OR 5)", ["a"]),
        ("jsonPayload.deep=hit", ["b"]),
        ("jsonPayload.deep=7", ["b"]),
        ("jsonPayload.deep=miss", []),
        ('jsonPayload.t=~"bo+m"', ["a", "b"]),
    ],
)
def test_the_reader_follows_loggings_own_rules_where_the_recordings_are_silent(text, expected):
    """`OR` binds before `AND`, a number is compared as one, no severity is DEFAULT, a time keeps its nanoseconds."""
    passes = filters.compiled(text)

    assert [entry["insertId"] for entry in SMALL if passes(entry)] == expected


@pytest.mark.parametrize("point", [0xAD, 0x34F, 0x200B, 0xFE0F, 0xFEFF, 0xFFF0, 0xFFF8, 0x1D173, 0xE0001, 0xE0FFF])
def test_folding_drops_the_code_points_nfkc_cf_ignores(point):
    """Each range of Unicode's Default_Ignorable_Code_Point is held by one of its members, the ends included."""
    assert filters.compiled(f"jsonPayload.w=be{chr(point)}ta")({"jsonPayload": {"w": "Beta"}}) is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('timestamp="2026-11-05"', True),
        ('timestamp!="2026-11-05"', False),
        ('timestamp>"2026-11-05"', False),
        ('timestamp>="2026-11-05"', True),
        ('timestamp<="2026-11-05"', True),
        ('timestamp<"2026-11-06"', True),
        ('timestamp:"2026-11-05"', True),
    ],
)
def test_a_day_alone_is_its_midnight_in_utc(text, expected):
    """Logging reads `YYYY-MM-DD` as `YYYY-MM-DDT00:00:00Z`, for equality and the orderings alike."""
    assert filters.compiled(text)({"timestamp": "2026-11-05T00:00:00Z"}) is expected


def test_a_filter_nested_deeper_than_the_reader_can_follow_is_a_400_and_logged(wired):
    """The reader runs out of depth before Logging's own 20,000 characters; the call is still answered."""
    answer = wired.post({"resourceNames": [f"projects/{PROJECT}"], "filter": "(" * 9000 + "a" + ")" * 9000})

    assert answer.status == 400 and "Unparseable" in answer.body["error"]["message"]
    assert [line["status"] for line in wired.logged()] == [400]


def test_a_filter_that_reads_but_nests_too_deep_to_test_an_entry_is_a_400_and_logged(wired):
    """Fewer brackets than the reader's own limit still run out of depth when an entry is tested."""
    text = "(" * 280 + "textPayload:*" + ")" * 280
    answer = wired.post({"resourceNames": [f"projects/{PROJECT}"], "filter": text})

    assert answer.status == 400 and "Unparseable" in answer.body["error"]["message"]
    assert [line["status"] for line in wired.logged()] == [400]


def test_entries_a_fraction_of_a_microsecond_apart_come_back_in_time_order(tmp_path):
    """Seeded later-first, two lines of one traceback are still returned oldest first."""
    late = {"insertId": "late", "timestamp": "2026-11-05T19:00:00.123456900Z", "textPayload": "second line"}
    early = {"insertId": "early", "timestamp": "2026-11-05T19:00:00.123456100Z", "textPayload": "first line"}
    fake = FakeLogging(Log(tmp_path / "calls.jsonl"), project=PROJECT, authorized=lambda _: True, entries=[late, early])
    body = json.dumps({"resourceNames": [f"projects/{PROJECT}"]}).encode()
    answer = fake.answer(Call("POST", HOST, "/v2/entries:list", {"authorization": "Bearer x"}, body))

    assert [entry["insertId"] for entry in answer.body["entries"]] == ["early", "late"]


def test_newest_first_tells_entries_a_fraction_of_a_microsecond_apart(tmp_path):
    """Seeded earlier-first, the later of two lines inside one microsecond is still returned first."""
    early = {"insertId": "early", "timestamp": "2026-11-05T19:00:00.123456100Z", "textPayload": "first line"}
    late = {"insertId": "late", "timestamp": "2026-11-05T19:00:00.123456900Z", "textPayload": "second line"}
    fake = FakeLogging(Log(tmp_path / "calls.jsonl"), project=PROJECT, authorized=lambda _: True, entries=[early, late])
    body = json.dumps({"resourceNames": [f"projects/{PROJECT}"], "orderBy": "timestamp desc"}).encode()
    answer = fake.answer(Call("POST", HOST, "/v2/entries:list", {"authorization": "Bearer x"}, body))

    assert [entry["insertId"] for entry in answer.body["entries"]] == ["late", "early"]


@pytest.mark.parametrize("text", ["jsonPayload.n=9007199254740993", "jsonPayload.n:9007199254740993"])
def test_a_whole_number_an_entry_holds_is_compared_as_the_double_logging_keeps(text):
    """Past 2**53 the number written and the number held round to one double, so they are equal."""
    assert filters.compiled(text)({"jsonPayload": {"n": 9007199254740993}}) is True
    assert filters.compiled("jsonPayload.n>9007199254740992")({"jsonPayload": {"n": 9007199254740993}}) is False


def test_a_filter_longer_than_logging_takes_is_still_read(wired):
    """Logging stops at 20,000 characters; the fake sets no limit of its own, and the contract says so."""
    answer = wired.post({"resourceNames": [f"projects/{PROJECT}"], "filter": '"' + "a" * 19999 + '"'})

    assert answer.status == 200


def test_entries_of_one_moment_come_back_in_the_order_of_their_ids(tmp_path):
    """`entries.list` orders equal times by `insertId`, whatever order the scenario seeded them in."""
    when = "2026-11-05T19:00:00.5Z"
    seeds = [{"insertId": name, "timestamp": when, "textPayload": name} for name in ("z", "a", "m")]
    fake = FakeLogging(Log(tmp_path / "calls.jsonl"), project=PROJECT, authorized=lambda _: True, entries=seeds)
    body = json.dumps({"resourceNames": [f"projects/{PROJECT}"]}).encode()
    answer = fake.answer(Call("POST", HOST, "/v2/entries:list", {"authorization": "Bearer x"}, body))

    assert [entry["insertId"] for entry in answer.body["entries"]] == ["a", "m", "z"]


def test_newest_first_keeps_entries_of_one_moment_in_the_order_of_their_ids(tmp_path):
    """Only the times turn round; the reference orders equal times by `insertId` and names no second direction."""
    when = "2026-11-05T19:00:00.5Z"
    seeds = [{"insertId": name, "timestamp": when, "textPayload": name} for name in ("z", "a")]
    seeds.append({"insertId": "k", "timestamp": "2026-11-05T19:00:01Z", "textPayload": "k"})
    fake = FakeLogging(Log(tmp_path / "calls.jsonl"), project=PROJECT, authorized=lambda _: True, entries=seeds)
    body = json.dumps({"resourceNames": [f"projects/{PROJECT}"], "orderBy": "timestamp desc"}).encode()
    answer = fake.answer(Call("POST", HOST, "/v2/entries:list", {"authorization": "Bearer x"}, body))

    assert [entry["insertId"] for entry in answer.body["entries"]] == ["k", "a", "z"]


@pytest.mark.parametrize("operator", ["=~", "!~"])
def test_logging_rejects_lookahead_as_re2_does(wired: Wired, operator: str) -> None:
    """A benign lookahead is accepted by Python re but is outside Logging's RE2 syntax."""
    answer = wired.post({"resourceNames": [f"projects/{PROJECT}"], "filter": f'textPayload{operator}"(?=hello)hello"'})
    assert answer.status == 400
    assert answer.body["error"]["status"] == "INVALID_ARGUMENT"


def test_re2_unicode_filter_keeps_another_thread_responsive() -> None:
    """A RE2 Unicode property matches benign text while another thread can finish a short sleep."""
    completed = threading.Event()

    def rest() -> None:
        """Record the end of a short independent wait."""
        time.sleep(0.02)
        completed.set()

    thread = threading.Thread(target=rest)
    started = time.monotonic()
    thread.start()
    try:
        accepts = filters.compiled(r'textPayload=~"\\p{L}+"')
        assert accepts({"textPayload": "hello " * 10000})
        assert completed.wait(0.5)
        assert time.monotonic() - started < 0.5
    finally:
        thread.join()


def test_re2_treats_unrepresentable_repetition_as_literal_text() -> None:
    """Logging uses RE2's interpretation of an unrepresentable repetition as literal text."""
    accepts = filters.compiled('textPayload=~"a{9999999999}"')
    assert accepts({"textPayload": "a{9999999999}"})
    assert not accepts({"textPayload": "aaa"})


@pytest.mark.parametrize("operator,matched", [("=~", True), ("!~", False)])
def test_grouped_repetition_uses_re2(monkeypatch: pytest.MonkeyPatch, operator: str, matched: bool) -> None:
    """Grouped repetitions go through RE2 and retain both Logging comparison meanings."""
    compile_re2 = re2.compile
    compiled: list[str] = []

    def record_compile(pattern: str, **kwargs):
        """Record the real RE2 compilation, without replacing its matching behavior."""
        compiled.append(pattern)
        return compile_re2(pattern, **kwargs)

    monkeypatch.setattr(re2, "compile", record_compile)
    expression = "(ab|cd)+"
    accepts = filters.compiled(f'textPayload{operator}"{expression}"')
    assert accepts({"textPayload": "abcd"}) is matched
    assert accepts({"textPayload": "xy"}) is not matched
    assert compiled == [expression]
