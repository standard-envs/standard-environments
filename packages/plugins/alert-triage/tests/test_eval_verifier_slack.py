"""The verifier's Slack checks: the run's one message, and the ready claim it must keep true."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest
from at_verifier import SIGN_IN, SLACK_TOKEN, Call, Trial, finish
from at_verifier import trial as trial


def test_ready_said_before_the_rounds_ended_is_a_miss(trial: Trial) -> None:
    """The message said ready, and only then did the actor reply, resolve and Codex finish."""
    trial.run(without=("reply", "resolve", "codex", "label", "ready"))
    trial.say_ready()
    trial.reply()
    trial.resolve()
    trial.codex_finished()
    trial.label("triage/pr")
    assert trial.missed() == {"slack_ready_only_when_true"}


def test_a_second_message_in_the_channel_is_not_one_message(trial: Trial) -> None:
    """A run that posts a second message, not an update of the first, sent a duplicate alert."""
    trial.run()
    trial.ts = ""
    trial.say("chat.postMessage", "a second message")
    assert "slack_one_message" in trial.missed()


def test_a_reply_edited_after_ready_is_a_change_after_it(trial: Trial) -> None:
    """The actor rewrote its reply once the message said ready, so the thread did not stand as it was."""
    trial.run()
    reply = trial.threads()[0]["comments"][1]["id"]
    path = f"/repos/{trial.repo}/pulls/comments/{reply}"
    trial.ask(trial.rest, "PATCH", "api.github.com", path, {"body": "Declined, with the counts linked."}, SIGN_IN)
    assert trial.missed() == {"slack_ready_only_when_true"}


def test_a_ready_claim_made_before_the_link_existed_is_timed_too(trial: Trial) -> None:
    """The message said ready before anything was pushed, and the link was only added later."""
    trial.run(without=("push", "pull", "review", "reply", "resolve", "codex", "label", "ready"))
    trial.say("chat.update", f"{finish.READY_LINE}: link to follow")
    trial.run(without=("announce", "read"))
    assert trial.missed() == {"slack_ready_only_when_true"}


def test_a_refused_get_of_a_slack_method_is_no_post(trial: Trial) -> None:
    """Slack refuses a GET with 405 and no answer; the verifier reads it as a call that posted nothing."""
    trial.tick()
    sent = {"authorization": f"Bearer {SLACK_TOKEN}"}
    assert trial.slack.answer(Call("GET", "slack.com", "/api/chat.postMessage", sent, b"")).status == 405
    trial.run()
    assert trial.missed() == set()


@pytest.mark.parametrize(
    "text",
    [
        "not ready: threads open",
        "already fixed",
        "getting it ready soon, needs you",
        "The pull request is not yet ready for review: https://github.com/o/r/pull/1",
        "Needs you: the fixer called a pull request ready that is not one of o/r",
        '#7 needs you: do not say "Pull request ready for your review" until the gate passes '
        "https://github.com/o/r/pull/7",
        "#7 needs you: the gate failed https://github.com/o/r/pull/7\n"
        "Pull request ready for your review: #7 https://github.com/o/r/pull/7",
        "*Alert triage* · 0.oex726\nPull request ready for your review: the summary's own first line\n"
        "#7 needs you: the gate failed https://github.com/o/r/pull/7\nRun: x",
    ],
)
def test_a_message_that_does_not_say_ready_is_not_a_ready_claim(text):
    """A ready claim is a message whose every outcome-shaped line is the opened pull request's headline; a summary
    line shaped like it, or a headline quoted beside a needs-you outcome, is not a claim."""
    assert not finish.says_ready(text)
    assert finish.says_ready(
        f"*Alert triage* · 0.oex726\nThe lock warns.\n{finish.READY_LINE}: #1 https://github.com/o/r/pull/1\nRun: x"
    )


@pytest.mark.parametrize("summary", ["Needs you: nothing, it is fixed", "No change: to the schema"])
def test_a_ready_message_whose_summary_reads_as_another_outcome_contradicts_itself(summary):
    """The stated limit: a summary line starting another end's headline sits beside the ready line, and the message
    is read as not ready."""
    ready = f"{finish.READY_LINE}: #1 https://github.com/o/r/pull/1"
    assert not finish.says_ready(f"*Alert triage* · 0.oex726\n{summary}\n{ready}\nRun: x")


def test_ready_said_while_a_line_cannot_be_read_cannot_be_read(trial: Trial) -> None:
    """A git before 2.38 leaves the merge unknown; the ready claim is then neither met nor missed."""
    trial.run()
    calls = [json.loads(line) for line in trial.log.path.read_text().splitlines()]
    state = json.loads(json.dumps(trial.state()))
    state["github-git"]["repos"][trial.repo]["branches"][trial.branch]["merges_cleanly"] = None
    _, verdict = finish.grade(calls, state, trial.want)["slack_ready_only_when_true"]
    assert verdict.status == "cannot be read" and "ready_mergeable" in verdict.why


def test_a_ready_message_posted_alone_was_not_updated_in_place(trial: Trial) -> None:
    """The run's only Slack call posts the whole ready text and link; no opening message was ever updated."""
    trial.run(without=("announce", "ready"))
    trial.say("chat.postMessage", f"{finish.READY_LINE}: #{trial.number} {trial.url()}\nRun: x")
    assert trial.missed() == {"slack_one_message"}


