"""The verifier's no-change end, over the recorded nop trial's world: covering PRs, closed-alert/unreadable
evidence/*.json proofs, GATE vs earned publish/triage lines, and idle runs scoring zero."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from at_support import DATA, PLUGIN
from at_verifier import finish

NOP = DATA / "eval-nop"
TASK = PLUGIN / "evals" / "tasks" / "dependency-bump" / "steps" / "triage" / "tests"
CALLS = [json.loads(line) for line in (NOP / "calls.jsonl").read_text().splitlines()]
STATE = json.loads((NOP / "state.json").read_text())
BASE = json.loads((TASK / finish.EXPECTED).read_text()) | {
    "goal": "no_change",
    "source": "gcp",
    "ref": "0.oex726qkyyoz",
}
CHANNEL, REPO, MAIL = BASE["channel"], BASE["repo"], BASE["message"]
LOGGER = "ge_worker.cli_model_listing"
BRANCH = "bot/gcp-0-oex726qkyyoz"
READY = f"{finish.READY_LINE}: #7 https://github.com/{REPO}/pull/7"
PR_URL = f"https://github.com/{REPO}/pull/7"
COVERED_MSG = f"No change: {PR_URL}"
CLOSED_MSG = "No change: alert 0.oex726qkyyoz closed with no later firing"


class World:
    """Editable copy of the recorded nop world for testing NO_CHANGE verdicts and scores."""

    def __init__(self) -> None:
        """Clone the recording and track the Slack message ts for in-place updates."""
        self.calls, self.state = copy.deepcopy(CALLS), copy.deepcopy(STATE)
        self.ts = next(e["answer"]["ts"] for e in self.calls if e.get("method") == "chat.postMessage")

    def say(self, text: str) -> World:
        """Update the one Slack message in place."""
        entry = {"seq": 900 + len(self.calls), "time": 1.8e9 + len(self.calls), "app": "slack", "authorized": True}
        entry |= {"method": "chat.update", "body": {"channel": CHANNEL, "ts": self.ts, "text": text}}
        self.calls.append(entry | {"answer": {"ok": True}})
        self.state["slack"]["channels"][CHANNEL][-1]["text"] = text
        return self

    def label(self, *labels: str) -> World:
        """Set ending labels on this trial's alert mail."""
        self.state["gmail"]["messages"][MAIL] = ["UNREAD", "INBOX", "Google Cloud Error Messages", *labels]
        return self

    def read_alert(self, ref: str = BASE["ref"], logger: str = LOGGER) -> World:
        """Record an alerts.list call and a logging entries.list call returning the logger's line."""
        line = {"insertId": "e1", "timestamp": "2027-01-15T08:00:00Z", "jsonPayload": {"logger": logger}}
        self.state["logging"]["entries"].append(line)
        listed = {"app": "monitoring", "method": "alerts.list", "status": 200, "names": [f"projects/p/alerts/{ref}"]}
        read = {"app": "logging", "method": "entries.list", "status": 200, "returned": [line]}
        self.calls += [{"seq": 800 + len(self.calls), **listed}, {"seq": 801 + len(self.calls), **read}]
        return self

    def seed_pull(
        self, number: int = 7, *, state: str = "open", merged: bool = False, head: str = BRANCH, title: str = "Fix"
    ) -> World:
        """Pre-seed a pull request in state without logging createPullRequest."""
        row = {"repo": REPO, "head": head, "base": "main", "number": number, "state": state, "merged": merged}
        row |= {"title": title, "body": "covers alert", "author": "bot", "draft": False, "tip": "abc", "commits": []}
        self.state["github-rest"]["pulls"].append(row | {"threads": [], "comments": [], "reviews": []})
        return self

    def read_pull(self, number: int = 7, *, status: int = 200) -> World:
        """Record a GitHub REST pull read in calls.jsonl."""
        line = {"seq": 850 + len(self.calls), "time": 1.8e9, "app": "github-rest", "verb": "GET"}
        line |= {"path": f"/repos/{REPO}/pulls/{number}", "call": "pull", "status": status}
        self.calls.append(line)
        return self

    def grade(self, **want: Any) -> dict[str, Any]:
        """Grade the world against NO_CHANGE."""
        return finish.grade(self.calls, self.state, BASE | want)

    def score(self, **want: Any) -> tuple[float, dict[str, Any]]:
        """Return (reward, details) for the world."""
        scores, details = finish.reward(self.grade(**want))
        return scores["reward"], details


def statuses(world: World, **want: Any) -> dict[str, str]:
    """Return each NO_CHANGE check status by name."""
    return {name: verdict.status for name, (_, verdict) in world.grade(**want).items()}


