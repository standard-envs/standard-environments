"""Alert triage's intake, loaded as the worker loads it, over Gmail's recorded responses:
a notice yields the alerts that passed DMARC from a pinned sender, and the cursor's move."""

from __future__ import annotations

import copy
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from ge_api.testing import write_triggered_plugin
from ge_core.plugin_trigger import (
    RENEW_AT_KEY,
    IssueRecord,
    RenewResult,
    StateEntry,
    TriggerBatch,
    TriggerContext,
    TriggerMessage,
    load_intake,
)
from ge_core.run_plugins import plugin

HERE = Path(__file__).parent
DATA = HERE / "data" / "gmail"
MAILBOX = "recipient@example.com"
CURSOR_KEY = f"gmail-history:{MAILBOX}"
AIKIDO_LABEL = "Label_3514298311578272133"
GCP_LABEL = "Label_4938176943291652122"
NOTICE = TriggerMessage({}, json.dumps({"emailAddress": MAILBOX, "historyId": "3867730"}).encode())


def _recorded(name: str) -> Any:
    """A response Gmail returned, as recorded (history files carry their status)."""
    return json.loads((DATA / name).read_text())


def _quota_refusal() -> httpx.Response:
    """Gmail's refusal for the per-minute allowance, recorded 2026-11-12 on `GET /labels`
    (project number changed; its trailing Help detail was not captured)."""
    recorded = _recorded("quota-exceeded.json")
    return httpx.Response(recorded["status"], json=recorded["body"])


class Mailbox:
    """Gmail's recorded responses behind `httpx.MockTransport`, by route."""

    def __init__(self) -> None:
        """Start with the Aikido alert added under its label, and nothing under GCP's."""
        self.added = {AIKIDO_LABEL: ["m-aikido"], GCP_LABEL: []}
        self.messages = {"m-aikido": _recorded("message-aikidio.json")}
        self.history_status = 200
        self.down = False
        self.requests: list[httpx.Request] = []
        self.secrets: Any = None
        self.modified: list[str] = []
        self.extra_labels: list[dict[str, str]] = []
        #: Message ids Gmail refuses to read for quota, and each message's own history record id.
        self.over_quota: set[str] = set()
        self.all_over_quota = False
        #: Messages whose label write Gmail refuses for quota, and a mailbox the token cannot read.
        self.over_quota_labels: set[str] = set()
        self.forbidden = False
        #: The mailbox history id a label's listing answers with, when not the recorded one.
        self.listed_through: dict[str, int] = {}
        self.records: dict[str, int] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one Gmail call the way the API did when it was recorded."""
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("gmail is down")
        if self.all_over_quota:
            return _quota_refusal()
        if self.forbidden:
            error = {"code": 403, "message": "Request had insufficient authentication scopes."}
            return httpx.Response(403, json={"error": {**error, "status": "PERMISSION_DENIED"}})
        path = request.url.path.removeprefix("/gmail/v1/users/me")
        if path == "/labels":
            if request.method == "POST":
                return httpx.Response(200, json={"id": "Label_created", **json.loads(request.content)})
            recorded = _recorded("labels.json")
            return httpx.Response(200, json={"labels": recorded["labels"] + self.extra_labels})
        if path == "/profile":
            return httpx.Response(200, json=_recorded("profile.json"))
        if path == "/history":
            if self.history_status != 200:
                recorded = _recorded("history-too-old.json")
                return httpx.Response(recorded["status"], json=recorded["body"])
            ids = self.added[request.url.params["labelId"]]
            body = copy.deepcopy(_recorded("history-added.json")["body"])
            body["history"][0]["messagesAdded"] = [{"message": {"id": mail_id, "threadId": mail_id}} for mail_id in ids]
            if self.records:
                # One record per message, as Gmail lists a backlog (each record has its own id).
                added = [{"message": {"id": mail_id, "threadId": mail_id}} for mail_id in ids]
                body["history"] = [{"id": str(self.records[a["message"]["id"]]), "messagesAdded": [a]} for a in added]
            if not ids:
                body = copy.deepcopy(_recorded("history-empty.json")["body"])
            if listed_through := self.listed_through.get(request.url.params["labelId"]):
                body["historyId"] = str(listed_through)
            return httpx.Response(200, json=body)
        if path == "/messages":
            label = request.url.params["labelIds"]
            return httpx.Response(200, json={"messages": [{"id": i} for i in self.added[label]]})
        mail_id = path.removeprefix("/messages/")
        if mail_id.endswith("/modify"):
            if mail_id.removesuffix("/modify") in self.over_quota_labels:
                return _quota_refusal()
            self.modified.append(mail_id.removesuffix("/modify"))
            return httpx.Response(200, json={})
        if mail_id in self.over_quota:
            return _quota_refusal()
        if mail_id not in self.messages:
            error = {"code": 404, "message": "Requested entity was not found."}
            return httpx.Response(404, json={"error": error})
        return httpx.Response(200, json={**self.messages[mail_id], "id": mail_id})

    def header(self, mail_id: str, name: str, value: str) -> None:
        """Replace one header of a stored message."""
        for header in self.messages[mail_id]["payload"]["headers"]:
            if header["name"].lower() == name:
                header["value"] = value


@pytest.fixture
def mailbox() -> Mailbox:
    """A mailbox holding one recorded Aikido alert."""
    return Mailbox()


@pytest.fixture
def ingest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mailbox: Mailbox):  # noqa: ANN201
    """The shipped intake, imported through a plugin folder as the worker imports it,
    with Gmail answered by *mailbox*."""
    folder = write_triggered_plugin(tmp_path / "plugins", "alert-triage")
    shutil.rmtree(folder / "intake")
    shutil.copytree(
        HERE.parent / "src" / "intake",
        folder / "intake",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    function = load_intake(plugin("alert-triage", tmp_path / "plugins"))
    from_package = function.__globals__

    def gmail_client(secrets):  # noqa: ANN001, ANN202
        """A client on the recorded mailbox, in place of the Secret Manager sign-in."""
        mailbox.secrets = secrets
        from_gmail = from_package["GmailClient"]
        return from_gmail(
            token=lambda: "tok",
            base_url="https://gmail.test",
            transport=httpx.MockTransport(mailbox.handle),
        )

    monkeypatch.setitem(from_package, "gmail_client", gmail_client)
    return function


def _context(cursor: int | None = 3862249, *, age: timedelta = timedelta(minutes=5), issues: dict | None = None):  # noqa: ANN202
    """The worker's context: a stored cursor written *age* ago, or none, and the log of runs."""
    state = {CURSOR_KEY: StateEntry(str(cursor), datetime.now(UTC) - age)} if cursor is not None else {}
    return TriggerContext("alert-triage", "proj", state, lambda: "tok", issues or {})


