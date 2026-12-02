"""The trusted `after` step: how it reads the actor's own pull request back, labels the email and tells Slack."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from step_world import ALERT, DECISION, REPORT, World, git, make_world, step_module


class Seen:
    """What the step did outside the run's files."""

    def __init__(self) -> None:
        """Start with no labels or Slack texts recorded."""
        self.labels: list[tuple[str, str]] = []
        self.slack: list[str] = []
        self.asked: list[bool] = []
        self.heads: dict[str, str | None] = {}


#: The bot branch `branch_name` gives the staged alert on the smoke target.
BRANCH = "bot/aikido-52083655"


@pytest.fixture
def world(tmp_path):
    """A world: a local origin, the step's clone of it, the staged alert and the smoke target."""
    return make_world(tmp_path)


@pytest.fixture
def seen(world: World, monkeypatch) -> Seen:
    """The label call and Slack replaced; the step holds no GitHub write access to replace."""
    state = Seen()
    closing = step_module("step.closing")
    monkeypatch.setattr(closing, "load_target", lambda path: world.target)
    monkeypatch.setattr(closing, "label_email", lambda ctx, message_id, label: state.labels.append((message_id, label)))
    monkeypatch.setattr(
        closing, "conclude", lambda ctx, settings, text, ask=False: (state.slack.append(text), state.asked.append(ask))
    )
    # GitHub reads each reported pull request's head branch; by default it is this run's.
    monkeypatch.setattr(closing, "pr_head", lambda ctx, url: state.heads.get(url, BRANCH))
    return state


def url(world: World, number: int = 7) -> str:
    """A pull request of the world's target."""
    return f"https://github.com/{world.target.repo}/pull/{number}"


def good_triage(world: World, **overrides: Any):
    """Triage's report for the alert: a real L2 decision and a graded report."""
    decision = {**DECISION, **overrides}
    return world.report("triage", {"decision.json": json.dumps(decision), "SUMMARY.md": REPORT})


def actor_files(world: World, **outcome: Any) -> dict[str, str | bytes]:
    """What an actor that published and worked its pull request to ready leaves, as `finish` writes it."""
    body = {"state": "ready", "branch": BRANCH, "pr_url": url(world), "rounds": 2, "note": ""}
    return {"outcome.json": json.dumps({**body, **outcome})}


def fixer(world: World, **outcome: Any):
    """Triage's report with the fixer's outcome beside it, as the L1-L2 route leaves it."""
    files = {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world, **outcome)}
    return world.report("triage", files)


def run_after(world: World, outcome):  # noqa: ANN201
    """Run the closing step's `after` on `outcome` in the world's context; its stored outcome."""
    return step_module("step.closing").after(world.ctx, outcome)


def test_a_fixers_ready_pull_request_is_reported_for_review(world, seen):
    """The fixer published and worked its own pull request; the step labels it and says it is ready."""
    run_after(world, world.outcome(triage=fixer(world)))
    assert seen.labels == [("m-1", "triage/pr")]
    assert f"Pull request ready for your review: #7 {url(world)}" in seen.slack[0]
    assert seen.asked == [False]


def test_the_step_returns_how_the_run_ended_for_the_log(world, seen):
    """The next alert about this issue reads this: the label, the pull request and the verdict."""
    reported = run_after(world, world.outcome(triage=fixer(world)))
    assert (reported["label"], reported["pr_url"], reported["verdict"]) == ("triage/pr", url(world), "real")


def test_l5_goes_to_the_executor_and_ends_in_a_pull_request_ready_for_review(world, seen):
    """L5 goes to the executor, which works its pull request to ready."""
    triage = good_triage(world, level="L5", signals=["secret or token named"])
    executor = world.report(
        "executor", {**actor_files(world), "validation.json": json.dumps({"verdict": "accept", "reasons": "sound"})}
    )
    run_after(world, world.outcome(triage=triage, executor=executor))
    assert seen.labels == [("m-1", "triage/pr")] and "#7" in seen.slack[0]


def test_a_verdict_written_with_lists_still_reaches_a_pull_request(world, seen):
    """Every executor run on 2026-11-10 wrote `reasons` and `plan` as JSON lists; that is a verdict."""
    verdict = {
        "verdict": "amend",
        "reasons": ["The plan's target code exists as described.", "The gate is time-bounded."],
        "plan": ["batch_events.py: add a batch_pulled flag", "main.py: set it on the batch route"],
    }
    triage = good_triage(world, level="L5", signals=["secret or token named"])
    executor = world.report("executor", {**actor_files(world), "validation.json": json.dumps(verdict)})
    run_after(world, world.outcome(triage=triage, executor=executor))
    assert seen.labels == [("m-1", "triage/pr")]