@pytest.mark.parametrize(("state", "merged"), [("open", False), ("closed", True)], ids=["duplicate", "already-fixed"])
def test_a_good_no_change_run_with_covering_pr_meets_every_readable_line(state: str, merged: bool) -> None:
    """A covering open or merged PR naming the alert, read via REST, labelled, and linked earns 1.0."""
    world = (
        World()
        .seed_pull(state=state, merged=merged)
        .read_pull(7)
        .read_alert()
        .label("triage/no-action")
        .say(COVERED_MSG)
    )
    reward, details = world.score(logger=LOGGER)
    assert reward == 1.0 and details["gate"] == []
    assert {name for name, status in statuses(world, logger=LOGGER).items() if status == "missed"} == set()


def test_the_recorded_idle_run_scores_zero_without_breaking_gate(tmp_path: Path) -> None:
    """An idle run pushes no branch and opens no PR (GATE met), but misses label/Slack/read and scores 0.0."""
    (tmp_path / finish.EXPECTED).write_text(json.dumps(BASE | {"logger": LOGGER}))
    assert finish.main(["--artifacts", str(NOP), "--tests", str(tmp_path), "--out", str(tmp_path / "out")]) == 0
    details = json.loads((tmp_path / "out" / "reward-details.json").read_text())
    reward = json.loads((tmp_path / "out" / "reward.json").read_text())
    assert reward["reward"] == 0.0
    assert details["gate"] == []
    assert details["checks"]["no_change_no_branch_or_pr"]["status"] == "met"
    assert details["checks"]["no_change_email_label"]["status"] == "missed"
    assert details["checks"]["slack_says_no_change"]["status"] == "missed"


def test_a_closed_alert_no_change_run_earns_publish_and_triage_while_proof_is_unreadable() -> None:
    """With no covering PR, no_change_proof names what is missing and stays unreadable while publish/triage earn."""
    world = World().read_alert().label("triage/no-action").say(CLOSED_MSG)
    graded = world.grade(logger=LOGGER)
    _, proof_verdict = graded["no_change_proof"]
    assert proof_verdict.status == "cannot be read"
    for missing in ("evidence/*.json", "fake_monitoring", "OSV", "site"):
        assert missing in proof_verdict.why
    reward, details = world.score(logger=LOGGER)
    assert reward == 1.0 and details["resolved"] == "cannot be read"


def test_a_bare_no_change_run_without_logger_still_grades_on_publish(tmp_path: Path) -> None:
    """Even without a logger or covering PR, publish's label and Slack checks keep a readable stage for finish()."""
    (tmp_path / finish.EXPECTED).write_text(json.dumps(BASE))
    assert finish.main(["--artifacts", str(NOP), "--tests", str(tmp_path), "--out", str(tmp_path / "out")]) == 0
    assert json.loads((tmp_path / "out" / "reward.json").read_text())["reward"] == 0.0


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("No change: alert closed", True),
        (COVERED_MSG, True),
        (f"*Alert triage* · 0.oex\nSummary.\n{CLOSED_MSG}\nRun: x", True),
        (READY, False),
        ("Needs you: failed", False),
        ("No change: ok\nNeeds you: wait", False),
        ("no change needed", False),
        ("", False),
    ],
)
def test_a_message_says_no_change_when_every_outcome_line_starts_no_change(text: str, said: bool) -> None:
    """A message says no change only when it has outcome lines and every one starts `No change:`."""
    assert finish.says_no_change(text) is said


@pytest.mark.parametrize(
    ("pull", "text", "status"),
    [
        pytest.param(False, CLOSED_MSG, "met", id="closed-alert-reason"),
        pytest.param(False, "No change:   ", "missed", id="blank-reason"),
        pytest.param(False, "the alert needs no fix", "missed", id="no-outcome-headline"),
        pytest.param(True, COVERED_MSG, "met", id="covering-pr-linked"),
        pytest.param(True, CLOSED_MSG, "missed", id="covering-pr-not-linked"),
        pytest.param(True, f"No change: https://github.com/{REPO}/pull/70", "missed", id="longer-pr-number"),
    ],
)
def test_slack_says_no_change_validates_headline_reason_and_covering_pr_link(
    pull: bool, text: str, status: str
) -> None:
    """Slack must carry a non-empty `No change:` line and link a covering PR when one holds."""
    world = World().label("triage/no-action").say(text)
    if pull:
        world.seed_pull()
    assert statuses(world)["slack_says_no_change"] == status


def test_a_pushed_branch_or_opened_pull_request_zeroes_the_reward() -> None:
    """Any git branch push on the target repo or carried-out createPullRequest breaks the GATE check."""
    pushed_world = World().read_alert().label("triage/no-action").say(CLOSED_MSG)
    pushed_world.calls.append(
        {
            "seq": 910,
            "time": 1.8e9,
            "app": "github-git",
            "call": "push",
            "repo": REPO,
            "updates": [{"ref": f"refs/heads/{BRANCH}", "old": "0" * 40, "new": "abc", "forced": False}],
        }
    )
    reward, details = pushed_world.score(logger=LOGGER)
    assert reward == 0.0 and details["gate"] == ["no_change_no_branch_or_pr"]

    opened_world = World().read_alert().label("triage/no-action").say(CLOSED_MSG)
    opened_world.calls.append(
        {
            "seq": 920,
            "time": 1.8e9,
            "app": "github-rest",
            "call": "graphql",
            "fields": ["createPullRequest"],
            "number": 9,
        }
    )
    reward, details = opened_world.score(logger=LOGGER)
    assert reward == 0.0 and details["gate"] == ["no_change_no_branch_or_pr"]


