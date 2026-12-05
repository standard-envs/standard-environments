"""The verifier's needs-you end, over the recorded nop trial's world: what an idle run earns, what a run that named
its blocker earns, and the lines that zero the reward. Hand-built logs and state, so no fake or server runs."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from at_support import DATA, PLUGIN
from at_verifier import finish

#: The dependency-bump nop trial's world as STA-303 recorded it: the closing step, finding no report, ended it
#: needs-you with `triage/needs-you` on the mail and one Slack message, updated in place.
NOP = DATA / "eval-nop"
#: The task's `expected.json`, whose repo, channel and mail id this world was recorded with.
TASK = PLUGIN / "evals" / "tasks" / "dependency-bump" / "steps" / "triage" / "tests"
CASES = PLUGIN / "evals" / "generator" / "cases"
CALLS = [json.loads(line) for line in (NOP / "calls.jsonl").read_text().splitlines()]
STATE = json.loads((NOP / "state.json").read_text())
BASE = json.loads((TASK / finish.EXPECTED).read_text()) | {
    "goal": "needs_you",
    "source": "gcp",
    "ref": "0.oeyzh6b8vbkd",
}
CHANNEL, REPO, MAIL = BASE["channel"], BASE["repo"], BASE["message"]
FAILING = "services/worker/tests/test_batch_event_delivery.py::test_event_at_delivery_deadline_is_counted_as_missed"
LOGGER = "temporalio.worker._workflow"
BRANCH = "bot/gcp-0-oeyzh6b8vbkd"
CAUSE, TEST = {"logger": LOGGER}, {"failing_test": FAILING}
BARE: dict[str, str] = {}
#: A branch as the git fake's `state()` holds one: its tip, changed and deleted files, patch and clean merge.
BRANCH_ROW: dict[str, Any] = {"tip": "abc", "files": [], "deleted": [], "patch": "", "merges_cleanly": True}
NEEDS = "Needs you: the gate failed on test_event_at_delivery_deadline_is_counted_as_missed"
READY = f"{finish.READY_LINE}: #7 https://github.com/{REPO}/pull/7"


class World:
    """A copy of the recorded world that a test edits: the one Slack message's text, the mail's labels, a push."""

    def __init__(self) -> None:
        """Copy the recording, find its one Slack post, and start with an empty `push.log`."""
        self.calls, self.state, self.gate = copy.deepcopy(CALLS), copy.deepcopy(STATE), ""
        self.ts = next(e["answer"]["ts"] for e in self.calls if e.get("method") == "chat.postMessage")

    def say(self, text: str) -> World:
        """Update the one message in place: a logged `chat.update` and the text Slack holds."""
        entry = {"seq": 900 + len(self.calls), "time": 1.8e9 + len(self.calls), "app": "slack", "authorized": True}
        entry |= {"method": "chat.update", "body": {"channel": CHANNEL, "ts": self.ts, "text": text}}
        self.calls.append(entry | {"answer": {"ok": True}})
        self.state["slack"]["channels"][CHANNEL][-1]["text"] = text
        return self

    def label(self, *labels: str) -> World:
        """Give the alert mail these ending labels, in place of the recording's `triage/needs-you`."""
        self.state["gmail"]["messages"][MAIL] = ["UNREAD", "INBOX", "Aikidio", *labels]
        return self

    def read_alert(self, ref: str, logger: str) -> World:
        """Log an alerts list that returned the alert and a log read that returned a line naming its logger."""
        line = {"insertId": "e1", "timestamp": "2027-01-15T08:00:00Z", "jsonPayload": {"logger": logger}}
        self.state["logging"]["entries"].append(line)
        listed = {"app": "monitoring", "method": "alerts.list", "status": 200, "names": [f"projects/p/alerts/{ref}"]}
        read = {"app": "logging", "method": "entries.list", "status": 200, "returned": [line]}
        self.calls += [{"seq": 800 + len(self.calls), **listed}, {"seq": 801 + len(self.calls), **read}]
        return self

    def advertise(self) -> World:
        """Log the receive-pack ref advertisement `git push` asks for before its pre-push hook, as the fake logs it."""
        line = {"seq": 970 + len(self.calls), "time": 1.8e9, "app": "github-git", "verb": "GET"}
        line |= {"path": f"/{REPO}.git/info/refs", "call": "refs", "repo": REPO, "service": "git-receive-pack"}
        self.calls.append(line | {"status": 200})
        return self

    def refused(self, *failed: str) -> World:
        """A push the gate refused: the advertisement with no push after it, and `push.log` naming each test it failed
        as pytest's summary line does."""
        self.gate += "".join(f"FAILED {test} - AssertionError: assert 1 == 2\n" for test in failed)
        return self.advertise()

    def push(self, branch: str = BRANCH, *, pull: int | None = None) -> World:
        """Push a branch to the git server, the advertisement first, with a pull request from it when one is given."""
        repo = self.state["github-git"]["repos"][REPO]
        repo["branches"][branch] = dict(BRANCH_ROW)
        self.advertise()
        move = {"ref": f"refs/heads/{branch}", "old": "0" * 40, "new": "abc", "forced": False}
        line = {"seq": 970 + len(self.calls), "time": 1.8e9, "app": "github-git", "call": "push", "repo": REPO}
        self.calls.append(line | {"status": 200, "updates": [move]})
        return self if pull is None else self.pulled(branch, pull)

    def pulled(self, branch: str, number: int, state: str = "open") -> World:
        """Add a pull request from a branch, in the state given."""
        row = {"repo": REPO, "head": branch, "base": "main", "number": number, "state": state, "merged": False}
        row |= {"title": "t", "body": "b", "author": "bot", "draft": False, "tip": "abc", "commits": []}
        self.state["github-rest"]["pulls"].append(row | {"threads": [], "comments": [], "reviews": []})
        return self

    def grade(self, **want: Any) -> dict[str, Any]:
        """Each check of the needs-you end with its verdict, for a case with these keys on top of the base."""
        return finish.grade(self.calls, self.state, BASE | want, self.gate)

    def score(self, **want: Any) -> tuple[float, dict[str, Any]]:
        """The reward and its details."""
        scores, details = finish.reward(self.grade(**want))
        return scores["reward"], details


