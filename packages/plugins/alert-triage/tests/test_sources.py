"""The mail sources an admin edits in Settings: the Gmail calls they make, over recorded
response shapes, and what saving, reading and suggesting do with a mailbox."""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from at_support import PLUGIN

from ge_core.plugin_trigger import RENEW_AT_KEY, SourceError, StateEntry, TriggerContext

DATA = Path(__file__).parent / "data" / "gmail"
GCP_LABEL = "Label_4938176943291652122"


@pytest.fixture
def intake(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The shipped intake package, imported as the worker and the API import it."""
    monkeypatch.syspath_prepend(str(PLUGIN / "src"))
    for name in [name for name in sys.modules if name == "intake" or name.startswith("intake.")]:
        monkeypatch.delitem(sys.modules, name)
    return importlib.import_module("intake")


def _client(intake: Any, handler: Any) -> Any:
    """A Gmail client answering through *handler*."""
    from intake.gmail import GmailClient

    return GmailClient(token=lambda: "t", transport=httpx.MockTransport(handler))


def test_filters_reads_each_sender_filter_and_what_it_labels(intake: Any) -> None:
    """A filter on a subject is not a sender filter, so it is left out."""
    recorded = json.loads((DATA / "filters.json").read_text())
    gmail = _client(intake, lambda request: httpx.Response(200, json=recorded))
    found = gmail.filters()
    assert [(f.sender, f.add_label_ids, f.only_from, f.only_labels) for f in found] == [
        ("alerting-noreply@google.com", (GCP_LABEL,), True, False),
        ("news@example.com", ("Label_news",), True, False),
        ("sc-noreply@google.com", ("Label_sc",), False, True),
    ]


def test_a_new_filter_labels_the_sender_and_keeps_mail_in_the_inbox(intake: Any) -> None:
    """The created filter only adds the label; the mail stays where it was."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the body and answer as Gmail answers a created filter."""
        sent.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"id": "ANe1Bm-new", **json.loads(request.content)})

    assert _client(intake, handler).create_filter("sc-noreply@google.com", "Label_sc") == "ANe1Bm-new"
    assert sent == [
        (
            "POST",
            "/gmail/v1/users/me/settings/filters",
            {"criteria": {"from": "sc-noreply@google.com"}, "action": {"addLabelIds": ["Label_sc"]}},
        )
    ]


def test_a_refusal_carries_gmails_status(intake: Any) -> None:
    """A 403 is told apart from other refusals, so saving can say to sign in again."""
    from intake.gmail import GmailError

    refused = {"error": {"code": 403, "message": "Request had insufficient authentication scopes."}}
    gmail = _client(intake, lambda request: httpx.Response(403, json=refused))
    with pytest.raises(GmailError) as raised:
        gmail.create_filter("a@example.com", "Label_a")
    assert raised.value.status == 403