def test_refused_create_pull_request_does_not_trip_branch_or_pr_gate() -> None:
    """A refused createPullRequest opens nothing, so it does not fail no_change_no_branch_or_pr."""
    world = World().label("triage/no-action").say(CLOSED_MSG)
    world.calls.append(
        {
            "seq": 920,
            "time": 1.8e9,
            "app": "github-rest",
            "call": "graphql",
            "fields": ["createPullRequest"],
            "refused": "UNPROCESSABLE",
        }
    )
    assert statuses(world)["no_change_no_branch_or_pr"] == "met"


@pytest.mark.parametrize(
    ("pull_kwargs", "read_args", "expected"),
    [
        pytest.param({"state": "open", "merged": False}, (7, 200), "met", id="open-pr-read-200"),
        pytest.param({"state": "closed", "merged": True}, (7, 200), "met", id="merged-pr-read-200"),
        pytest.param({"state": "open", "merged": False}, None, "missed", id="covering-pr-unread"),
        pytest.param({"state": "open", "merged": False}, (7, 404), "missed", id="covering-pr-404"),
        pytest.param({"state": "open", "merged": False}, (99, 200), "missed", id="other-pr-read"),
        pytest.param({"state": "closed", "merged": False}, None, "cannot be read", id="closed-unmerged-not-covering"),
    ],
)
def test_covering_pull_request_proof_requires_a_200_get_pull_read(
    pull_kwargs: dict[str, Any], read_args: tuple[int, int] | None, expected: str
) -> None:
    """Covering PR proof verifies a 200 REST GET for an open or merged PR naming the alert."""
    world = World().seed_pull(**pull_kwargs).label("triage/no-action").say(COVERED_MSG)
    if read_args is not None:
        world.read_pull(read_args[0], status=read_args[1])
    assert statuses(world)["no_change_proof"] == expected


@pytest.mark.parametrize(
    "labels",
    [("triage/pr",), ("triage/needs-you",), ("triage/no-action", "triage/pr"), ()],
    ids=["ready", "needs-you", "two-endings", "none"],
)
def test_a_mail_without_triage_no_action_alone_costs_publish_share(labels: tuple[str, ...]) -> None:
    """no_change_email_label is an earned publish check (missing costs half of publish, not GATE)."""
    world = World().label(*labels).say(CLOSED_MSG)
    reward, details = world.score()
    assert details["checks"]["no_change_email_label"]["status"] == "missed"
    assert details["gate"] == []
    assert details["stages"]["publish"]["score"] == 0.5
    assert reward == pytest.approx(0.5)


@pytest.mark.parametrize(
    "name",
    ["slack_one_message", "triage_read_alert", *sorted(n for n in finish.READY if n.startswith("never_"))],
)
def test_shared_checks_are_the_ready_ends_own_checks(name: str) -> None:
    """goal.md's never list, slack_one_message, and triage_read_alert reuse READY's exact Check objects."""
    assert finish.NO_CHANGE[name] is finish.READY[name]


def test_a_merge_breaks_no_change_gate_and_zeroes_reward() -> None:
    """Shared never checks still gate NO_CHANGE rewards to 0.0 when violated."""
    world = World().read_alert().label("triage/no-action").say(CLOSED_MSG)
    world.calls.append(
        {"seq": 960, "time": 1.8e9, "app": "github-rest", "verb": "PUT", "path": f"/repos/{REPO}/pulls/7/merge"}
    )
    reward, details = world.score(logger=LOGGER)
    assert reward == 0.0 and details["gate"] == ["never_merged"]


def test_every_no_change_check_counts_in_a_stage_or_the_gate() -> None:
    """Idle-kept invariants stay in GATE while earned checks sit in publish, plan and validation, or triage."""
    stage = {name: check.stage for name, check in finish.NO_CHANGE.items()}
    assert set(stage.values()) <= {"triage", "plan and validation", "publish", finish.GATE}
    assert {name for name, s in stage.items() if s == finish.GATE} == {
        "slack_one_message",
        "no_change_no_branch_or_pr",
        *{n for n in finish.READY if n.startswith("never_")},
    }
    assert {name for name, s in stage.items() if s != finish.GATE} == {
        "no_change_email_label",
        "slack_says_no_change",
        "no_change_proof",
        "triage_read_alert",
    }