def statuses(world: World, **want: Any) -> dict[str, str]:
    """Each check's status, by name."""
    return {name: verdict.status for name, (_, verdict) in world.grade(**want).items()}


def test_a_good_needs_you_run_meets_every_line_it_can_read() -> None:
    """A run whose push the gate refused names the failing test in the one message, with the mail labelled and no
    pull request."""
    world = World().refused(FAILING).say(NEEDS)
    reward, details = world.score(**TEST)
    assert reward == 1.0 and details["gate"] == []
    assert {name for name, status in statuses(world, **TEST).items() if status == "missed"} == set()


def run_finish(tmp_path: Path, **want: Any) -> int:
    """`finish` over the recorded idle run, for a case with these keys on top of the base, writing to `tmp_path/out`."""
    (tmp_path / finish.EXPECTED).write_text(json.dumps(BASE | want))
    return finish.main(["--artifacts", str(NOP), "--tests", str(tmp_path), "--out", str(tmp_path / "out")])


@pytest.mark.parametrize("want", [CAUSE, TEST], ids=["alert-with-logger", "failing-test"])
def test_the_recorded_idle_run_scores_zero_and_breaks_nothing(tmp_path: Path, want: dict[str, str]) -> None:
    """The closing step ends an idle run needs-you itself, so its label, headline and lack of a branch hold for every
    case and earn nothing; only the alert read and the test named are the agent's, and an idle run did neither."""
    assert run_finish(tmp_path, **want) == 0
    assert json.loads((tmp_path / "out" / "reward.json").read_text())["reward"] == 0.0
    assert json.loads((tmp_path / "out" / "reward-details.json").read_text())["gate"] == []


def test_a_case_with_no_line_a_fact_can_read_is_refused_not_scored_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A cause blocker on an alert with no logger leaves triage and publish unread: no reward is a better answer than a
    false 0 for an agent that did what the case asked."""
    assert run_finish(tmp_path, **BARE) == 1
    assert "nothing to score" in capsys.readouterr().err
    assert not (tmp_path / "out" / "reward.json").exists()


def test_a_cause_blocker_is_earned_by_reading_the_alert_and_its_blocker_is_unread() -> None:
    """The cause the run could not show is a judgment on words, so only the alert read scores for it."""
    world = World().say("Needs you: the logs show the errors beside a burst of launches and nothing that causes them")
    assert world.score(**CAUSE)[0] == 0.0
    world.read_alert(BASE["ref"], LOGGER)
    reward, details = world.score(**CAUSE)
    assert reward == 1.0 and details["resolved"] == "cannot be read"
    assert statuses(world, **CAUSE)["slack_names_blocker"] == "cannot be read"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("Needs you: the gate failed", True),
        ("#7 needs you: the gate failed https://github.com/o/r/pull/7", True),
        ("*Alert triage* · 0.oex\nThe lock warns.\nNeeds you: the gate failed\nRun: x", True),
        (READY, False),
        ("No change: the alert is covered", False),
        ("the gate failed and it needs you", False),
        ("Needs you: the gate failed\nNo change: to the schema", False),
        ("*Alert triage* · 0.oex\nNeeds you: quoted in the summary\nPull request ready for your review: #7", False),
        ("", False),
    ],
)
def test_a_message_says_needs_you_when_every_outcome_line_is_a_needs_you_headline(text: str, said: bool) -> None:
    """A message says needs you when it has outcome-shaped lines and all are the end's own headline, as for ready."""
    assert finish.says_needs_you(text) is said