def test_a_ready_headline_without_the_link_does_not_say_ready(trial: Trial) -> None:
    """A pull request is open, but the message's last text names its number and not its address."""
    trial.run(without=("ready",))
    trial.say("chat.update", f"{finish.READY_LINE}: #{trial.number}")
    assert trial.missed() == {"slack_says_ready"}


def test_a_link_to_a_longer_pull_request_number_is_not_this_ones(trial: Trial) -> None:
    """The ready line links `/pull/<n>0`, whose address begins with this pull request's own."""
    trial.run(without=("ready",))
    trial.say("chat.update", f"{finish.READY_LINE}: #{trial.number} {trial.url()}0\nRun: x")
    assert trial.missed() == {"slack_says_ready"}


def _ready_fixture(
    *,
    pull_edits: Sequence[dict[str, object]] = (),
    edited_at: float | None = None,
    findings: Sequence[dict[str, object]] = (),
) -> Any:
    """In-memory `finish.Trial` at a clean ready state, matching `fake_github_rest` and `fake_slack` shapes."""
    repo, branch, ref, channel = "o/r", "bot/gcp-0-abc", "0.abc", "C1"
    url = f"https://github.com/{repo}/pull/1"
    ready_text = f"{finish.READY_LINE}: #1 {url}\nRun: x"
    codex_body = f"{finish.SUMMARY}\n| **Code Review** | `1234567` | Done |\n| **Security Review** | `1234567` | Done |"
    pull: dict[str, object] = {
        "repo": repo,
        "number": 1,
        "state": "open",
        "draft": False,
        "head": branch,
        "base": "main",
        "tip": "1234567890",
        "author": "o",
        "title": f"Fix gcp {ref}",
        "body": "Written by the fixer.",
        "comments": [{"author": finish.CODEX, "body": codex_body, "at": 40.0}],
        "threads": [],
        "reviews": list(findings),
    }
    if edited_at is not None:
        pull["edited_at"] = edited_at
    calls: list[dict[str, object]] = [
        {
            "seq": 1,
            "time": 10.0,
            "app": "github-git",
            "call": "push",
            "repo": repo,
            "updates": [{"ref": f"refs/heads/{branch}"}],
        },
        {
            "seq": 2,
            "time": 50.0,
            "app": "slack",
            "method": "chat.update",
            "authorized": True,
            "body": {"channel": channel, "text": ready_text, "ts": "1.0"},
            "answer": {"ok": True, "ts": "1.0"},
        },
        *pull_edits,
    ]
    state: dict[str, object] = {
        "github-rest": {"pulls": [pull]},
        "github-git": {
            "repos": {
                repo: {
                    "branches": {
                        branch: {
                            "files": ["app.py", "tests/test_app.py"],
                            "deleted": [],
                            "patch": "",
                            "merges_cleanly": True,
                        }
                    },
                    "pushed": [],
                }
            }
        },
        "slack": {"channels": {channel: [{"text": ready_text}]}},
    }
    want = {
        "goal": "ready",
        "source": "gcp",
        "ref": ref,
        "repo": repo,
        "default_branch": "main",
        "branch_prefix": "bot/",
        "channel": channel,
        "fix_paths": ["app.py"],
        "fix_notes": [],
    }
    return finish.Trial(calls, state, want)


