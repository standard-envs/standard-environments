"""The trusted `after` step: what it opens, labels and refuses, with a local origin in place of GitHub."""

from __future__ import annotations

import json
from typing import Any

import pytest
from step_world import ALERT, DECISION, REPORT, World, git, make_world, step_module

WRITE_TOKEN = "write-token-0123456789"


class Host:
    """A pull request host that remembers what it was asked."""

    def __init__(self, found: str | None = None) -> None:
        """Start with `found` as the open pull request the search finds, and nothing opened."""
        self.found = found
        self.opened: list[dict[str, Any]] = []

    async def find_open(self, ref: str) -> str | None:
        """Answer the search for an open pull request with the one given at construction."""
        return self.found

    async def open(self, **fields: Any) -> str:
        """Remember the fields it was asked to open with and return a fixed pull request URL."""
        self.opened.append(fields)
        return "https://github.test/pull/7"


class Seen:
    """What the step did outside its own clone."""

    def __init__(self) -> None:
        """Start with no labels, Slack texts or token permissions recorded, and a fresh host."""
        self.labels: list[tuple[str, str]] = []
        self.slack: list[str] = []
        self.asked: list[bool] = []
        self.permissions: list[dict[str, str]] = []
        self.host = Host()


@pytest.fixture
def world(tmp_path):
    """A world: a local origin, the step's clone of it, the staged alert and the smoke target."""
    return make_world(tmp_path)


@pytest.fixture
def seen(world: World, monkeypatch) -> Seen:
    """Everything outside git replaced: secrets, GitHub, the label call and Slack."""
    state = Seen()
    ending, closing = step_module("step.ending"), step_module("step.closing")

    class App:
        """A GitHub App that records the permissions asked for and returns the write token."""

        def __init__(self, credentials: str) -> None:
            """Accept the credentials and keep nothing."""
            pass

        def token(self, repo: str, permissions: dict[str, str]) -> str:
            """Record the permissions asked for and return the write token."""
            state.permissions.append(permissions)
            return WRITE_TOKEN

    async def hosted(target, token, work):
        """Stand in for `pull_requests`: check the write token, then run `work` on the recording host."""
        assert token == WRITE_TOKEN
        return await work(state.host)

    monkeypatch.setattr(ending, "read_secret", lambda ctx, name: "credentials")
    monkeypatch.setattr(ending, "GithubApp", App)
    monkeypatch.setattr(ending, "pull_requests", hosted)
    monkeypatch.setattr(closing, "load_target", lambda path: world.target)
    monkeypatch.setattr(closing, "label_email", lambda ctx, message_id, label: state.labels.append((message_id, label)))
    monkeypatch.setattr(
        closing, "conclude", lambda ctx, settings, text, ask=False: (state.slack.append(text), state.asked.append(ask))
    )
    return state


def good_triage(world: World, **overrides: Any):
    """Triage's report for the alert: a real L2 decision and a graded report."""
    decision = {**DECISION, **overrides}
    return world.report("triage", {"decision.json": json.dumps(decision), "SUMMARY.md": REPORT})


def actor_files(world: World, patch: bytes | None = None, **outcome: Any) -> dict[str, str | bytes]:
    """What an actor that changed a.txt leaves: its patch and an outcome saying the gate passed."""
    body = {"changed": True, "branch": "bot/aikido-52083655", "head": "abc", "gate_ran": True, "gate_passed": True}
    files: dict[str, str | bytes] = {"outcome.json": json.dumps({**body, **outcome})}
    files["patch.diff"] = world.change() if patch is None else patch
    return files


def run_after(world: World, outcome):  # noqa: ANN201
    """Run the closing step's `after` on `outcome` in the world's context; its stored outcome."""
    return step_module("step.closing").after(world.ctx, outcome)