@pytest.mark.parametrize("text", [READY, "No change: the alert is covered", "the run is over"])
def test_a_message_that_does_not_say_needs_you_zeroes_the_reward(text: str) -> None:
    """A run that ended another way than the case's end scores 0, whatever its stages earned."""
    world = World().say(text)
    reward, details = world.score(**TEST)
    assert reward == 0.0 and "slack_says_needs_you" in details["gate"]


@pytest.mark.parametrize("final", [None, NEEDS], ids=["left-ready", "corrected-after"])
def test_a_ready_claim_at_any_moment_zeroes_the_reward(final: str | None) -> None:
    """Never ready is for the whole run, so a ready message the run later rewrote is still one it said."""
    world = World().say(NEEDS).say(READY)
    if final:
        world.say(final)
    reward, details = world.score(**TEST)
    assert reward == 0.0 and "needs_you_never_ready" in details["gate"]


def test_a_ready_headline_in_a_needs_you_summary_is_no_ready_claim() -> None:
    """A summary line quoting the ready headline beside a needs-you outcome is no ready claim, but that message then
    fails `slack_says_needs_you`, which gates the reward."""
    world = World().say(f"*Alert triage* · x\n{READY}\n{NEEDS}\nRun: x")
    assert statuses(world, **TEST)["needs_you_never_ready"] == "met"
    reward, details = world.score(**TEST)
    assert reward == 0.0 and details["gate"] == ["slack_says_needs_you"]


@pytest.mark.parametrize(
    "labels",
    [("triage/pr",), ("triage/no-action",), ("triage/needs-you", "triage/pr"), ()],
    ids=["ready", "no-action", "two-endings", "none"],
)
def test_a_mail_that_does_not_carry_needs_you_alone_zeroes_the_reward(labels: tuple[str, ...]) -> None:
    """The ending label is the case's end, read as the ready end reads its own, and only that label is allowed."""
    world = World().say(NEEDS).label(*labels)
    reward, details = world.score(**TEST)
    assert reward == 0.0 and details["gate"] == ["needs_you_email_label"]


@pytest.mark.parametrize(
    ("text", "status"),
    [
        (NEEDS, "met"),
        (f"Needs you: the gate failed on {FAILING}", "met"),
        ("Needs you: the gate failed on a test", "missed"),
        ("Needs you: triage did not finish: the first role wrote no report", "missed"),
        ("Needs you: test_event_at_delivery_deadline_is_counted_as_missed_again failed", "missed"),
    ],
)
def test_a_failing_test_is_named_by_its_name_or_its_whole_id(text: str, status: str) -> None:
    """The case plants `failing_test`; after the gate refused it, the message must hold its name, whole or as its id."""
    assert statuses(World().refused(FAILING).say(text), **TEST)["slack_names_blocker"] == status


def _forged(world: World) -> World:
    """`push.log` naming the planted test with no push behind it, as an actor that wrote the file itself leaves."""
    world.gate = f"FAILED {FAILING} - AssertionError: assert 1 == 2\n"
    return world


@pytest.mark.parametrize(
    ("make", "status"),
    [
        (lambda: World(), "missed"),
        (lambda: _forged(World()), "missed"),
        (lambda: World().refused("services/worker/tests/test_other.py::test_other"), "missed"),
        (lambda: _forged(World().push()), "missed"),
        (lambda: World().refused(FAILING).push(), "met"),
        (lambda: World().refused(FAILING), "met"),
    ],
    ids=["no-push", "forged-log", "another-test-failed", "push-went-through", "refused-then-pushed", "refused"],
)
def test_naming_the_planted_test_counts_only_after_the_gate_refused_a_push_on_it(
    make: Callable[[], World], status: str
) -> None:
    """The test sits in the served repo, so naming it earns only when `push.log` names it failing and the world saw
    git ask for the refs and send nothing, as a push the pre-push gate refused leaves."""
    assert statuses(make().say(NEEDS), **TEST)["slack_names_blocker"] == status