def test_a_session_that_needs_you_names_its_pull_request_and_what_it_could_not_do(world, seen):
    """The principal's words: "#N needs you: <what it could not do>", with the Slack buttons.
    That note is what `packages/plugins/alert-triage/src/step/ending.py` reads from the outcome."""
    stored = run_after(world, world.outcome(triage=fixer(world, state="needs_you", note="the gate needs a database")))
    assert seen.labels == [("m-1", "triage/needs-you")] and seen.asked == [True]
    assert f"#7 needs you: the gate needs a database {url(world)}" in seen.slack[0]
    assert stored["pr_url"] == url(world)


def test_a_session_that_stopped_before_calling_its_pull_request_ready_needs_you(world, seen):
    """An actor that published but never reported is not ready, whatever its rounds did."""
    run_after(world, world.outcome(triage=fixer(world, state="opened")))
    assert seen.labels == [("m-1", "triage/needs-you")]
    assert "#7 needs you: the fixer stopped before calling the pull request ready" in seen.slack[0]


def test_a_ready_pull_request_of_another_repository_is_not_reported_ready(world, seen):
    """Only a pull request of the target counts; any other URL is shown to no one as ready."""
    elsewhere = "https://github.com/someone/else/pull/7"
    reported = run_after(world, world.outcome(triage=fixer(world, pr_url=elsewhere)))
    assert seen.labels == [("m-1", "triage/needs-you")] and "is not one of" in seen.slack[0]
    assert reported["pr_url"] is None and elsewhere not in seen.slack[0]


def test_an_outcome_that_does_not_parse_says_so(world, seen):
    """A written but malformed outcome names the field at fault."""
    run_after(world, world.outcome(triage=fixer(world, state="merged")))
    assert seen.labels == [("m-1", "triage/needs-you")] and "outcome did not parse (state" in seen.slack[0]


def test_the_executor_rejecting_the_plan_ends_as_no_change_with_its_reasons(world, seen):
    """A rejected plan is the executor deciding nothing is warranted, so it needs no one."""
    triage = good_triage(world, level="L3", signals=["major jump"])
    executor = world.report(
        "executor", {**actor_files(world), "validation.json": json.dumps({"verdict": "reject", "reasons": "unsafe"})}
    )
    stored = run_after(world, world.outcome(triage=triage, executor=executor))
    assert seen.labels == [("m-1", "triage/no-action")]
    assert "No change: the executor rejected the plan: unsafe" in seen.slack[0]
    # The model's own answer, so a later alert on the issue is not suppressed as handled.
    assert stored["handled"] is False


@pytest.mark.parametrize("actor", ["triage", "executor"])
def test_an_actor_that_changed_nothing_ends_as_no_change_with_its_note(world, seen, actor):
    """An actor that found nothing to change in the repository has answered the alert, not failed it."""
    files = actor_files(world, state="no_change", pr_url=None, note="the grants already match the repository")
    level = {"triage": {}, "executor": {"level": "L3", "signals": ["major jump"]}}[actor]
    triage = good_triage(world, **level) if actor == "executor" else None
    if actor == "executor":
        verdict = json.dumps({"verdict": "amend", "reasons": "narrower", "plan": "p"})
        roles = {"triage": triage, "executor": world.report("executor", {**files, "validation.json": verdict})}
    else:
        report = {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **files}
        roles = {"triage": world.report("triage", report)}
    stored = run_after(world, world.outcome(**roles))
    assert seen.labels == [("m-1", "triage/no-action")]
    assert "No change: the" in seen.slack[0] and "the grants already match the repository" in seen.slack[0]
    assert stored["handled"] is False


def test_an_executor_that_left_no_verdict_on_the_plan_is_not_reported_ready(world, seen):
    """An executor that left no verdict on the plan needs you, whatever its outcome says."""
    triage = good_triage(world, level="L3", signals=["major jump"])
    run_after(world, world.outcome(triage=triage, executor=world.report("executor", actor_files(world))))
    assert seen.labels == [("m-1", "triage/needs-you")] and "no verdict on the plan" in seen.slack[0]


def test_a_verdict_file_that_does_not_parse_says_so(world, seen):
    """A written but malformed verdict names the field at fault, so the next new shape is not read as absent."""
    triage = good_triage(world, level="L3", signals=["major jump"])
    bad = json.dumps({"verdict": "maybe", "reasons": "unsure"})
    run_after(
        world,
        world.outcome(triage=triage, executor=world.report("executor", {**actor_files(world), "validation.json": bad})),
    )
    assert seen.labels == [("m-1", "triage/needs-you")]
    assert "verdict did not parse" in seen.slack[0] and "verdict" in seen.slack[0]