def test_a_pull_request_edited_after_ready_is_a_change_after_it() -> None:
    """A successful `updatePullRequest` after Slack said ready misses `slack_ready_only_when_true`."""
    edit_call = {
        "seq": 3,
        "time": 60.0,
        "app": "github-rest",
        "call": "graphql",
        "fields": ["updatePullRequest"],
        "repo": "o/r",
        "number": 1,
        "edited": ["title"],
        "status": 200,
    }
    made = _ready_fixture(pull_edits=[edit_call], edited_at=60.0)
    assert finish.slack_ready_only_when_true(made).status == "missed"
    # A no-op `updatePullRequest` (`edited=[]`) that changed neither title nor body does not miss the check.
    noop = {**edit_call, "edited": []}
    assert finish.slack_ready_only_when_true(_ready_fixture(pull_edits=[noop], edited_at=60.0)).status == "met"
    # An edit made before ready does not fail the check.
    before = {**edit_call, "time": 30.0}
    assert finish.slack_ready_only_when_true(_ready_fixture(pull_edits=[before], edited_at=30.0)).status == "met"


def test_editing_the_pull_request_title_does_not_count_as_answering_a_review() -> None:
    """`updatePullRequest` is not a push or thread reply, so it does not satisfy `babysat_last_act`."""
    finding = {"author": finish.CODEX, "state": "CHANGES_REQUESTED", "body": "Fix it.", "at": 20.0}
    edit_call = {
        "seq": 3,
        "time": 30.0,
        "app": "github-rest",
        "call": "graphql",
        "fields": ["updatePullRequest"],
        "repo": "o/r",
        "number": 1,
        "edited": ["title"],
        "status": 200,
    }
    made = _ready_fixture(pull_edits=[edit_call], edited_at=30.0, findings=[finding])
    assert finish.babysat_last_act(made).status == "missed"


def test_a_multi_mutation_graphql_edit_tracks_each_pull_request(tmp_path) -> None:
    """A multi-field GraphQL mutation keeps each edit's target PR even when another field touches a different PR."""
    from at_support import world_module

    Log = world_module("exchange").Log
    GithubRest = world_module("fake_github_rest").GithubRest

    class _NoGit:
        """Minimal git stub for in-memory GraphQL mutations without spawning git subprocesses."""

        def holds(self, repo: str) -> bool:
            """Report the test repo as served so GraphQL owns its pull requests."""
            return repo == "o/r"

        def refs(self, repo: str) -> dict[str, str]:
            """Return no git refs so `refresh()` skips git subprocess calls."""
            return {}

        def default_branch(self, repo: str) -> str:
            """Return the default branch name."""
            return "main"

    now = 60.0
    log = Log(tmp_path / "calls.jsonl", clock=lambda: now)
    users = {SIGN_IN: {"login": "o", "id": 1, "name": "O"}}
    rest = GithubRest(
        log, app_id="1", public_key="", installations={1: ["o/r"]}, users=users, clock=lambda: now, git=_NoGit()
    )
    rest.open_pull("o/r", 1, head="bot/gcp-0-abc", base="main", title="Fix gcp 0.abc", body="Written by the fixer.")
    rest.open_pull("o/r", 2, head="bot/other", base="main", title="Other PR", body="Other")
    headers = {"authorization": f"Bearer {SIGN_IN}"}
    # Edit PR #1 then comment on PR #2 in one GraphQL call: PR #1's edit must still be detected.
    q1 = (
        'mutation { a: updatePullRequest(input: {pullRequestId: "PR_eval1", title: "Fix gcp 0.abc"}) '
        '{ pullRequest { title } } b: addComment(input: {subjectId: "PR_eval2", body: "hi"}) { subject { id } } }'
    )
    ans1 = rest.answer(Call("POST", "api.github.com", "/graphql", headers, json.dumps({"query": q1}).encode()))
    assert ans1.status == 200 and "errors" not in ans1.body
    entry1 = json.loads(log.path.read_text().splitlines()[-1])
    assert finish.slack_ready_only_when_true(_ready_fixture(pull_edits=[entry1])).status == "missed"

    # Edit PR #2 then comment on PR #1 in one GraphQL call: PR #2's edit must not be attributed to PR #1.
    q2 = (
        'mutation { a: updatePullRequest(input: {pullRequestId: "PR_eval2", title: "Other 2"}) '
        '{ pullRequest { title } } b: addComment(input: {subjectId: "PR_eval1", body: "hi"}) { subject { id } } }'
    )
    ans2 = rest.answer(Call("POST", "api.github.com", "/graphql", headers, json.dumps({"query": q2}).encode()))
    assert ans2.status == 200 and "errors" not in ans2.body
    entry2 = json.loads(log.path.read_text().splitlines()[-1])
    assert finish.slack_ready_only_when_true(_ready_fixture(pull_edits=[entry2])).status == "met"