def test_the_first_notice_only_sets_where_the_cursor_starts(ingest, mailbox) -> None:
    """With no cursor nothing is read: the mailbox's own history id becomes it."""
    batch = ingest(_context(None), [NOTICE])

    assert batch == TriggerBatch((), {CURSOR_KEY: "3867730"})
    assert not any("/messages" in str(r.url) for r in mailbox.requests)


def test_a_recorded_aikido_alert_that_passed_dmarc_is_one_event(ingest, mailbox) -> None:
    """The event's key is the Gmail message id, its verdict names the pinned sender and
    carries the alert, and the cursor moves to what the history covered."""
    batch = ingest(_context(), [NOTICE])

    [event] = batch.events
    assert event.key == "m-aikido"
    verdict = dict(event.verdict)
    assert (verdict["sender"], verdict["source"], verdict["mailbox"]) == (
        "hello@aikido.dev",
        "aikido",
        MAILBOX,
    )
    assert verdict["auth_result"].startswith("dmarc=pass")
    assert verdict["source_ref"] == "52083655"
    assert verdict["subject"] == "davidbzyk: Aikido detected a new critical issue"
    assert "undici" in verdict["text"]
    assert verdict["sites"] == []  # the shipped Aikido row lists no site, so triage reads no page
    assert batch.state == {CURSOR_KEY: "3864281"}


def test_a_google_alert_is_an_event_unless_it_is_the_agents_own(ingest, mailbox) -> None:
    """The second pinned sender starts a run, except for the agent's own failure alerts."""
    mailbox.added = {AIKIDO_LABEL: [], GCP_LABEL: ["m-gcp", "m-own"]}
    mailbox.messages = {
        "m-gcp": _recorded("message-google-cloud-error-messages.json"),
        "m-own": _recorded("message-google-cloud-error-messages.json"),
    }
    mailbox.header("m-own", "subject", "[ALERT] alert-triage: the job failed")

    batch = ingest(_context(), [NOTICE])

    assert [(e.key, e.verdict["source"]) for e in batch.events] == [("m-gcp", "gcp")]
    assert batch.events[0].verdict["source_ref"] == "0.oeo5ywy8j87u"


def test_a_recovered_google_alert_starts_no_event_and_the_cursor_still_moves(ingest, mailbox) -> None:
    """Google sends a second email when an incident clears; the firing one already started the run."""
    mailbox.added = {AIKIDO_LABEL: [], GCP_LABEL: ["m-firing", "m-recovered"]}
    mailbox.messages = {
        "m-firing": _recorded("message-google-cloud-error-messages.json"),
        "m-recovered": _recorded("message-google-cloud-error-messages.json"),
    }
    mailbox.header("m-firing", "subject", "[ALERT - No severity] Failed jobs by kind and reason")
    mailbox.header("m-recovered", "subject", "[RESOLVED - No severity] Failed jobs by kind and reason")

    batch = ingest(_context(), [NOTICE])

    assert [e.key for e in batch.events] == ["m-firing"]
    assert int(next(iter(batch.state.values()))) > 3862249


def test_a_failed_dmarc_starts_no_event_and_the_cursor_still_moves(ingest, mailbox) -> None:
    """Mail that claims a pinned sender without passing for its domain is dropped."""
    mailbox.header(
        "m-aikido",
        "authentication-results",
        "mx.google.com; dmarc=fail (p=REJECT) header.from=aikido.dev",
    )

    batch = ingest(_context(), [NOTICE])

    assert batch.events == ()
    assert batch.state == {CURSOR_KEY: "3864281"}


def test_a_passing_dmarc_for_another_domain_starts_no_event(ingest, mailbox) -> None:
    """The pass must be for the sender's own domain."""
    mailbox.header(
        "m-aikido",
        "authentication-results",
        "mx.google.com; dmarc=pass (p=REJECT) header.from=attacker.example",
    )

    assert ingest(_context(), [NOTICE]).events == ()


def test_a_sender_that_is_not_pinned_starts_no_event_even_with_a_dmarc_pass(ingest, mailbox) -> None:
    """Only the exact addresses in the policy start work: another address whose own
    domain passes DMARC is still no alert."""
    mailbox.header("m-aikido", "from", "Someone <someone@example.com>")
    mailbox.header(
        "m-aikido",
        "authentication-results",
        "mx.google.com; dmarc=pass (p=REJECT) header.from=example.com",
    )

    assert ingest(_context(), [NOTICE]).events == ()


def test_an_address_that_only_starts_with_a_pinned_one_is_no_alert(ingest, mailbox) -> None:
    """A lookalike domain does not match the pinned address."""
    mailbox.header("m-aikido", "from", "Aikido <hello@aikido.dev.evil.example>")
    mailbox.header(
        "m-aikido",
        "authentication-results",
        "mx.google.com; dmarc=pass (p=REJECT) header.from=aikido.dev.evil.example",
    )

    assert ingest(_context(), [NOTICE]).events == ()