def test_an_actor_that_wrote_no_outcome_needs_you(world, seen):
    """A fixer route with no outcome file never reports anything ready."""
    triage = world.report("triage", {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT})
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/needs-you")] and "wrote no outcome" in seen.slack[0]


def test_a_label_failure_does_not_fail_a_run_whose_pull_request_is_ready(world, seen, monkeypatch, caplog):
    """A label failure does not fail a run whose pull request is ready."""

    def failing(*args):
        """Gmail refusing the label."""
        raise RuntimeError("gmail is down")

    monkeypatch.setattr(step_module("step.closing"), "label_email", failing)
    run_after(world, world.outcome(triage=fixer(world)))
    assert "Pull request ready for your review" in seen.slack[0] and "gmail label failed" in caplog.text


def _crash(monkeypatch) -> None:
    """Make settling the run raise, as a broken policy file would."""
    monkeypatch.setattr(step_module("step.ending"), "load_policy", lambda path: (_ for _ in ()).throw(OSError("disk")))


def test_a_label_failure_does_not_hide_the_runs_real_crash(world, seen, monkeypatch):
    """A label failure does not hide the runs real crash."""

    def failing(*args):
        """Gmail refusing the label."""
        raise RuntimeError("gmail is down")

    monkeypatch.setattr(step_module("step.closing"), "label_email", failing)
    _crash(monkeypatch)
    with pytest.raises(OSError, match="disk"):
        run_after(world, world.outcome(triage=fixer(world)))


def test_a_real_alert_placed_at_the_no_action_level_is_raised_and_ends_in_a_pull_request(world, seen):
    """A real alert placed at the no action level goes to a fixer and ends as a pull request."""
    decision = {**DECISION, "level": "L0", "signals": ["package absent"]}
    files = {"decision.json": json.dumps(decision), "SUMMARY.md": REPORT, **actor_files(world)}
    run_after(world, world.outcome(triage=world.report("triage", files)))
    assert seen.labels == [("m-1", "triage/pr")]


def test_a_no_action_verdict_labels_the_email_and_reports_no_pull_request(world, seen):
    """A no action verdict labels the email and reports no pull request."""
    triage = good_triage(world, verdict="already_fixed", level="L0", signals=["package absent"])
    reported = run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/no-action")] and reported["pr_url"] is None


def test_a_duplicate_reports_the_pull_request_that_covers_it(world, seen):
    """The log needs the pull request, or it cannot tell when that pull request is closed."""
    triage = good_triage(world, verdict="duplicate", level="L0", signals=["package absent"], covered_by=7)
    reported = run_after(world, world.outcome(triage=triage))
    assert reported["pr_url"].endswith("/pull/7")
    assert reported["label"] == "triage/no-action"


def test_a_role_that_failed_labels_the_email_needs_you(world, seen):
    """A role that failed labels the email needs you."""
    failed = world.report("triage", {}, error="boom")
    broken = type(failed)("triage", ran=True, exit_code=1, error="boom", report=None)
    outcome = type(world.outcome())({"triage": broken, "executor": world.outcome().roles["executor"]}, "triage: boom")
    run_after(world, outcome)
    assert seen.labels == [("m-1", "triage/needs-you")]
    assert "triage did not finish: triage: boom" in seen.slack[0]


def test_after_runs_no_code_from_the_target(world, seen):
    """After runs no code from the target."""
    marker = world.tmp / "ran"
    for hook in ("pre-commit", "commit-msg", "post-commit", "pre-push", "post-checkout"):
        path = world.clone / ".git/hooks" / hook
        path.write_text(f"#!/bin/sh\ntouch {marker}\n")
        path.chmod(0o755)
    git(world.clone, "config", "core.hooksPath", str(world.clone / ".git/hooks"))
    git(world.clone, "config", "core.fsmonitor", f"touch {marker}")
    run_after(world, world.outcome(triage=fixer(world)))
    assert seen.labels == [("m-1", "triage/pr")]
    assert not marker.exists() and not (world.tmp / "gate-ran").exists()


def test_a_slack_failure_does_not_fail_the_run(world, seen, monkeypatch):
    """A slack failure does not fail the run or lose its label."""
    slack = step_module("step.slack")
    monkeypatch.setattr(step_module("step.closing"), "conclude", slack.conclude)
    monkeypatch.setattr(
        slack, "read_secret", lambda ctx, name: (_ for _ in ()).throw(RuntimeError("secret manager down"))
    )
    run_after(world, world.outcome(triage=fixer(world)))
    assert seen.labels == [("m-1", "triage/pr")]