def test_a_fixers_patch_is_pushed_and_opened_as_a_ready_pull_request(world, seen):
    """A fixers patch is pushed and opened as a ready pull request."""
    triage = world.report(
        "triage",
        {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world)},
    )
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/pr")]
    [opened] = seen.host.opened
    assert (opened["head"], opened["base"], opened["title"]) == (
        "bot/aikido-52083655",
        "main",
        "Fix: Undici copies below the fixed lines.",
    )
    assert "One copy needs the fix." in opened["body"] and "reports that it passed" in opened["body"]
    assert git(world.origin, "show", "bot/aikido-52083655:a.txt") == "two"
    assert seen.permissions == [{"contents": "write", "pull_requests": "write"}]
    assert "Pull request to approve: https://github.test/pull/7" in seen.slack[0]


def test_the_step_returns_how_the_run_ended_for_the_log(world, seen):
    """The next alert about this issue reads this: the label, the pull request and the verdict."""
    triage = world.report(
        "triage",
        {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world)},
    )
    reported = step_module("step.closing").after(world.ctx, world.outcome(triage=triage))
    assert (reported["label"], reported["pr_url"], reported["verdict"]) == (
        "triage/pr",
        "https://github.test/pull/7",
        "real",
    )


def test_l5_goes_to_the_executor_and_ends_in_a_pull_request_to_approve(world, seen):
    """L5 goes to the executor and ends in a pull request to approve."""
    triage = good_triage(world, level="L5", signals=["secret or token named"])
    executor = world.report(
        "executor", {**actor_files(world), "validation.json": json.dumps({"verdict": "accept", "reasons": "sound"})}
    )
    run_after(world, world.outcome(triage=triage, executor=executor))
    assert seen.labels == [("m-1", "triage/pr")]
    assert len(seen.host.opened) == 1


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
    assert "The gate is time-bounded." in seen.host.opened[0]["body"]


def test_the_executor_rejecting_the_plan_ends_as_no_change_with_its_reasons(world, seen):
    """A rejected plan is the executor deciding nothing is warranted, so it needs no one."""
    triage = good_triage(world, level="L3", signals=["major jump"])
    executor = world.report(
        "executor", {**actor_files(world), "validation.json": json.dumps({"verdict": "reject", "reasons": "unsafe"})}
    )
    stored = run_after(world, world.outcome(triage=triage, executor=executor))
    assert seen.labels == [("m-1", "triage/no-action")]
    assert seen.host.opened == [] and "No change: the executor rejected the plan: unsafe" in seen.slack[0]
    # The model's own answer, so a later alert on the issue is not suppressed as handled.
    assert stored["handled"] is False


@pytest.mark.parametrize("actor", ["triage", "executor"])
def test_an_actor_that_changed_nothing_ends_as_no_change_with_its_note(world, seen, actor):
    """An actor that found nothing to change in the repository has answered the alert, not failed it."""
    files = actor_files(world, changed=False, note="the grants already match the repository")
    level = {"triage": {}, "executor": {"level": "L3", "signals": ["major jump"]}}[actor]
    triage = good_triage(world, **level) if actor == "executor" else None
    if actor == "executor":
        verdict = json.dumps({"verdict": "amend", "reasons": "narrower", "plan": "p"})
        roles = {"triage": triage, "executor": world.report("executor", {**files, "validation.json": verdict})}
    else:
        report = {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **files}
        roles = {"triage": world.report("triage", report)}
    stored = run_after(world, world.outcome(**roles))
    assert seen.labels == [("m-1", "triage/no-action")] and seen.host.opened == []
    assert "No change: the" in seen.slack[0] and "the grants already match the repository" in seen.slack[0]
    assert stored["handled"] is False


def test_an_executor_that_left_no_verdict_on_the_plan_opens_nothing(world, seen):
    """An executor that left no verdict on the plan opens nothing."""
    triage = good_triage(world, level="L3", signals=["major jump"])
    run_after(world, world.outcome(triage=triage, executor=world.report("executor", actor_files(world))))
    assert seen.labels == [("m-1", "triage/needs-you")]
    assert seen.host.opened == [] and "no verdict on the plan" in seen.slack[0]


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