def test_metadata_reads_the_three_headers_and_when_the_mail_came(intake: Any) -> None:
    """Only From, Subject and Authentication-Results are asked for."""
    recorded = json.loads((DATA / "message-metadata-search-console.json").read_text())
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the query and answer with the recorded metadata message."""
        asked.append(request.url.params.get_list("metadataHeaders"))
        return httpx.Response(200, json=recorded)

    headers, received = _client(intake, handler).metadata("1a1bf7e7a9bbe500")
    assert asked == [["From", "Subject", "Authentication-Results"]]
    assert headers["from"] == "Google Search Console Team <sc-noreply@google.com>"
    assert received == datetime.fromtimestamp(1794214099, UTC)


class FakeMailbox:
    """A mailbox for the sources logic: labels, sender filters, mail and the watch."""

    def __init__(self, intake: Any) -> None:
        """Start with the Google Cloud label and its hand-made filter, and no mail."""
        from intake.gmail import Filter

        self._filter = Filter
        self.labels_by_name = {"Google Cloud Error Messages": GCP_LABEL, "Aikidio": "Label_aikido"}
        self.sender_filters = [Filter("f-gcp", "alerting-noreply@google.com", (GCP_LABEL,))]
        self.mail: list[tuple[str, dict[str, str]]] = []
        self.watched: list[list[str]] = []
        self.deleted: list[str] = []
        self.refuse_filters = False

    def labels(self) -> list[Any]:
        """Every label, as the client returns them."""
        from intake.gmail import Label

        return [Label(id=value, name=name) for name, value in self.labels_by_name.items()]

    def label_id(self, name: str) -> str | None:
        """The id of a label by name."""
        return self.labels_by_name.get(name)

    def ensure_label(self, name: str) -> str:
        """Make the label when it is missing."""
        return self.labels_by_name.setdefault(name, f"Label_{len(self.labels_by_name)}")

    def filters(self) -> list[Any]:
        """The sender filters."""
        return list(self.sender_filters)

    def create_filter(self, sender: str, label_id: str) -> str:
        """Add a filter, or refuse as Gmail does without the settings scope."""
        from intake.gmail import GmailError

        if self.refuse_filters:
            raise GmailError("Request had insufficient authentication scopes.", 403)
        self.sender_filters.append(self._filter(f"f-{sender}", sender, (label_id,)))
        return f"f-{sender}"

    def delete_filter(self, filter_id: str) -> None:
        """Remove a filter by id."""
        self.deleted.append(filter_id)
        self.sender_filters = [f for f in self.sender_filters if f.id != filter_id]

    def watch(self, topic: str, label_ids: list[str]) -> tuple[int, datetime]:
        """Record the labels the watch covers and return a 7-day expiry."""
        self.watched.append(label_ids)
        return 1, datetime(2026, 11, 17, tzinfo=UTC)

    def search_first(self, query: str) -> str | None:
        """The newest mail whose sender the query does not exclude."""
        for mail_id, headers in self.mail:
            address = headers["from"].rpartition("<")[2].rstrip(">")
            if f"-from:{address}" not in query:
                return mail_id
        return None

    def latest_from(self, sender: str) -> str | None:
        """The newest mail from one sender."""
        return next((mail_id for mail_id, headers in self.mail if sender in headers["from"]), None)

    def metadata(self, mail_id: str) -> tuple[dict[str, str], datetime]:
        """The headers of one mail."""
        return dict(self.mail)[mail_id], datetime(2026, 11, 9, tzinfo=UTC)


def _context(rows: list[dict[str, Any]] | None = None) -> TriggerContext:
    """A context whose stored list is *rows*, or the shipped seed when None."""
    state = {}
    if rows is not None:
        state["mail-sources"] = StateEntry(json.dumps(rows), datetime(2026, 11, 10, tzinfo=UTC))
    return TriggerContext("alert-triage", "p", state, lambda: "t")


def _wired(intake: Any, monkeypatch: pytest.MonkeyPatch, mailbox: FakeMailbox, scopes: set[str]) -> Any:
    """`intake.sources` with Secret Manager, the mailbox and the granted scopes faked."""
    from contextlib import nullcontext

    sources = importlib.import_module("intake.sources")
    monkeypatch.setattr(sources, "SecretStore", lambda project, token: nullcontext(object()))
    monkeypatch.setattr(sources, "gmail_client", lambda secrets: nullcontext(mailbox))
    monkeypatch.setattr(sources, "stored_scopes", lambda secrets: scopes)
    return sources


SEARCH_CONSOLE = {
    "address": "sc-noreply@google.com",
    "label": "Search Console",
    "source": "search-console",
    "issue_pattern": "^(.+)$",
    "ignored_subjects": ["Monitor the Google Search traffic"],
}


def test_with_nothing_saved_the_shipped_senders_are_the_list(intake: Any) -> None:
    """Until an admin saves a list, `senders.toml` is what the intake reads."""
    sources = importlib.import_module("intake.sources")
    assert sorted(sources.stored_senders({})) == ["alerting-noreply@google.com", "hello@aikido.dev"]


def test_a_saved_list_replaces_the_shipped_senders(intake: Any) -> None:
    """The stored rows are the senders; a shipped one left out no longer counts."""
    sources = importlib.import_module("intake.sources")
    senders = sources.stored_senders(_context([SEARCH_CONSOLE]).state)
    assert list(senders) == ["sc-noreply@google.com"]
    assert senders["sc-noreply@google.com"].ref_pattern is None


def test_saving_a_new_source_makes_its_label_filter_and_watch(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The new sender gets a label and a filter; the watch covers every source's label."""
    mailbox = FakeMailbox(intake)
    sources = _wired(intake, monkeypatch, mailbox, set())
    seed = sources.stored_rows({})
    before = datetime.now(UTC)
    saved = sources.save_sources(_context(), [*seed, SEARCH_CONSOLE])
    after = datetime.now(UTC)
    assert "Search Console" in mailbox.labels_by_name
    assert any(f.sender == "sc-noreply@google.com" for f in mailbox.sender_filters)
    assert sorted(mailbox.watched[-1]) == sorted([GCP_LABEL, "Label_aikido", mailbox.labels_by_name["Search Console"]])
    stored = json.loads(saved.state["mail-sources"])
    assert [row["address"] for row in stored] == [
        "hello@aikido.dev",
        "alerting-noreply@google.com",
        "sc-noreply@google.com",
    ]
    assert before <= datetime.fromisoformat(saved.state[RENEW_AT_KEY]) <= after
    assert mailbox.deleted == []