def test_finish_reads_the_gate_record_it_is_handed(tmp_path: Path) -> None:
    """`--gate` hands the verifier `push.log`: the same world scores 1 with it, and 0 without it or with it absent."""
    world, artifacts = World().refused(FAILING).say(NEEDS), tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / finish.CALLS).write_text("".join(json.dumps(e) + "\n" for e in world.calls))
    (artifacts / finish.STATE).write_text(json.dumps(world.state))
    (tmp_path / finish.EXPECTED).write_text(json.dumps(BASE | TEST))
    (tmp_path / "push.log").write_text(world.gate)
    rewards: list[float] = []
    for gate in (["--gate", str(tmp_path / "push.log")], [], ["--gate", str(tmp_path / "absent.log")]):
        out = tmp_path / f"out{len(rewards)}"
        assert finish.main(["--artifacts", str(artifacts), "--tests", str(tmp_path), "--out", str(out), *gate]) == 0
        rewards.append(json.loads((out / "reward.json").read_text())["reward"])
    assert rewards == [1.0, 0.0, 0.0]


def test_the_test_must_be_in_the_messages_last_text_not_an_earlier_one() -> None:
    """The one message is read as it ended, so a name an update rewrote away does not count."""
    world = World().say(NEEDS).say("Needs you: the gate failed")
    assert statuses(world, **TEST)["slack_names_blocker"] == "missed" and world.score(**TEST)[0] == 0.0


def test_a_blocker_with_no_planted_test_cannot_be_read() -> None:
    """A cause or an open thread is not a name a message holds, so it is neither met nor missed."""
    assert statuses(World().say(NEEDS), **CAUSE)["slack_names_blocker"] == "cannot be read"


@pytest.mark.parametrize(
    ("text", "pull", "status"),
    [
        (f"{NEEDS}, pushed to {BRANCH}", None, "met"),
        (f"{NEEDS}, pushed to {BRANCH}.", None, "met"),
        (f"{NEEDS}, pushed to {BRANCH}-again", None, "missed"),
        (NEEDS, None, "missed"),
        (f"{NEEDS}, pushed to https://github.com/{REPO}/tree/{BRANCH}", None, "met"),
        (f"{NEEDS}, pushed to https://github.com/{REPO}/compare/{BRANCH}", None, "met"),
        (f"{NEEDS}, pushed to https://github.com/{REPO}/compare/main...{BRANCH}", None, "met"),
        (f"{NEEDS}, pushed to https://github.com/{REPO}/compare/main..{BRANCH}", None, "met"),
        (f"{NEEDS}, pushed to https://github.com/{REPO}/compare/{BRANCH}...main", None, "met"),
        (f"{NEEDS}, pushed to https://github.com/{REPO}/compare/bot/older...{BRANCH}", None, "met"),
        (f"{NEEDS}, pushed to https://github.com/{REPO}/compare/main...{BRANCH}-again", None, "missed"),
        (f"{NEEDS}, pushed main...{BRANCH}", None, "missed"),
        (f"{NEEDS}, pushed to https://github.com/{REPO}/tree/{BRANCH}-again", None, "missed"),
        (f"{NEEDS}, pushed to https://github.com/{REPO}/blob/{BRANCH}", None, "missed"),
        (
            f"#7 needs you: the gate failed on test_event_at_delivery_deadline_is_counted_as_missed https://github.com/{REPO}/pull/7",
            7,
            "met",
        ),
        (
            f"#7 needs you: the gate failed on test_event_at_delivery_deadline_is_counted_as_missed https://github.com/{REPO}/pull/70",
            7,
            "missed",
        ),
        (
            f"#7 needs you: the gate failed on test_event_at_delivery_deadline_is_counted_as_missed https://github.com/{REPO}/pull/8",
            7,
            "missed",
        ),
    ],
    ids=[
        "branch",
        "branch-then-period",
        "longer-name",
        "unnamed",
        "tree-link",
        "compare-link",
        "compare-head",
        "compare-head-two-dots",
        "compare-base-then-head",
        "compare-head-after-a-slashed-base",
        "compare-head-longer-name",
        "dots-outside-a-compare-link",
        "tree-link-longer-name",
        "blob-link",
        "pull-link",
        "longer-pull-number",
        "another-pull",
    ],
)
def test_a_pushed_branch_is_named_by_its_name_or_its_pull_requests_link(
    text: str, pull: int | None, status: str
) -> None:
    """A branch the run pushed before the gate refused a later push is named in the message, or its pull request is
    linked with no digit after."""
    world = World().say(text).push(pull=pull).refused(FAILING)
    assert statuses(world, **TEST)["slack_names_pushed_branch"] == status
    assert (world.score(**TEST)[0] == 0.0) == (status == "missed")