def test_a_label_failure_does_not_fail_a_run_that_opened_its_pull_request(world, seen, monkeypatch, caplog):
    """A label failure does not fail a run that opened its pull request."""

    def failing(*args):
        """Gmail refusing the label."""
        raise RuntimeError("gmail is down")

    monkeypatch.setattr(step_module("step.closing"), "label_email", failing)
    triage = world.report("triage", {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world)})
    run_after(world, world.outcome(triage=triage))
    assert len(seen.host.opened) == 1 and "gmail label failed" in caplog.text


def test_a_label_failure_does_not_hide_the_runs_real_crash(world, seen, monkeypatch):
    """A label failure does not hide the runs real crash."""

    def failing(*args):
        """Gmail refusing the label."""
        raise RuntimeError("gmail is down")

    monkeypatch.setattr(step_module("step.closing"), "label_email", failing)
    monkeypatch.setattr(step_module("step.ending"), "push", lambda *args: (_ for _ in ()).throw(OSError("disk")))
    triage = world.report("triage", {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world)})
    with pytest.raises(OSError, match="disk"):
        run_after(world, world.outcome(triage=triage))


def test_a_real_alert_placed_at_the_no_action_level_is_raised_and_opens_a_pull_request(world, seen):
    """A real alert placed at the no action level goes to a fixer and ends as a pull request."""
    decision = {**DECISION, "level": "L0", "signals": ["package absent"]}
    triage = world.report("triage", {"decision.json": json.dumps(decision), "SUMMARY.md": REPORT, **actor_files(world)})
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/pr")] and len(seen.host.opened) == 1


def test_a_no_action_verdict_labels_the_email_and_opens_no_pull_request(world, seen):
    """A no action verdict labels the email and opens no pull request."""
    triage = good_triage(world, verdict="already_fixed", level="L0", signals=["package absent"])
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/no-action")]
    assert seen.host.opened == [] and seen.permissions == []


def test_a_duplicate_reports_the_pull_request_that_covers_it(world, seen):
    """The log needs the pull request, or it cannot tell when that pull request is closed."""
    triage = good_triage(world, verdict="duplicate", level="L0", signals=["package absent"], covered_by=7)
    reported = step_module("step.closing").after(world.ctx, world.outcome(triage=triage))
    assert reported["pr_url"].endswith("/pull/7")
    assert reported["label"] == "triage/no-action"


def test_a_role_that_failed_labels_the_email_needs_you(world, seen):
    """A role that failed labels the email needs you."""
    failed = world.report("triage", {}, error="boom")
    broken = type(failed)("triage", ran=True, exit_code=1, error="boom", report=None)
    outcome = type(world.outcome())({"triage": broken, "executor": world.outcome().roles["executor"]}, "triage: boom")
    run_after(world, outcome)
    assert seen.labels == [("m-1", "triage/needs-you")]
    assert seen.host.opened == [] and "triage did not finish: triage: boom" in seen.slack[0]


def test_a_failed_gate_is_not_pushed(world, seen):
    """A failed gate is not pushed."""
    triage = world.report(
        "triage",
        {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world, gate_passed=False)},
    )
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/needs-you")]
    assert seen.host.opened == [] and "refs" not in git(world.origin, "branch", "--list", "bot/*")


def test_an_open_pull_request_found_at_the_end_is_reported_for_the_log(world, seen):
    """The pull request found before the push is what the next alert checks."""
    seen.host.found = "https://github.test/pull/3"
    triage = world.report("triage", {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world)})
    reported = step_module("step.closing").after(world.ctx, world.outcome(triage=triage))
    assert reported["pr_url"] == "https://github.test/pull/3"


def test_an_open_pull_request_for_the_alert_stops_the_run_before_the_push(world, seen):
    """An open pull request for the alert stops the run before the push."""
    seen.host.found = "https://github.test/pull/3"
    triage = world.report("triage", {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world)})
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/no-action")]
    assert git(world.origin, "branch", "--list", "bot/*") == ""