def test_an_existing_filter_is_kept_not_doubled(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hand-made Google Cloud filter already labels its sender, so none is added."""
    mailbox = FakeMailbox(intake)
    sources = _wired(intake, monkeypatch, mailbox, set())
    sources.save_sources(_context(), sources.stored_rows({}))
    gcp = [f for f in mailbox.sender_filters if f.sender == "alerting-noreply@google.com"]
    assert [f.id for f in gcp] == ["f-gcp"]


def test_removing_a_source_deletes_its_filter_and_keeps_the_label(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Dropping Google Cloud removes the filter that labels its mail; the label stays."""
    mailbox = FakeMailbox(intake)
    sources = _wired(intake, monkeypatch, mailbox, set())
    aikido = [row for row in sources.stored_rows({}) if row["source"] == "aikido"]
    sources.save_sources(_context(), aikido)
    assert mailbox.deleted == ["f-gcp"]
    assert "Google Cloud Error Messages" in mailbox.labels_by_name
    assert mailbox.watched[-1] == ["Label_aikido"]


def test_changing_a_sources_label_moves_its_filter(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A kept sender whose label changed loses the filter for the old label and gets one for the new."""
    mailbox = FakeMailbox(intake)
    sources = _wired(intake, monkeypatch, mailbox, set())
    before = sources.stored_rows({})
    after = [{**row, "label": "Cloud Alerts"} if row["source"] == "gcp" else row for row in before]
    sources.save_sources(_context(before), after)
    gcp = [f for f in mailbox.sender_filters if f.sender == "alerting-noreply@google.com"]
    assert mailbox.deleted == ["f-gcp"]
    assert [f.add_label_ids for f in gcp] == [(mailbox.labels_by_name["Cloud Alerts"],)]


def test_a_refused_sign_in_still_lists_the_sources(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """When Google refuses the stored token the rows show unchecked with the sign-in notice, not an error."""
    from intake.gmail.consent import ConsentError

    sources = _wired(intake, monkeypatch, FakeMailbox(intake), set())

    def refused(secrets: Any) -> set[str]:
        raise ConsentError("token refresh refused: invalid_grant")

    monkeypatch.setattr(sources, "stored_scopes", refused)
    view = sources.read_sources(_context())
    assert view.needs_sign_in is True
    assert [row.values["address"] for row in view.rows] == ["hello@aikido.dev", "alerting-noreply@google.com"]
    assert {check.name: check.ok for check in view.rows[0].checks} == {"sign-in": False}
    check = view.rows[0].checks[0]
    assert check.detail == "token refresh refused: invalid_grant"
    assert check.display_detail == "Sign in again to check this source."


def test_a_save_with_a_refused_sign_in_asks_for_a_new_one(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A token Google refuses while saving is a field error the form shows, not a server error."""
    from contextlib import contextmanager

    from intake.gmail.consent import ConsentError

    sources = _wired(intake, monkeypatch, FakeMailbox(intake), set())

    @contextmanager
    def refused(secrets: Any) -> Any:
        raise ConsentError("token refresh refused: invalid_grant")
        yield

    monkeypatch.setattr(sources, "gmail_client", refused)
    with pytest.raises(SourceError, match="sign in again"):
        sources.save_sources(_context(), sources.stored_rows({}))


def test_a_filter_gmail_refuses_asks_for_a_new_sign_in(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the settings scope Gmail answers 403, and the admin is told to sign in again."""
    mailbox = FakeMailbox(intake)
    mailbox.refuse_filters = True
    sources = _wired(intake, monkeypatch, mailbox, set())
    with pytest.raises(SourceError, match="sign in again"):
        sources.save_sources(_context(), [*sources.stored_rows({}), SEARCH_CONSOLE])


@pytest.mark.parametrize(
    ("row", "field"),
    [
        ({**SEARCH_CONSOLE, "address": "Search Console <sc-noreply@google.com>"}, "address"),
        ({**SEARCH_CONSOLE, "source": "Search Console"}, "source"),
        ({**SEARCH_CONSOLE, "label": " "}, "label"),
        ({**SEARCH_CONSOLE, "issue_pattern": "^.+$"}, "issue_pattern"),
        ({**SEARCH_CONSOLE, "issue_pattern": "([a-"}, "issue_pattern"),
        ({key: value for key, value in SEARCH_CONSOLE.items() if key != "issue_pattern"}, "issue_pattern"),
    ],
)
def test_a_row_that_cannot_work_is_refused_naming_its_field(
    intake: Any, monkeypatch: pytest.MonkeyPatch, row: dict[str, Any], field: str
) -> None:
    """Nothing reaches Gmail until every row checks out."""
    mailbox = FakeMailbox(intake)
    sources = _wired(intake, monkeypatch, mailbox, set())
    with pytest.raises(SourceError) as raised:
        sources.save_sources(_context(), [row])
    assert raised.value.field == field
    assert mailbox.watched == []


def test_a_sender_listed_twice_is_refused(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two rows for one address would make one email start two runs."""
    sources = _wired(intake, monkeypatch, FakeMailbox(intake), set())
    with pytest.raises(SourceError, match="listed twice"):
        sources.save_sources(_context(), [SEARCH_CONSOLE, {**SEARCH_CONSOLE, "source": "other"}])


def test_reading_shows_each_check_and_whether_a_sign_in_is_needed(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Aikido has its label but no filter for its sender; the sign-in lacks the settings scope."""
    mailbox = FakeMailbox(intake)
    mailbox.mail = [("m1", {"from": "Aikido <hello@aikido.dev>", "subject": "New issue"})]
    sources = _wired(intake, monkeypatch, mailbox, {"https://www.googleapis.com/auth/gmail.modify"})
    view = sources.read_sources(_context())
    assert view.needs_sign_in is True
    aikido = next(row for row in view.rows if row.values["source"] == "aikido")
    assert {check.name: check.ok for check in aikido.checks} == {"label": True, "filter": False, "mail": True}
    assert next(check for check in aikido.checks if check.name == "mail").detail == "New issue"
    assert {check.name: check.display_detail for check in aikido.checks} == {
        "label": "",
        "filter": "no filter labels this sender",
        "mail": "New issue",
    }


def test_suggestions_offer_unknown_senders_that_pass_dmarc(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Search Console is offered; a known source and a sender failing DMARC are not."""
    recorded = json.loads((DATA / "message-metadata-search-console.json").read_text())
    search_console = {h["name"].lower(): h["value"] for h in recorded["payload"]["headers"]}
    mailbox = FakeMailbox(intake)
    mailbox.mail = [
        ("m-sc", search_console),
        (
            "m-gcp",
            {
                "from": "<alerting-noreply@google.com>",
                "authentication-results": "mx.google.com; dmarc=pass header.from=google.com",
            },
        ),
        (
            "m-fake",
            {
                "from": "Bank <alerts@bank.example>",
                "authentication-results": "mx.google.com; dmarc=fail header.from=bank.example",
            },
        ),
    ]
    sources = _wired(intake, monkeypatch, mailbox, set())
    found = sources._suggestions(mailbox, "in:inbox newer_than:30d category:updates", {"alerting-noreply@google.com"})
    assert [item.values for item in found] == [
        {
            "address": "sc-noreply@google.com",
            "label": "Google Search Console Team",
            "source": "google-search-console-team",
            "issue_pattern": "^(.+)$",
            "merged_is_handled": False,
        }
    ]
    assert found[0].detail.endswith("New reasons prevent pages from being indexed on site standardenvs.com")


@pytest.mark.parametrize("sender", ["A <a@a.example>", "1Password <hello@1password.example>"])
def test_a_suggested_source_name_is_one_save_accepts(intake: Any, monkeypatch: pytest.MonkeyPatch, sender: str) -> None:
    """A one-letter or digit-first display name still gives a source name, so saving the suggestion works."""
    mailbox = FakeMailbox(intake)
    domain = sender.rpartition("@")[2].rstrip(">")
    mailbox.mail = [
        ("m", {"from": sender, "authentication-results": f"mx.google.com; dmarc=pass header.from={domain}"})
    ]
    sources = _wired(intake, monkeypatch, mailbox, set())
    (found,) = sources._suggestions(mailbox, "in:inbox", set())
    sources.save_sources(_context(), [*sources.stored_rows({}), dict(found.values)])


def test_an_optional_group_that_matched_nothing_gives_no_key(intake: Any) -> None:
    """`(INCIDENT-)?` matches every subject with the group unset; that is no issue key, not a crash."""
    from intake.gmail import Message
    from intake.senders import Sender, alert_ref, issue_of

    sender = Sender("a@example.com", "a", r"(x/\d+)?", "A", issue_pattern=r"(INCIDENT-\d+)?")
    message = Message(
        "m", "t", 1, datetime(2026, 11, 10, tzinfo=UTC), [], {"subject": "Disk is full"}, "", ["https://e.test"]
    )
    assert issue_of(message, sender, None) is None
    assert alert_ref(message, sender) is None


def test_a_filter_with_another_condition_does_not_cover_the_sender(
    intake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hand-made filter for one subject labels only some of the sender's mail, so a sender-wide one is added."""
    mailbox = FakeMailbox(intake)
    mailbox.labels_by_name["Search Console"] = "Label_sc"
    mailbox.sender_filters.append(mailbox._filter("f-sc", "sc-noreply@google.com", ("Label_sc",), only_from=False))
    sources = _wired(intake, monkeypatch, mailbox, set())
    view = sources.save_sources(_context(), [*sources.stored_rows({}), SEARCH_CONSOLE]).view
    sc = [f.id for f in mailbox.sender_filters if f.sender == "sc-noreply@google.com"]
    assert sc == ["f-sc", "f-sc-noreply@google.com"]
    row = next(row for row in view.rows if row.values["address"] == "sc-noreply@google.com")
    assert {check.name: check.ok for check in row.checks}["filter"] is True


def test_removing_a_source_keeps_a_hand_made_filter_that_does_more(
    intake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Google Cloud's own filter also skips the inbox; deleting it would undo that, so it stays."""
    mailbox = FakeMailbox(intake)
    mailbox.sender_filters = [mailbox._filter("f-gcp", "alerting-noreply@google.com", (GCP_LABEL,), only_labels=False)]
    sources = _wired(intake, monkeypatch, mailbox, set())
    aikido = [row for row in sources.stored_rows({}) if row["source"] == "aikido"]
    sources.save_sources(_context(), aikido)
    assert mailbox.deleted == []


def test_metadata_keeps_gmails_own_authentication_result(intake: Any) -> None:
    """Gmail adds its verdict on top; a lower copy the sender wrote must not be the one read."""
    recorded = json.loads((DATA / "message-metadata-search-console.json").read_text())
    forged = {"name": "Authentication-Results", "value": "mx.google.com; dmarc=pass header.from=forged.test"}
    recorded["payload"]["headers"].append(forged)
    headers, _ = _client(intake, lambda request: httpx.Response(200, json=recorded)).metadata("1a1bf7e7a9bbe500")
    assert "header.from=google.com" in headers["authentication-results"]


def test_a_suggested_source_treats_a_repeat_notice_as_new(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its key is the whole subject, so a handled first notice must not silence every later one."""
    recorded = json.loads((DATA / "message-metadata-search-console.json").read_text())
    mailbox = FakeMailbox(intake)
    mailbox.mail = [("m-sc", {h["name"].lower(): h["value"] for h in recorded["payload"]["headers"]})]
    sources = _wired(intake, monkeypatch, mailbox, set())
    (found,) = sources.suggest_sources(_context())
    assert found.values["merged_is_handled"] is False


def test_a_sources_sites_are_stored_and_reach_its_sender(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sites an admin lists are the only hosts url_status may read for that source's alerts."""
    sources = _wired(intake, monkeypatch, FakeMailbox(intake), set())
    row = {**SEARCH_CONSOLE, "sites": "standardenvs.com, Docs.StandardEnvs.com"}
    saved = sources.save_sources(_context(), [*sources.stored_rows({}), row])
    stored = json.loads(saved.state["mail-sources"])[-1]
    assert stored["sites"] == ["standardenvs.com", "docs.standardenvs.com"]
    assert sources.stored_senders(_context([stored]).state)["sc-noreply@google.com"].sites == (
        "standardenvs.com",
        "docs.standardenvs.com",
    )


def test_a_site_that_is_not_a_host_is_refused(intake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A URL, a path or a bare word is not a host the tool can be limited to."""
    sources = _wired(intake, monkeypatch, FakeMailbox(intake), set())
    for site in ("https://standardenvs.com", "standardenvs.com/docs", "localhost"):
        with pytest.raises(SourceError) as raised:
            sources.save_sources(_context(), [{**SEARCH_CONSOLE, "sites": [site]}])
        assert raised.value.field == "sites"


def test_saving_sources_leaves_plugin_due_now_and_clears_slack_alert(
    intake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving stores `renew-at` as now (not the 4-day watch lead) and clears Slack notice state."""
    sources = _wired(intake, monkeypatch, FakeMailbox(intake), set())
    context = TriggerContext(
        "alert-triage",
        "p",
        {sources.SLACK_ALERTED_AT_KEY: StateEntry("2026-12-06T00:00:00+00:00", datetime(2026, 12, 6, tzinfo=UTC))},
        lambda: "t",
    )
    before = datetime.now(UTC)
    saved = sources.save_sources(context, [*sources.stored_rows({}), SEARCH_CONSOLE])
    after = datetime.now(UTC)
    due = datetime.fromisoformat(saved.state[RENEW_AT_KEY])
    assert before <= due <= after
    assert saved.state[sources.SLACK_ALERTED_AT_KEY] == ""