def test_one_message_under_two_labels_is_one_event(ingest, mailbox) -> None:
    """The ids of every label's history are folded before any message is read."""
    mailbox.added[GCP_LABEL] = ["m-aikido"]

    assert [e.key for e in ingest(_context(), [NOTICE]).events] == ["m-aikido"]


def test_an_expired_history_lists_the_labels_from_before_the_cursors_time(ingest, mailbox) -> None:
    """A cursor older than Gmail keeps history re-lists recent mail, and starts over
    at the mailbox's current history id."""
    mailbox.history_status = 404

    batch = ingest(_context(age=timedelta(days=9)), [NOTICE])

    assert [e.key for e in batch.events] == ["m-aikido"]
    assert batch.state == {CURSOR_KEY: "3867730"}
    listed = [r for r in mailbox.requests if r.url.path.endswith("/messages")]
    assert listed and all("after" in r.url.params["q"] for r in listed)


def test_the_cursor_never_moves_back(ingest, mailbox) -> None:
    """A history that covers less than what is stored leaves the stored cursor."""
    batch = ingest(_context(cursor=4_000_000), [NOTICE])

    assert batch.state == {CURSOR_KEY: "4000000"}


def _backlog(mailbox: Mailbox) -> None:
    """Three Google alerts about three policies, each added at its own history record."""
    mailbox.added = {AIKIDO_LABEL: [], GCP_LABEL: ["m-1", "m-2", "m-3"]}
    mailbox.messages = {m: _recorded("message-google-cloud-error-messages.json") for m in mailbox.added[GCP_LABEL]}
    mailbox.records = {"m-1": 3862300, "m-2": 3862400, "m-3": 3862500}
    for number, mail in enumerate(mailbox.messages, start=1):
        mailbox.header(mail, "subject", f"[ALERT - No severity] Policy {number} on general-envs")


def test_a_backlog_cut_short_by_gmails_quota_keeps_what_it_read(ingest, mailbox) -> None:
    """2026-11-12: a day of unread alerts cost more than a minute of Gmail's allowance, and every
    retry began again. The read part is returned, and the cursor stops before the unread mail."""
    _backlog(mailbox)
    mailbox.over_quota = {"m-3"}

    batch = ingest(_context(), [NOTICE])

    assert [e.key for e in batch.events] == ["m-1", "m-2"]
    assert batch.state == {CURSOR_KEY: "3862400"}
    assert batch.retry_after == 60


def test_a_quota_cut_never_passes_what_an_earlier_labels_listing_covered(ingest, mailbox) -> None:
    """Greptile, PR 1817: labels are listed one after another, so mail can land under the first
    after its listing; the cursor stays at or below what every listing covered."""
    _backlog(mailbox)
    mailbox.listed_through = {AIKIDO_LABEL: 3862350}
    mailbox.over_quota = {"m-3"}

    batch = ingest(_context(), [NOTICE])

    assert [e.key for e in batch.events] == ["m-1", "m-2"]
    assert batch.state == {CURSOR_KEY: "3862350"}


def test_a_quota_cut_inside_one_history_record_reads_that_record_again(ingest, mailbox) -> None:
    """Gmail can add two messages at one record, so the cursor stays at the record before it."""
    _backlog(mailbox)
    mailbox.records = {"m-1": 3862300, "m-2": 3862400, "m-3": 3862400}
    mailbox.over_quota = {"m-3"}

    batch = ingest(_context(), [NOTICE])

    assert [e.key for e in batch.events] == ["m-1", "m-2"]
    assert batch.state == {CURSOR_KEY: "3862300"}


def test_the_next_read_after_a_quota_cut_takes_up_where_it_stopped(ingest, mailbox) -> None:
    """The stored cursor is the last read record, and Gmail lists what was added after it."""
    _backlog(mailbox)
    mailbox.added[GCP_LABEL] = ["m-3"]

    batch = ingest(_context(cursor=3862400), [NOTICE])

    assert [e.key for e in batch.events] == ["m-3"]
    assert batch.retry_after is None


def test_a_label_gmails_quota_refuses_stops_the_read_before_that_mail(ingest, mailbox) -> None:
    """The mail whose label was refused is read again next time, so it still gets its label."""
    _backlog(mailbox)
    for mail in mailbox.messages:
        mailbox.header(mail, "subject", GCP_SUBJECT)
    mailbox.over_quota_labels = {"m-3"}

    batch = ingest(_context(), [NOTICE])

    assert ([e.key for e in batch.events], mailbox.modified) == (["m-1"], ["m-2"])
    assert (batch.state, batch.retry_after) == ({CURSOR_KEY: "3862400"}, 60)


def test_a_403_that_is_no_rate_limit_still_fails_the_read(ingest, mailbox) -> None:
    """A missing permission is no allowance to wait for: the batch fails as before."""
    _backlog(mailbox)
    mailbox.forbidden = True

    with pytest.raises(Exception, match="insufficient authentication scopes"):
        ingest(_context(), [NOTICE])


def test_a_quota_refusal_on_the_first_mail_waits_and_stores_nothing(ingest, mailbox) -> None:
    """Nothing was read, so nothing is launched and the cursor stays; the read is tried a minute later."""
    _backlog(mailbox)
    mailbox.over_quota = {"m-1"}

    batch = ingest(_context(), [NOTICE])

    assert (batch.events, dict(batch.state), batch.retry_after) == ((), {}, 60)


def test_a_quota_refusal_on_the_listing_waits_and_stores_nothing(ingest, mailbox) -> None:
    """2026-11-12: Gmail also refused the label, profile and history reads that come before any mail."""
    _backlog(mailbox)
    mailbox.all_over_quota = True

    batch = ingest(_context(), [NOTICE])

    assert (batch.events, dict(batch.state), batch.retry_after) == ((), {}, 60)