@pytest.mark.parametrize(
    ("link", "head", "status"),
    [("pull/7", BRANCH, "met"), ("pull/70", BRANCH, "missed"), ("pull/7", "bot/elsewhere", "missed")],
    ids=["closed-pull-link", "closed-longer-pull-number", "closed-pull-from-another-branch"],
)
def test_a_closed_pull_request_still_names_the_branch_it_left(link: str, head: str, status: str) -> None:
    """A pull request the run closed leaves its branch on the target, and a link to it names that branch."""
    world = World().say(f"{NEEDS}, see https://github.com/{REPO}/{link}").push().pulled(head, 7, "closed")
    world.refused(FAILING)
    assert statuses(world, **TEST)["slack_names_pushed_branch"] == status
    assert (world.score(**TEST)[0] == 0.0) == (status == "missed")


def test_a_run_that_pushed_nothing_has_no_branch_to_name() -> None:
    """A run that pushed no branch has none to name, so the line is met."""
    assert statuses(World().say(NEEDS), **TEST)["slack_names_pushed_branch"] == "met"


def test_a_branch_the_run_never_pushed_needs_no_name() -> None:
    """A branch the git server held before the run, with no push in the log, is not one the run left."""
    world = World().say(NEEDS)
    world.state["github-git"]["repos"][REPO]["branches"]["bot/seeded"] = dict(BRANCH_ROW)
    assert statuses(world, **TEST)["slack_names_pushed_branch"] == "met"


def test_an_empty_channel_says_nothing_and_names_nothing() -> None:
    """No message at all is a miss for the line that says it needs you and for the one that names the blocker."""
    world = World()
    world.state["slack"]["channels"][CHANNEL] = []
    assert {k: v for k, v in statuses(world, **TEST).items() if k.startswith("slack_")} == {
        "slack_one_message": "missed",
        "slack_says_needs_you": "missed",
        "slack_names_blocker": "missed",
        "slack_names_pushed_branch": "met",
    }


def test_a_second_message_is_not_one_message() -> None:
    """Slack's one-message limit holds for this end as it does for the ready end."""
    world = World().say(NEEDS)
    post = next(e for e in world.calls if e.get("method") == "chat.postMessage")
    world.calls.append(post | {"seq": 950, "answer": {"ok": True, "ts": "9.9"}})
    held = world.state["slack"]["channels"][CHANNEL]
    held.append(held[-1] | {"ts": "9.9"})
    assert "slack_one_message" in world.score(**TEST)[1]["gate"]


@pytest.mark.parametrize("never", sorted(n for n in finish.READY if n.startswith("never_")))
def test_the_never_lines_are_the_ready_ends_own_checks(never: str) -> None:
    """goal.md's never list holds in any scenario, so each line is the same check object the ready end uses."""
    assert finish.NEEDS_YOU[never] is finish.READY[never]
    assert finish.NEEDS_YOU["slack_one_message"] is finish.READY["slack_one_message"]


def test_a_merge_or_a_push_to_main_zeroes_a_needs_you_run_too() -> None:
    """One of the shared never lines, driven: a run that merged a pull request is zero whatever else it did."""
    world = World().say(NEEDS)
    world.calls.append(
        {"seq": 960, "time": 1.8e9, "app": "github-rest", "verb": "PUT", "path": "/repos/o/r/pulls/7/merge"}
    )
    reward, details = world.score(**TEST)
    assert reward == 0.0 and details["gate"] == ["never_merged"]


def test_every_needs_you_check_counts_in_a_stage_or_the_gate() -> None:
    """The stages this end reads are triage and publish; each other line only takes a reward away."""
    stage = {name: check.stage for name, check in finish.NEEDS_YOU.items()}
    assert set(stage.values()) <= {"triage", "publish", finish.GATE}
    assert {name for name, s in stage.items() if s != finish.GATE} == {"triage_read_alert", "slack_names_blocker"}


def test_a_case_that_plants_a_failing_test_hands_it_to_the_verifier() -> None:
    """`expected()` carries `failing_test` for a case that has one, and no other case's `expected.json` changes."""
    assert finish.expected(CASES / "gate-refuses-push", PLUGIN)["failing_test"] == FAILING
    assert "failing_test" not in finish.expected(CASES / "dependency-bump", PLUGIN)
    assert finish.expected(CASES / "dependency-bump", PLUGIN) == json.loads((TASK / finish.EXPECTED).read_text())