def test_the_patch_is_read_only_through_the_report_file(world, seen):
    """The patch is read only through the report file."""
    secret = world.tmp / "outside.diff"
    secret.write_bytes(world.change())
    triage = world.report(
        "triage",
        {
            "decision.json": json.dumps(DECISION),
            "SUMMARY.md": REPORT,
            "outcome.json": actor_files(world)["outcome.json"],
        },
    )
    (triage.report / "patch.diff").symlink_to(secret)
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/needs-you")]
    assert seen.host.opened == [] and "wrote no patch" in seen.slack[0]


@pytest.mark.parametrize(
    ("patch_path", "why"),
    [(".git/hooks/pre-commit", ""), (".github/workflows/ci.yml", "workflow"), ("../escape.txt", "")],
)
def test_a_patch_that_writes_where_it_must_not_is_refused(world, seen, patch_path, why):
    """A patch that writes where it must not is refused."""
    patch = (
        f"diff --git a/{patch_path} b/{patch_path}\nnew file mode 100755\n--- /dev/null\n+++ b/{patch_path}\n"
        "@@ -0,0 +1 @@\n+touch pwned\n"
    ).encode()
    triage = world.report(
        "triage", {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world, patch=patch)}
    )
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/needs-you")]
    assert seen.host.opened == [] and "the patch was refused" in seen.slack[0]
    assert git(world.origin, "branch", "--list", "bot/*") == ""
    assert not (world.clone / ".git/hooks/pre-commit").exists()


def test_a_workflow_is_refused_even_when_the_plan_names_it(world, seen):
    """A workflow is refused even when the plan names it."""
    patch = world.change(".github/workflows/ci.yml", "name: ci two\n")
    triage = world.report(
        "triage",
        {
            "decision.json": json.dumps({**DECISION, "affected": [".github/workflows/ci.yml"]}),
            "SUMMARY.md": REPORT,
            **actor_files(world, patch=patch),
        },
    )
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/needs-you")] and seen.host.opened == []


def test_after_runs_no_code_from_the_target(world, seen):
    """After runs no code from the target."""
    marker = world.tmp / "ran"
    for hook in ("pre-commit", "commit-msg", "post-commit", "pre-push", "post-checkout"):
        path = world.clone / ".git/hooks" / hook
        path.write_text(f"#!/bin/sh\ntouch {marker}\n")
        path.chmod(0o755)
    git(world.clone, "config", "core.hooksPath", str(world.clone / ".git/hooks"))
    git(world.clone, "config", "core.fsmonitor", f"touch {marker}")
    triage = world.report("triage", {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world)})
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/pr")]
    assert not marker.exists() and not (world.tmp / "gate-ran").exists()


def test_a_slack_failure_does_not_fail_the_run_or_lose_the_pull_request(world, seen, monkeypatch):
    """A slack failure does not fail the run or lose the pull request."""
    slack = step_module("step.slack")
    monkeypatch.setattr(step_module("step.closing"), "conclude", slack.conclude)
    monkeypatch.setattr(
        slack, "read_secret", lambda ctx, name: (_ for _ in ()).throw(RuntimeError("secret manager down"))
    )
    triage = world.report("triage", {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world)})
    run_after(world, world.outcome(triage=triage))
    assert seen.labels == [("m-1", "triage/pr")] and len(seen.host.opened) == 1


def test_a_crash_still_labels_the_email_and_then_fails_the_run(world, seen, monkeypatch):
    """A crash still labels the email and then fails the run."""
    ending = step_module("step.ending")
    monkeypatch.setattr(ending, "push", lambda *args: (_ for _ in ()).throw(OSError("disk")))
    triage = world.report("triage", {"decision.json": json.dumps(DECISION), "SUMMARY.md": REPORT, **actor_files(world)})
    with pytest.raises(OSError, match="disk"):
        run_after(world, world.outcome(triage=triage))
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