def test_one_read_lists_the_mailboxs_labels_once_however_much_mail_it_labels(ingest, mailbox) -> None:
    """2026-11-12: one pass listed the labels 152 times, once per label it wrote."""
    mailbox.added = {AIKIDO_LABEL: [], GCP_LABEL: ["m-1", "m-2", "m-3"]}
    mailbox.messages = {m: _recorded("message-google-cloud-error-messages.json") for m in ("m-1", "m-2", "m-3")}
    for mail in mailbox.messages:
        mailbox.header(mail, "subject", GCP_SUBJECT)

    ingest(_context(), [NOTICE])

    assert mailbox.modified == ["m-2", "m-3"]
    listings = [r for r in mailbox.requests if r.url.path.endswith("/labels") and r.method == "GET"]
    assert len(listings) == 1


def test_gmail_being_down_raises_so_pubsub_redelivers(ingest, mailbox) -> None:
    """No batch comes back, so no state is stored and nothing is launched."""
    mailbox.down = True

    with pytest.raises(httpx.ConnectError):
        ingest(_context(), [NOTICE])


def test_a_message_deleted_since_gmail_listed_it_is_skipped_and_the_cursor_moves(ingest, mailbox) -> None:
    """Retrying cannot bring it back, so it must not hold up the alerts behind it."""
    mailbox.added[AIKIDO_LABEL] = ["m-deleted", "m-aikido"]

    batch = ingest(_context(), [NOTICE])

    assert [event.key for event in batch.events] == ["m-aikido"]
    assert int(batch.state[CURSOR_KEY]) > 3862249


@pytest.mark.parametrize("down", [False, True])
def test_the_secret_reader_is_closed_when_the_read_ends(ingest, mailbox, down: bool) -> None:
    """Its connections go with the call, whether Gmail answered or not."""
    mailbox.down = down

    if down:
        with pytest.raises(httpx.ConnectError):
            ingest(_context(), [NOTICE])
    else:
        ingest(_context(), [NOTICE])

    assert mailbox.secrets._http.is_closed


AIKIDO_ISSUE = "aikido:52083655"
GCP_POLICY = "gcp:Failed jobs by kind and reason on general-envs-poc-20260824 ge-dev-main"
RECORDED_PR = "https://github.com/o/r/pull/20"
GCP_SUBJECT = "[ALERT - No severity] Failed jobs by kind and reason on general-envs-poc-20260824 ge-dev-main"


def _ended(
    *, pr: str | None = RECORDED_PR, label: str = "triage/pr", ago: timedelta = timedelta(hours=2)
) -> IssueRecord:
    """A finished run in the log, with what its closing step reported."""
    return IssueRecord(False, datetime.now(UTC) - ago, {"label": label, "pr_url": pr, "why": "opened"})


@pytest.fixture
def pull_is(ingest, monkeypatch):  # noqa: ANN001, ANN201
    """Set what GitHub answers about the recorded pull request."""

    def set_state(state: str) -> None:
        """Make every pull request lookup return *state*."""
        monkeypatch.setattr(ingest.__globals__["PullStates"], "__call__", lambda self, url: state)

    return set_state


def test_several_emails_about_one_policy_start_one_run(ingest, mailbox) -> None:
    """Google gives each firing a new incident id, so the policy in the subject is the issue."""
    mailbox.added = {AIKIDO_LABEL: [], GCP_LABEL: ["m-1", "m-2", "m-3"]}
    mailbox.messages = {m: _recorded("message-google-cloud-error-messages.json") for m in ("m-1", "m-2", "m-3")}
    for mail in mailbox.messages:
        mailbox.header(mail, "subject", GCP_SUBJECT)

    batch = ingest(_context(), [NOTICE])

    assert [(e.key, e.issue) for e in batch.events] == [("m-1", GCP_POLICY)]
    assert mailbox.modified == ["m-2", "m-3"]


def test_a_fresh_email_starts_the_retry_when_the_launched_one_is_read_again(ingest, mailbox) -> None:
    """A refused launch can leave the cursor behind an email that did start a run, and launching that one
    again returns its old run, so it must not take the issue's one start in this read."""
    mailbox.added = {AIKIDO_LABEL: [], GCP_LABEL: ["m-old", "m-new"]}
    mailbox.messages = {m: _recorded("message-google-cloud-error-messages.json") for m in ("m-old", "m-new")}
    for mail in mailbox.messages:
        mailbox.header(mail, "subject", GCP_SUBJECT)
    record = IssueRecord(False, datetime.now(UTC) - timedelta(days=2), None, "m-old")

    batch = ingest(_context(issues={GCP_POLICY: record}), [NOTICE])

    assert [e.key for e in batch.events] == ["m-new"] and mailbox.modified == []


def test_an_email_read_again_while_its_own_run_goes_is_left_alone(ingest, mailbox) -> None:
    """It started the run, so it is neither a repeat to label nor a new event."""
    batch = ingest(_context(issues={AIKIDO_ISSUE: IssueRecord(True, None, None, "m-aikido")}), [NOTICE])

    assert batch.events == () and mailbox.modified == []


def test_an_issue_with_a_run_in_progress_starts_no_second_run(ingest, mailbox) -> None:
    """The first email's run is still going, so a repeat only gets labeled."""
    batch = ingest(_context(issues={AIKIDO_ISSUE: IssueRecord(True, None, None)}), [NOTICE])

    assert batch.events == () and mailbox.modified == ["m-aikido"]


@pytest.mark.parametrize(("state", "runs"), [("open", False), ("merged", False), ("closed", True)])
def test_an_aikido_issue_follows_its_recorded_pull_request(ingest, mailbox, pull_is, state, runs) -> None:
    """Open or merged means handled; closed unmerged means it still needs work."""
    pull_is(state)

    batch = ingest(_context(issues={AIKIDO_ISSUE: _ended()}), [NOTICE])

    assert bool(batch.events) is runs


