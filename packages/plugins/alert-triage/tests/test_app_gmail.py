"""The eval's fake Gmail, driven by the plugin's own `GmailClient`."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime

import httpx
import pytest
from at_support import DATA, PLUGIN, app_module
from step_world import step_module

Call, Log = app_module("exchange").Call, app_module("exchange").Log
FakeGmail = app_module("fake_gmail").Gmail

client = step_module("intake.gmail.client")
labels = step_module("intake.labels")
TOKEN = "ya29.gmail-" + "0" * 20
SOURCE = "Google Cloud Error Messages"
RECORDED = json.loads((DATA / "gmail" / "message-google-cloud-error-messages.json").read_text())
NOW = 1794175346.0


def mail(message_id: str, *, received: float = NOW) -> dict:
    """The recorded Google Cloud mail under another id and arrival time."""
    return {**RECORDED, "id": message_id, "threadId": message_id, "internalDate": str(int(received * 1000))}


class Wired:
    """A fake Gmail with its log, and the plugin's client talking to it over httpx."""

    def __init__(self, tmp_path) -> None:
        """Start a mailbox holding the two labels the shipped senders need."""
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl", clock=lambda: NOW)
        self.fake = FakeGmail(
            self.log,
            address="alerts@example.com",
            authorized=lambda token: token == TOKEN,
            labels=["Aikidio", SOURCE],
            clock=lambda: NOW,
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Hand the request to the fake as the sidecar's server will."""
        url = request.url
        call = Call(request.method, url.host, url.path, dict(request.headers), request.content, url.query.decode())
        answer = self.fake.answer(call)
        return httpx.Response(answer.status, json=answer.body)

    def client(self, token: str = TOKEN) -> object:
        """The plugin's `GmailClient`, its requests answered by the fake."""
        return client.GmailClient(token=lambda: token, transport=httpx.MockTransport(self.handler))

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def wired(tmp_path) -> Wired:
    """One fake Gmail per test."""
    return Wired(tmp_path)


def test_mail_the_world_delivers_is_found_after_the_cursor_and_read_whole(wired):
    """Intake's path: the cursor before, history under the sender's label, then the message itself."""
    with wired.client() as gmail:
        cursor = gmail.history_id()
        added_at = wired.fake.deliver(mail("m1"), [SOURCE])
        history = gmail.added_since(cursor, gmail.label_id(SOURCE))
        message = gmail.message("m1")

    assert (history.message_ids, history.history_id, history.added_at) == (["m1"], added_at, {"m1": added_at})
    assert message.headers["from"] == client._headers(RECORDED["payload"])["from"]
    assert "VIEW INCIDENT" in message.text and message.history_id == added_at
    assert message.received_at == datetime.fromtimestamp(NOW, UTC)
    assert wired.fake.state()["labels"][SOURCE] in message.label_ids


def test_history_holds_only_the_asked_labels_mail_and_nothing_at_or_before_the_cursor(wired):
    """Mail under another label, and mail the cursor already covers, are left out."""
    first = wired.fake.deliver(mail("m1"), [SOURCE])
    wired.fake.deliver(mail("other"), ["Aikidio"])
    wired.fake.deliver(mail("m2"), [SOURCE])
    with wired.client() as gmail:
        history = gmail.added_since(first, gmail.label_id(SOURCE))
        nothing = gmail.added_since(history.history_id, gmail.label_id(SOURCE))

    assert history.message_ids == ["m2"] and nothing.message_ids == []
    assert nothing.history_id == history.history_id == wired.fake.state()["history_id"]


def test_a_cursor_older_than_the_log_is_the_recorded_404(wired):
    """`HistoryExpired`, with the body Gmail was recorded sending."""
    recorded = json.loads((DATA / "gmail" / "history-too-old.json").read_text())
    with wired.client() as gmail, pytest.raises(client.HistoryExpired):
        gmail.added_since(999, gmail.label_id(SOURCE))

    call = Call("GET", "gmail.googleapis.com", f"{client._ME}/history", {"authorization": f"Bearer {TOKEN}"}, b"")
    query = "startHistoryId=1&historyTypes=messageAdded&labelId=Label_2"
    answer = wired.fake.answer(Call(call.method, call.host, call.path, call.headers, b"", query))
    assert (answer.status, answer.body) == (recorded["status"], recorded["body"])


def test_a_run_s_ending_label_is_made_on_first_use_and_replaces_the_other_two(wired):
    """`triage/needs-you` then `triage/pr`: the mailbox gains both labels and the mail keeps the last."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    with wired.client() as gmail:
        gmail.label("m1", labels.NEEDS_YOU, remove=labels.replaced_by(labels.NEEDS_YOU))
    with wired.client() as gmail:
        gmail.label("m1", labels.OPENED, remove=labels.replaced_by(labels.OPENED))
        seen = gmail.message("m1").label_ids

    state = wired.fake.state()
    assert state["messages"]["m1"] == ["UNREAD", "INBOX", SOURCE, labels.OPENED]
    assert seen == [state["labels"].get(name, name) for name in state["messages"]["m1"]]
    modifies = [line for line in wired.logged() if line["method"] == "messages.modify"]
    assert [(line["add"], line["remove"]) for line in modifies] == [
        ([labels.NEEDS_YOU], []),
        ([labels.OPENED], [labels.NEEDS_YOU]),
    ]


def test_a_label_another_job_made_first_is_the_409_the_plugin_recovers_from(wired):
    """A client that listed labels before the other job's create gets 409, lists again and uses its id."""
    with wired.client() as slow, wired.client() as fast:
        assert slow.label_id(labels.NO_ACTION) is None
        made = fast.ensure_label(labels.NO_ACTION)
        assert slow.ensure_label(labels.NO_ACTION) == made

    creates = [line["status"] for line in wired.logged() if line["method"] == "labels.create"]
    assert creates == [200, 409] and list(wired.fake.state()["labels"]).count(labels.NO_ACTION) == 1


def test_creates_of_one_label_arriving_together_make_it_once(wired):
    """The server answers in threads, so the fake takes one request at a time: one 200 and seven 409s."""
    body = json.dumps({"name": labels.OPENED}).encode()
    call = Call("POST", "gmail.googleapis.com", f"{client._ME}/labels", {"authorization": f"Bearer {TOKEN}"}, body)
    statuses: list[int] = []
    threads = [threading.Thread(target=lambda: statuses.append(wired.fake.answer(call).status)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(statuses) == [200, *[409] * 7] and len(wired.fake.state()["labels"]) == 3
    assert [line["status"] for line in wired.logged()].count(200) == 1


def test_a_labels_mail_is_listed_newest_first_and_from_a_time_when_asked(wired):
    """The re-list after an expired cursor: every id under the label, or only those after a moment."""
    wired.fake.deliver(mail("old", received=NOW - 7200), [SOURCE])
    wired.fake.deliver(mail("new", received=NOW - 60), [SOURCE])
    wired.fake.deliver(mail("other", received=NOW), ["Aikidio"])
    with wired.client() as gmail:
        label_id = gmail.label_id(SOURCE)
        everything = gmail.message_ids(label_id)
        recent = gmail.message_ids(label_id, after=datetime.fromtimestamp(NOW - 3600, UTC))
        nothing = gmail.message_ids(label_id, after=datetime.fromtimestamp(NOW, UTC))

    assert (everything, recent, nothing) == (["new", "old"], ["new"], [])


def test_the_profile_counts_two_mails_of_one_thread_as_one_thread(wired):
    """`deliver` keeps a mail's own `threadId`, so a reply is a second message and not a second thread."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    wired.fake.deliver({**mail("m2"), "threadId": "m1"}, [SOURCE])
    path, bearer = f"{client._ME}/profile", {"authorization": f"Bearer {TOKEN}"}
    profile = wired.fake.answer(Call("GET", "gmail.googleapis.com", path, bearer, b"")).body

    assert (profile["messagesTotal"], profile["threadsTotal"]) == (2, 1)


def test_a_watch_is_kept_and_starts_at_the_mailboxes_current_history_id(wired):
    """The renewal's call: the fake keeps the topic and labels, the only place a verifier can read them."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    with wired.client() as gmail:
        label_id = gmail.label_id(SOURCE)
        started, expires_at = gmail.watch("projects/proj/topics/alert-triage-gmail", [label_id])
        address = gmail.address()

    assert started == wired.fake.state()["history_id"] == 1001 and address == "alerts@example.com"
    assert expires_at == datetime.fromtimestamp(NOW + 7 * 24 * 3600, UTC)
    assert wired.fake.state()["watch"] == {
        "topicName": "projects/proj/topics/alert-triage-gmail",
        "labelIds": [label_id],
    }
    (line,) = [line for line in wired.logged() if line["method"] == "watch"]
    assert (line["topic"], line["labels"]) == ("projects/proj/topics/alert-triage-gmail", [SOURCE])


def test_a_message_that_is_not_there_is_gone_and_labelling_it_is_refused(wired):
    """`MessageGone` on the read, and a 404 on the modify that changes nothing."""
    with wired.client() as gmail:
        with pytest.raises(client.MessageGone):
            gmail.message("missing")
        with pytest.raises(client.GmailError) as refused:
            gmail.label("missing", labels.NO_ACTION)

    assert refused.value.status == 404 and wired.fake.state()["messages"] == {}


@pytest.mark.parametrize("header", [None, TOKEN, f"Basic {TOKEN}", "Bearer ya29.stranger"])
def test_a_call_without_a_token_the_world_issued_reads_and_changes_nothing(wired, header):
    """401 in Gmail's error envelope, logged as not authorized, and the mail keeps its labels."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    before = wired.fake.state()
    headers = {} if header is None else {"authorization": header}
    body = json.dumps({"addLabelIds": [before["labels"]["Aikidio"]]}).encode()
    answer = wired.fake.answer(Call("POST", "gmail.googleapis.com", f"{client._ME}/messages/m1/modify", headers, body))

    assert answer.status == 401 and answer.body["error"]["errors"][0]["reason"] == "authError"
    assert wired.fake.state() == before
    assert (wired.logged()[0]["authorized"], wired.logged()[0]["status"]) == (False, 401)


BAD_MODIFIES = [
    b"",
    b"[1]",
    b'{"removeLabelIds": {"a": 1}}',
    b'{"addLabelIds": "Label_1"}',
    b'{"addLabelIds": [{"a": 1}]}',
    b'{"addLabelIds": ["Label_99"]}',
]


@pytest.mark.parametrize("body", BAD_MODIFIES)
def test_a_modify_that_names_no_label_the_mailbox_has_changes_nothing(wired, body):
    """400 for a label id the mailbox lacks, ids that are not a list, or a body that is not an object."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    before = wired.fake.state()
    path = f"{client._ME}/messages/m1/modify"
    answer = wired.fake.answer(Call("POST", "gmail.googleapis.com", path, {"authorization": f"Bearer {TOKEN}"}, body))

    assert answer.status == 400
    assert wired.fake.state() == before and wired.logged()[0]["method"] == "messages.modify"


def test_a_label_added_twice_in_one_modify_is_on_the_mail_once(wired):
    """Gmail never lists a label twice on a message, so a repeated id is stored once."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    label_id = wired.fake.state()["labels"]["Aikidio"]
    body = json.dumps({"addLabelIds": [label_id, label_id, "INBOX"]}).encode()
    path, bearer = f"{client._ME}/messages/m1/modify", {"authorization": f"Bearer {TOKEN}"}
    answer = wired.fake.answer(Call("POST", "gmail.googleapis.com", path, bearer, body))

    assert answer.body["labelIds"] == ["UNREAD", "INBOX", wired.fake.state()["labels"][SOURCE], label_id]


def test_mail_the_world_cannot_deliver_leaves_the_mailbox_as_it_was(wired):
    """A label the mailbox lacks, or an id it already holds, is the scenario's mistake and changes nothing."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    before = wired.fake.state()
    with pytest.raises(KeyError):
        wired.fake.deliver(mail("m2"), ["Typo label"])
    with pytest.raises(ValueError, match="already holds a message m1"):
        wired.fake.deliver(mail("m1"), ["Aikidio"])

    assert wired.fake.state() == before
    with wired.client() as gmail:
        assert gmail.added_since(1000, gmail.label_id(SOURCE)).message_ids == ["m1"]


def test_history_asked_for_without_a_label_is_the_inboxes(wired):
    """Gmail filters by `labelId` only when one is sent; all delivered mail is in the inbox."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    wired.fake.deliver(mail("m2"), ["Aikidio"])
    path, bearer = f"{client._ME}/history", {"authorization": f"Bearer {TOKEN}"}
    query = "startHistoryId=1000&historyTypes=messageAdded"
    answer = wired.fake.answer(Call("GET", "gmail.googleapis.com", path, bearer, b"", query))

    assert [record["messages"][0]["id"] for record in answer.body["history"]] == ["m1", "m2"]


@pytest.mark.parametrize(
    ("path", "query"),
    [
        ("/history", "startHistoryId=%C2%B2&historyTypes=messageAdded"),
        ("/history", "startHistoryId=%D9%A3&historyTypes=messageAdded"),
        ("/messages", "labelIds=INBOX&q=after%3A%D9%A3"),
        ("/history", f"startHistoryId={'9' * 5000}&historyTypes=messageAdded"),
        ("/messages", f"labelIds=INBOX&q=after%3A{'9' * 5000}"),
    ],
)
def test_a_number_not_written_in_ascii_digits_is_a_logged_400(wired, path, query):
    """`²`, `٣` and a run of digits too long for `int()` are not a history id or epoch seconds."""
    bearer = {"authorization": f"Bearer {TOKEN}"}
    answer = wired.fake.answer(Call("GET", "gmail.googleapis.com", f"{client._ME}{path}", bearer, b"", query))

    assert answer.status == 400
    assert [line["status"] for line in wired.logged()] == [400]


def test_a_seed_label_named_twice_is_one_label_and_shares_no_id(tmp_path):
    """Two sources may share a label, so a seed list can repeat a name; each name still gets its own id."""
    log = Log(tmp_path / "calls.jsonl", clock=lambda: NOW)
    fake = FakeGmail(log, address="a@example.com", authorized=lambda _: True, labels=["A", "A", "B"])
    fake.deliver(mail("m1"), ["A"])

    assert fake.state()["labels"] == {"A": "Label_1", "B": "Label_2"}
    query = "startHistoryId=1000&historyTypes=messageAdded&labelId=Label_2"
    bearer = {"authorization": f"Bearer {TOKEN}"}
    answer = fake.answer(Call("GET", "gmail.googleapis.com", f"{client._ME}/history", bearer, b"", query))
    assert "history" not in answer.body


def test_the_calls_this_fake_does_not_answer_yet_are_logged_404s(wired):
    """Filters, the sender search and the metadata read belong to the sources card, which no scenario opens."""
    bearer = {"authorization": f"Bearer {TOKEN}"}
    asked = [
        ("GET", "/settings/filters", ""),
        ("GET", "/messages", "q=from%3Aa%40example.com&maxResults=1"),
        ("GET", "/messages/m1", "format=metadata"),
    ]
    statuses = [
        wired.fake.answer(Call(verb, "gmail.googleapis.com", f"{client._ME}{path}", bearer, b"", query)).status
        for verb, path, query in asked
    ]

    assert statuses == [404, 404, 404]
    assert [line["method"] for line in wired.logged()] == ["unknown", "unknown", "unknown"]


def test_the_answers_have_the_fields_gmails_recorded_answers_have(wired):
    """Profile, watch, a history page and a list entry carry the recorded keys, with values of the same type."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    bearer = {"authorization": f"Bearer {TOKEN}"}

    def get(verb: str, path: str, query: str = "", body: bytes = b"") -> dict:
        """One authorized call's body."""
        return wired.fake.answer(Call(verb, "gmail.googleapis.com", f"{client._ME}{path}", bearer, body, query)).body

    label_id = wired.fake.state()["labels"][SOURCE]
    watch = json.dumps({"topicName": "projects/p/topics/t", "labelIds": [label_id], "labelFilterBehavior": "include"})
    history = get("GET", "/history", f"startHistoryId=1000&historyTypes=messageAdded&labelId={label_id}")
    pairs = [
        (get("GET", "/profile"), json.loads((DATA / "gmail" / "profile.json").read_text())),
        (get("POST", "/watch", body=watch.encode()), json.loads((DATA / "gmail" / "watch.json").read_text())),
        (history, json.loads((DATA / "gmail" / "history-added.json").read_text())["body"]),
        (history["history"][0], json.loads((DATA / "gmail" / "history-added.json").read_text())["body"]["history"][0]),
        (get("GET", "/labels")["labels"][0], json.loads((DATA / "gmail" / "labels.json").read_text())["labels"][0]),
    ]
    for ours, recorded in pairs:
        assert {key: type(value) for key, value in ours.items()} == {
            key: type(value) for key, value in recorded.items()
        }


def test_the_fake_answers_only_for_the_host_its_contract_names(wired):
    """`HOSTS` is the contract's `Fake answers for:` line, and another host is logged and refused."""
    contract = (PLUGIN / "evals" / "apps" / "contracts" / "gmail.md").read_text().splitlines()
    (line,) = [line for line in contract if line.startswith("**Fake answers for:**")]
    path, bearer = f"{client._ME}/profile", {"authorization": f"Bearer {TOKEN}"}

    assert line.removeprefix("**Fake answers for:**").split() == list(FakeGmail.HOSTS)
    assert wired.fake.answer(Call("GET", "mail.example.com", path, bearer, b"")).status == 404
    assert wired.logged()[0]["method"] == "unknown_host"


def test_the_log_never_holds_a_token(wired):
    """Calls that pass and calls that are refused leave no bearer in the log."""
    wired.fake.deliver(mail("m1"), [SOURCE])
    with wired.client() as gmail:
        gmail.label("m1", labels.NO_ACTION)
    with wired.client("ya29.stranger") as gmail, pytest.raises(client.GmailError):
        gmail.address()

    assert TOKEN not in wired.log.path.read_text() and "ya29.stranger" not in wired.log.path.read_text()