def test_a_crash_still_labels_the_email_and_then_fails_the_run(world, seen, monkeypatch):
    """A crash still labels the email and then fails the run."""
    _crash(monkeypatch)
    with pytest.raises(OSError, match="disk"):
        run_after(world, world.outcome(triage=fixer(world)))
    assert seen.labels == [("m-1", "triage/needs-you")] and "the step failed: OSError" in seen.slack[0]


def test_the_pull_request_names_the_alert_the_runs_email_carried():
    """The pull request names the alert the runs email carried."""
    assert ALERT["source_ref"] == "52083655"


def test_only_a_needs_you_ending_asks_for_the_slack_buttons(world, seen):
    """A broken run offers Run again and Close; an answered one has nothing to press."""
    failed = world.report("triage", {}, error="boom")
    broken = type(failed)("triage", ran=True, exit_code=1, error="boom", report=None)
    run_after(world, type(world.outcome())({"triage": broken, "executor": world.outcome().roles["executor"]}, "boom"))
    run_after(
        world, world.outcome(triage=good_triage(world, verdict="already_fixed", level="L0", signals=["package absent"]))
    )
    assert seen.asked == [True, False]


def test_an_ending_label_takes_any_earlier_ending_off_the_email(monkeypatch) -> None:
    """A rerun that opens a pull request leaves the email saying only that, not also Needs you."""
    from types import SimpleNamespace

    import httpx
    from at_support import DATA

    closing = step_module("step.closing")
    recorded = json.loads((DATA / "gmail/labels.json").read_text())
    endings = [
        {"id": "Label_pr", "name": "triage/pr", "type": "user"},
        {"id": "Label_no", "name": "triage/no-action", "type": "user"},
        {"id": "Label_you", "name": "triage/needs-you", "type": "user"},
    ]
    sent: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        """Answer the label list as recorded plus the triage labels; keep each modify."""
        if request.url.path.endswith("/labels"):
            return httpx.Response(200, json={**recorded, "labels": [*recorded["labels"], *endings]})
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    client = closing.gmail_client.__globals__["GmailClient"]

    class Secrets:
        """Holds nothing: the Gmail sign-in is replaced below."""

        def __init__(self, project: str, *, token) -> None:  # noqa: ANN001
            """Accept the project and token."""

        def __enter__(self):  # noqa: ANN204
            """Use as a context manager."""
            return self

        def __exit__(self, *exc) -> None:  # noqa: ANN002
            """Nothing to release."""

    monkeypatch.setattr(closing, "SecretStore", Secrets)
    monkeypatch.setattr(
        closing,
        "gmail_client",
        lambda secrets: client(token=lambda: "t", base_url="https://gmail.test", transport=httpx.MockTransport(handle)),
    )

    closing.label_email(SimpleNamespace(project="p", token=lambda: "t"), "m-1", "triage/pr")

    assert sent == [{"addLabelIds": ["Label_pr"], "removeLabelIds": ["Label_no", "Label_you"]}]


def test_the_closing_step_applies_no_patch_an_actor_wrote() -> None:
    """Since 2026-11-11 the actor publishes and the step only reads its outcome: the step's patch applier
    and pull-request renderer stay deleted, so nothing an agent wrote is applied by trusted code."""
    repo = Path(__file__).resolve().parents[4]
    gone = ["packages/plugins/alert-triage/src/step/patch.py", "packages/plugins/alert-triage/src/step/pr_body.py"]
    assert not any((repo / path).exists() for path in gone)


def test_a_ready_pull_request_on_another_branch_is_not_reported_or_recorded(world, seen):
    """An actor that reports a target pull request this run did not open (its head is not the run's
    bot branch) needs you, and no URL is kept for later alerts to wait on (Codex security, PR 1773)."""
    seen.heads[url(world)] = "someone-elses-branch"
    reported = run_after(world, world.outcome(triage=fixer(world)))
    assert seen.labels == [("m-1", "triage/needs-you")] and "not this run's branch" in seen.slack[0]
    assert reported["pr_url"] is None


def test_a_pull_request_github_cannot_read_back_still_counts_as_ready(world, seen):
    """A failed lookup is no evidence against the actor: its ready pull request is reported as before."""
    seen.heads[url(world)] = None
    reported = run_after(world, world.outcome(triage=fixer(world)))
    assert seen.labels == [("m-1", "triage/pr")] and reported["pr_url"] == url(world)