@pytest.mark.parametrize(("ago", "runs"), [(timedelta(hours=2), False), (timedelta(hours=25), True)])
def test_when_github_cannot_say_the_issue_waits_a_day(ingest, mailbox, pull_is, ago, runs) -> None:
    """A GitHub outage or an unreadable key must not turn every repeat email into a paid run."""
    pull_is("unknown")

    batch = ingest(_context(issues={AIKIDO_ISSUE: _ended(ago=ago)}), [NOTICE])

    assert bool(batch.events) is runs


def test_a_google_policy_firing_again_after_its_fix_merged_is_a_new_problem(ingest, mailbox, pull_is) -> None:
    """Unlike an Aikido issue, a merged fix does not end a policy that fires again."""
    pull_is("merged")
    mailbox.added = {AIKIDO_LABEL: [], GCP_LABEL: ["m-1"]}
    mailbox.messages = {"m-1": _recorded("message-google-cloud-error-messages.json")}
    mailbox.header("m-1", "subject", GCP_SUBJECT)

    batch = ingest(_context(issues={GCP_POLICY: _ended()}), [NOTICE])

    assert [e.key for e in batch.events] == ["m-1"]


def test_repeat_email_case_drops_its_mail_while_the_covering_pull_request_is_open(ingest, mailbox, pull_is) -> None:
    """A second recorded alert mail (`0.oex726qkyyoz`) is dropped and labeled while its PR is open."""
    mail = _recorded("message-gcp-0.oex726qkyyoz.json")
    mail_id = mail["id"]
    mailbox.added = {AIKIDO_LABEL: [], GCP_LABEL: [mail_id]}
    mailbox.messages = {mail_id: mail}
    first = ingest(_context(), [NOTICE])
    assert [(e.key, e.verdict["source_ref"]) for e in first.events] == [(mail_id, "0.oex726qkyyoz")]
    pull_is("open")
    repeat = ingest(_context(issues={first.events[0].issue: _ended()}), [NOTICE])
    assert repeat.events == () and mailbox.modified == [mail_id]


def test_an_issue_already_handled_starts_no_run(ingest, mailbox) -> None:
    """A run that closed it as handled, with proof, is the end of that issue."""
    batch = ingest(_context(issues={AIKIDO_ISSUE: _ended(pr=None, label="triage/no-action")}), [NOTICE])

    assert batch.events == ()


@pytest.mark.parametrize(("ago", "runs"), [(timedelta(hours=3), False), (timedelta(hours=25), True)])
def test_a_no_change_the_model_chose_is_not_handled_and_retries_after_a_day(ingest, mailbox, ago, runs) -> None:
    """Handled is decided by code: a run whose actor changed nothing or rejected the plan
    is not proof, so the issue runs again after the retry window, not never."""
    outcome = {"label": "triage/no-action", "pr_url": None, "why": "the triage changed nothing", "handled": False}
    record = IssueRecord(False, datetime.now(UTC) - ago, outcome)

    batch = ingest(_context(issues={AIKIDO_ISSUE: record}), [NOTICE])

    assert bool(batch.events) is runs


@pytest.mark.parametrize(("ago", "runs"), [(timedelta(hours=3), False), (timedelta(hours=25), True)])
def test_a_failed_issue_tries_again_after_a_day(ingest, mailbox, ago, runs) -> None:
    """Every firing is not a new paid run; the next day's firing is."""
    record = IssueRecord(False, datetime.now(UTC) - ago, None)

    batch = ingest(_context(issues={AIKIDO_ISSUE: record}), [NOTICE])

    assert bool(batch.events) is runs


def test_a_retry_tells_triage_how_the_last_attempt_ended(ingest, mailbox) -> None:
    """The run gets the issue's history in its input."""
    record = IssueRecord(
        False, datetime.now(UTC) - timedelta(hours=25), {"label": "triage/needs-you", "why": "the gate failed"}
    )

    batch = ingest(_context(issues={AIKIDO_ISSUE: record}), [NOTICE])

    assert "triage/needs-you: the gate failed" in batch.events[0].verdict["history"]


@pytest.mark.parametrize(("ago", "runs"), [(timedelta(hours=3), False), (timedelta(hours=25), True)])
def test_a_google_policy_closed_as_handled_can_fire_again_the_next_day(ingest, mailbox, ago, runs) -> None:
    """A policy is not a one-time issue: being handled once must not silence it for good."""
    mailbox.added = {AIKIDO_LABEL: [], GCP_LABEL: ["m-1"]}
    mailbox.messages = {"m-1": _recorded("message-google-cloud-error-messages.json")}
    mailbox.header("m-1", "subject", GCP_SUBJECT)
    record = _ended(pr=None, label="triage/no-action", ago=ago)

    batch = ingest(_context(issues={GCP_POLICY: record}), [NOTICE])

    assert bool(batch.events) is runs


@pytest.mark.parametrize(("state", "runs"), [("open", False), ("merged", False), ("closed", True)])
def test_an_issue_closed_as_covered_by_a_pull_request_follows_that_pull_request(
    ingest, mailbox, pull_is, state, runs
) -> None:
    """Handled because a pull request covers it holds only while that pull request stands."""
    pull_is(state)

    batch = ingest(_context(issues={AIKIDO_ISSUE: _ended(label="triage/no-action")}), [NOTICE])

    assert bool(batch.events) is runs


def test_the_github_client_is_closed_once_the_token_is_minted(ingest, monkeypatch) -> None:
    """The intake runs in a long-lived worker, so each lookup must give its connections back."""
    made: list[Any] = []

    class App:
        """Stands in for the GitHub App client, noting whether it was closed."""

        def __init__(self, credentials: str, *, transport: Any = None) -> None:
            """Take the same arguments as the real client and start open."""
            self.closed = False
            made.append(self)

        def token(self, repo: str, permissions: Any) -> str:
            """Return a fixed token."""
            return "tok"

        def close(self) -> None:
            """Note the close."""
            self.closed = True

    states = ingest.__globals__["PullStates"]
    record = states.__call__.__globals__
    monkeypatch.setitem(record, "GithubApp", App)
    reply = httpx.MockTransport(lambda request: httpx.Response(200, json={"state": "open", "merged": False}))

    assert states(type("Secrets", (), {"read": lambda self, name: "{}"})(), reply)(RECORDED_PR) == "open"
    assert [app.closed for app in made] == [True]


def test_a_pull_request_is_asked_about_on_the_repository_its_url_names(ingest, monkeypatch) -> None:
    """A record kept from an earlier target names that repository; the same number elsewhere is another PR."""
    minted: list[str] = []
    asked: list[str] = []

    class App:
        """Stands in for the GitHub App client, noting which repository each token is for."""

        def __init__(self, credentials: str, *, transport: Any = None) -> None:
            """Take the same arguments as the real client."""

        def token(self, repo: str, permissions: Any) -> str:
            """Note the repository and return a token for it."""
            minted.append(repo)
            return f"tok-{repo}"

        def close(self) -> None:
            """Nothing to give back."""

    def github(request: httpx.Request) -> httpx.Response:
        """Answer every pull request as merged, noting the path asked."""
        asked.append(request.url.path)
        return httpx.Response(200, json={"state": "closed", "merged": True})

    states = ingest.__globals__["PullStates"]
    monkeypatch.setitem(states.__call__.__globals__, "GithubApp", App)
    lookup = states(type("Secrets", (), {"read": lambda self, name: "{}"})(), httpx.MockTransport(github))

    assert lookup("https://github.com/davidbzyk/ge-smoke-target/pull/20") == "merged"
    assert lookup("https://github.com/davidbzyk/general-environments/pull/7") == "merged"
    assert asked == ["/repos/davidbzyk/ge-smoke-target/pulls/20", "/repos/davidbzyk/general-environments/pulls/7"]
    assert minted == ["davidbzyk/ge-smoke-target", "davidbzyk/general-environments"]


@pytest.fixture
def renew(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mailbox: Mailbox):  # noqa: ANN201
    """The shipped renew, loaded through the plugin folder as the worker's sweep loads it,
    with Gmail answered by *mailbox* and Slack's posts recorded on it."""
    from ge_core.plugin_trigger import load_renew

    folder = write_triggered_plugin(tmp_path / "plugins", "alert-triage")
    shutil.rmtree(folder / "intake")
    shutil.copytree(HERE.parent / "src" / "intake", folder / "intake", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(HERE.parent / "src" / "config", folder / "config")
    manifest = folder / "plugin.toml"
    manifest.write_text(manifest.read_text().replace('ingest"\n', 'ingest"\nrenew = "intake:renew"\n'))
    function = load_renew(plugin("alert-triage", tmp_path / "plugins"))
    assert function is not None
    from_package = function.__globals__
    client = from_package["gmail_client"].__globals__["GmailClient"]
    mailbox.posted: list[tuple[str, str]] = []

    def gmail_client(secrets):  # noqa: ANN001, ANN202
        """A client on the recorded mailbox, in place of the Secret Manager sign-in."""
        if mailbox.down:
            raise from_package["ConsentError"]("token refresh refused: invalid_grant")
        return client(token=lambda: "tok", base_url="https://gmail.test", transport=httpx.MockTransport(mailbox.handle))

    class Slack:
        """Records what would be posted, in place of the Web API."""

        def __init__(self, token: str, channel: str) -> None:
            """Remember the channel."""
            self.channel = channel

        def __enter__(self):  # noqa: ANN204
            """Use as a context manager, as the renewal does."""
            return self

        def __exit__(self, *exc) -> None:  # noqa: ANN002
            """Record that the client was closed."""
            mailbox.closed = True

        def post(self, text: str) -> str | None:
            """Record the post, or fail as an unreachable or refusing Slack does."""
            if getattr(mailbox, "slack_down", False):
                raise httpx.ConnectError("slack.com is unreachable")
            if getattr(mailbox, "slack_refuses", False):
                return None
            mailbox.posted.append((self.channel, text))
            return "1.0"

    class Secrets:
        """A Secret Manager stand-in holding the bot token."""

        def __init__(self, project: str, *, token) -> None:  # noqa: ANN001
            """Accept the project and token."""

        def __enter__(self):  # noqa: ANN204
            """Use as a context manager."""
            return self

        def __exit__(self, *exc) -> None:  # noqa: ANN002
            """Nothing to release."""

        def read(self, name: str) -> str:
            """Every secret reads as a fixed value."""
            return f"value-of-{name}"

    monkeypatch.setitem(from_package, "gmail_client", gmail_client)
    monkeypatch.setitem(from_package, "Slack", Slack)
    monkeypatch.setitem(from_package, "SecretStore", Secrets)
    return function


def test_renew_watches_every_senders_label_on_the_plugins_topic(renew, mailbox) -> None:
    """The watch covers both pinned senders' labels and stores renew-at 3 days before expiry."""
    original = mailbox.handle

    def handle(request: httpx.Request) -> httpx.Response:
        """Answer `/watch` as Gmail did on 2026-11-10; everything else as recorded."""
        if request.url.path.endswith("/watch"):
            mailbox.requests.append(request)
            return httpx.Response(200, json=_recorded("watch.json"))
        return original(request)

    mailbox.handle = handle  # type: ignore[method-assign]
    now = datetime.now(UTC)
    prior = _context()
    state_with_alert = {
        **prior.state,
        "renew-slack-alerted-at": StateEntry("2026-11-10T00:00:00+00:00", now),
    }
    result = renew(TriggerContext(prior.plugin, prior.project, state_with_alert, prior.token))
    assert isinstance(result, RenewResult)
    assert result.error is None
    expected_renew_at = datetime.fromtimestamp(1794930079.871, UTC) - timedelta(days=3)
    assert result.state == {
        RENEW_AT_KEY: expected_renew_at.isoformat(),
        "renew-slack-alerted-at": "",
    }
    [watch] = [r for r in mailbox.requests if r.url.path.endswith("/watch")]
    body = json.loads(watch.content)
    assert body["topicName"] == "projects/proj/topics/alert-triage-gmail"
    assert sorted(body["labelIds"]) == sorted([AIKIDO_LABEL, GCP_LABEL])
    assert mailbox.posted == []


def test_a_lapsed_sign_in_tells_slack_how_to_sign_in_again_and_returns_error(renew, mailbox) -> None:
    """Google refusing the token posts to Slack once a day, records when, and returns error."""
    mailbox.down = True
    result = renew(_context())
    assert result.error is not None and "invalid_grant" in str(result.error)
    assert "renew-slack-alerted-at" in result.state and RENEW_AT_KEY not in result.state
    [(channel, text)] = mailbox.posted
    assert channel == "C0CFMNLB1PF"
    assert "could not be renewed" in text and "invalid_grant" in text
    assert "Sign in again: https://app.standardenvs.com/api/ge/plugin-events/alert-triage/sign-in" in text
    assert mailbox.closed is True

    # Repeat failure within 1 day does not re-post to Slack.
    now = datetime.now(UTC)
    base = _context()
    repeat = renew(
        TriggerContext(
            base.plugin,
            base.project,
            {**base.state, "renew-slack-alerted-at": StateEntry(result.state["renew-slack-alerted-at"], now)},
            base.token,
        )
    )
    assert repeat.error is not None and repeat.state == {}
    assert len(mailbox.posted) == 1

    # Failure after 1 day posts a daily reminder and updates the timestamp.
    stale = (now - timedelta(days=1, minutes=1)).isoformat()
    daily = renew(
        TriggerContext(
            base.plugin,
            base.project,
            {**base.state, "renew-slack-alerted-at": StateEntry(stale, now)},
            base.token,
        )
    )
    assert daily.error is not None and "renew-slack-alerted-at" in daily.state
    assert len(mailbox.posted) == 2


def test_the_day_between_notices_starts_when_slack_took_the_last_one(renew, mailbox, monkeypatch) -> None:
    """A minute spent on Gmail's refusal does not bring the next notice forward."""
    clock = [datetime(2026, 12, 7, tzinfo=UTC)]
    refuse = renew.__globals__["gmail_client"]

    class Clock(datetime):
        """The renewal's clock, which only this test moves."""

        @classmethod
        def now(cls, tz=None) -> datetime:  # noqa: ANN001
            """The time this test set."""
            return clock[0]

    def slow(secrets):  # noqa: ANN001, ANN202
        """Gmail refuses after a minute."""
        clock[0] += timedelta(minutes=1)
        return refuse(secrets)

    monkeypatch.setitem(renew.__globals__, "datetime", Clock)
    monkeypatch.setitem(renew.__globals__, "gmail_client", slow)
    mailbox.down = True
    told = renew(_context()).state["renew-slack-alerted-at"]
    clock[0] += timedelta(days=1, seconds=-1)
    base = _context()
    state = {**base.state, "renew-slack-alerted-at": StateEntry(told, clock[0])}
    renew(TriggerContext(base.plugin, base.project, state, base.token))
    assert len(mailbox.posted) == 1


def test_a_notice_slack_cannot_take_leaves_gmails_refusal_and_records_no_alert(renew, mailbox, caplog) -> None:
    """A failed Slack post does not record renew-slack-alerted-at and keeps Gmail's error."""
    mailbox.down, mailbox.slack_down = True, True
    result = renew(_context())
    assert result.error is not None and "invalid_grant" in str(result.error)
    assert result.state == {}
    assert "renewal notice to slack failed" in caplog.text


def test_a_notice_slack_refuses_records_no_alert(renew, mailbox) -> None:
    """Nobody saw a post Slack refused, so the next failure posts again."""
    mailbox.down, mailbox.slack_refuses = True, True
    result = renew(_context())
    assert result.error is not None and "invalid_grant" in str(result.error)
    assert result.state == {}


@pytest.fixture
def on_slack(tmp_path: Path, mailbox: Mailbox):  # noqa: ANN201
    """The shipped press handler, imported through the plugin folder as the API imports
    it, with Gmail answered by *mailbox* and the Secret Manager sign-in stubbed."""
    from ge_core.plugin_trigger import load_plugin_function

    folder = write_triggered_plugin(tmp_path / "plugins", "alert-triage")
    shutil.rmtree(folder / "intake")
    shutil.copytree(HERE.parent / "src" / "intake", folder / "intake", ignore=shutil.ignore_patterns("__pycache__"))
    function = load_plugin_function(plugin("alert-triage", tmp_path / "plugins"), "intake:on_slack")
    client = function.__globals__["gmail_client"].__globals__["GmailClient"]
    function.__globals__["gmail_client"] = lambda secrets: client(
        token=lambda: "tok", base_url="https://gmail.test", transport=httpx.MockTransport(mailbox.handle)
    )
    function.__globals__["SecretStore"] = lambda project, token: _NoSecrets()
    return function


class _NoSecrets:
    """A Secret Manager stand-in: the Gmail sign-in is stubbed, so nothing is read."""

    def __enter__(self):  # noqa: ANN204
        """Use as a context manager."""
        return self

    def __exit__(self, *exc) -> None:  # noqa: ANN002
        """Nothing to release."""


def _slack_press(action: str, outcome: dict | None = None):  # noqa: ANN202
    """A press on the recorded Aikido alert's run, as the API builds it."""
    from ge_core.plugin_trigger import SlackPress

    verdict = {"gmail_message_id": "m-aikido", "source": "aikido", "history": "older"}
    ended = datetime(2026, 11, 3, 14, 5, tzinfo=UTC)
    return SlackPress(action, "U0ADMIN01", "a-1", "m-aikido", verdict, "aikido:52083655", outcome, ended)


def test_close_labels_the_email_no_action_and_takes_needs_you_off(on_slack, mailbox) -> None:
    """The mailbox then says how the alert ended, and the stored outcome agrees."""
    mailbox.extra_labels = [{"id": "Label_needs_you", "name": "triage/needs-you"}]
    answer = on_slack(_context(), _slack_press("close"))

    [modify] = [r for r in mailbox.requests if r.url.path.endswith("/modify")]
    change = json.loads(modify.content)
    assert change["removeLabelIds"] == ["Label_needs_you"] and len(change["addLabelIds"]) == 1
    assert answer.outcome["label"] == "triage/no-action" and answer.event is None
    # A person closed it, so it counts as handled for later alerts.
    assert answer.outcome["handled"] is True
    assert "<@U0ADMIN01>" in answer.reply


def test_run_again_is_a_new_event_carrying_the_last_attempt(on_slack) -> None:
    """Its key is new for each pressed run, and triage reads how the last attempt ended."""
    last = {"label": "triage/needs-you", "why": "the push failed"}
    answer = on_slack(_context(), _slack_press("run_again", last))

    assert answer.event is not None
    assert answer.event.key == "m-aikido~again~a-1"
    assert answer.event.issue == "aikido:52083655"
    assert answer.event.verdict["history"] == (
        "An earlier run on this issue ended 2026-11-03 with triage/needs-you: the push failed"
    )


def test_the_sign_in_link_asks_for_the_mailbox_scope_and_a_refresh_token(tmp_path: Path) -> None:
    """Google returns a refresh token only for offline access with consent asked again."""
    from urllib.parse import parse_qs, urlsplit

    from ge_core.plugin_trigger import load_plugin_function

    folder = write_triggered_plugin(tmp_path / "plugins", "alert-triage")
    shutil.rmtree(folder / "intake")
    shutil.copytree(HERE.parent / "src" / "intake", folder / "intake", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(HERE.parent / "src" / "config", folder / "config")
    start = load_plugin_function(plugin("alert-triage", tmp_path / "plugins"), "intake:sign_in_url")
    web = json.dumps({"web": {"client_id": "web-id", "client_secret": "web-secret"}})

    class Secrets(_NoSecrets):
        """Holds the Web client."""

        def read(self, name: str) -> str:
            """The Web client's JSON."""
            assert name == "alert-triage-gmail-web-client"
            return web

    start.__globals__["SecretStore"] = lambda project, token: Secrets()
    query = parse_qs(urlsplit(start(_context(), "st-1")).query)
    assert query["client_id"] == ["web-id"] and query["state"] == ["st-1"]
    granted = query["scope"][0].split()
    assert granted == [
        f"https://www.googleapis.com/auth/gmail.{name}" for name in ("modify", "settings.basic", "settings.sharing")
    ]
    assert (query["access_type"], query["prompt"]) == (["offline"], ["consent"])
    assert query["redirect_uri"] == ["https://app.standardenvs.com/api/ge/plugin-events/alert-triage/sign-in/callback"]
    assert "web-secret" not in start(_context(), "st-1")


def test_finishing_a_sign_in_stores_the_token_beside_the_client_that_issued_it(tmp_path: Path) -> None:
    """A refresh token works only with its own client, so both secrets move together."""
    from ge_core.plugin_trigger import load_plugin_function

    folder = write_triggered_plugin(tmp_path / "plugins", "alert-triage")
    shutil.rmtree(folder / "intake")
    shutil.copytree(HERE.parent / "src" / "intake", folder / "intake", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(HERE.parent / "src" / "config", folder / "config")
    finish = load_plugin_function(plugin("alert-triage", tmp_path / "plugins"), "intake:finish_sign_in")
    web = json.dumps({"web": {"client_id": "web-id", "client_secret": "web-secret"}})
    added: list[tuple[str, str]] = []

    class Secrets(_NoSecrets):
        """Holds the Web client and records new versions."""

        def read(self, name: str) -> str:
            """The Web client's JSON."""
            return web

        def add_version(self, name: str, value: str) -> None:
            """Record the new version."""
            added.append((name, value))

    # Google's token endpoint answer to an authorization_code grant (OAuth 2.0 for web server apps).
    issued = {
        "access_token": "ya29.a",
        "expires_in": 3599,
        "refresh_token": "1//new",
        "scope": "x",
        "token_type": "Bearer",
    }
    real_client = finish.__globals__["httpx"].Client
    finish.__globals__["SecretStore"] = lambda project, token: Secrets()
    finish.__globals__["httpx"] = type(
        "H",
        (),
        {
            "Client": lambda timeout: real_client(
                transport=httpx.MockTransport(lambda r: httpx.Response(200, json=issued))
            )
        },
    )
    finish(_context(), "code-1")
    assert added == [("alert-triage-gmail-refresh-token", "1//new"), ("alert-triage-gmail-oauth-client", web)]


def test_a_pull_requests_head_branch_is_read_from_github(ingest, monkeypatch) -> None:
    """`head` reads GitHub's `head.ref` (the shape `GET /pulls/{n}` returns); a failed read is None."""

    class App:
        """Stands in for the GitHub App client."""

        def __init__(self, credentials: str, *, transport: Any = None) -> None:
            """Take the same arguments as the real client."""

        def token(self, repo: str, permissions: Any) -> str:
            """Return a fixed token."""
            return "tok"

        def close(self) -> None:
            """Nothing to give back."""

    states = ingest.__globals__["PullStates"]
    monkeypatch.setitem(states.__call__.__globals__, "GithubApp", App)
    secrets = type("Secrets", (), {"read": lambda self, name: "{}"})()
    body = {"state": "open", "merged": False, "head": {"ref": "bot/aikido-52083655", "sha": "a" * 40}}
    found = states(secrets, httpx.MockTransport(lambda request: httpx.Response(200, json=body)))
    gone = states(secrets, httpx.MockTransport(lambda request: httpx.Response(404, json={})))
    assert found.head(RECORDED_PR) == "bot/aikido-52083655"
    assert gone.head(RECORDED_PR) is None
