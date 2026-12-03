"""The end of an actor's work: `publish` commits as the signed-in account, pushes through the target's hook
and opens the pull request; `report` records how the review rounds ended."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import alert_triage.execute.finish as finish_module
import pytest
from alert_triage.execute.finish import NO_SIGN_IN, Outcome, main, publish, report
from alert_triage.execute.worktree import git
from alert_triage.layout import OUTCOME
from alert_triage.targets import load_target
from at_support import GRAPH

BRANCH = "bot/aikido-1"
URL = "https://github.com/davidbzyk/general-environments/pull/7"


class FakeGh:
    """`gh` as the role's login answers it: signed in, no pull request open until one is created."""

    def __init__(self) -> None:
        """Start signed in, with nothing open."""
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.signed_in = True
        self.open_url = ""
        self.open_body = ""
        #: Bodies by the URL a `pr view` asks for; `open_body` answers any other URL.
        self.bodies: dict[str, str] = {}
        self.body_fail = ""
        self.edit_fail = ""
        self.draft = False
        self.pr_state = "OPEN"
        self.merge_state = "CLEAN"
        self.threads_open = 0
        self.thread_rest: list[dict[str, object]] = []
        self.check_rest: list[dict[str, object]] = []
        self.oid = "abc"
        self.oid_rest = "abc"
        self.merge_state_rest: str | None = None
        self.checks: list[dict[str, object]] = [
            {"__typename": "CheckRun", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "CheckRun", "name": "CodeRabbit", "status": "COMPLETED", "conclusion": "NEUTRAL"},
            {
                "__typename": "CheckRun",
                "name": "Aikido Security: check code",
                "status": "COMPLETED",
                "conclusion": "SKIPPED",
            },
            {"__typename": "StatusContext", "context": "Devin Review", "state": "SUCCESS"},
        ]
        self.threads_more = False
        self.checks_more = False
        self.gate_fail = ""
        self.gate_errors = False

    def __call__(self, repo, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        """Record the call and answer it the way `gh` prints."""
        self.calls.append((args, stdin))
        if args[:2] == ("auth", "status"):
            return subprocess.CompletedProcess(args, 0 if self.signed_in else 1, "", "")
        if args[:2] == ("pr", "view"):
            if "--json" in args and "body" in args:
                asked = args[args.index("--json") + 1]
                plain = asked == "body" and "-q" in args
                url = next((arg for arg in args if arg.startswith("https://")), "")
                body = self.bodies.get(url, self.open_body)
                return subprocess.CompletedProcess(
                    args,
                    0 if not self.body_fail else 1,
                    body + "\n" if plain else json.dumps({"body": body}),
                    self.body_fail,
                )
            return subprocess.CompletedProcess(args, 0 if self.open_url else 1, self.open_url + "\n", "")
        if args[:2] == ("pr", "edit") and self.edit_fail:
            return subprocess.CompletedProcess(args, 1, "", self.edit_fail)
        if args[:2] == ("api", "graphql"):
            if self.gate_fail:
                return subprocess.CompletedProcess(args, 1, "", self.gate_fail)
            body = self._gate_json()
            if self.gate_errors:
                payload = json.loads(body)
                payload["errors"] = [{"message": "partial"}]
                body = json.dumps(payload)
            return subprocess.CompletedProcess(args, 0, body, "")
        return subprocess.CompletedProcess(args, 0, f"Creating pull request\n{URL}\n", "")

    def _gate_json(self) -> str:
        """One page of the review-state read. A cursor asks for the rest of that list."""
        args = self.calls[-1][0]
        thread_after = next((arg.split("=", 1)[1] for arg in args if arg.startswith("threadAfter=")), None)
        check_after = next((arg.split("=", 1)[1] for arg in args if arg.startswith("checkAfter=")), None)
        if thread_after:
            threads, threads_more, thread_cursor = self.thread_rest, False, None
        else:
            threads = [{"isResolved": False}] * self.threads_open
            threads_more = bool(self.thread_rest) or self.threads_more
            thread_cursor = "threads-2" if threads_more else None
        if check_after:
            checks, checks_more, check_cursor = self.check_rest, False, None
        else:
            checks, checks_more = self.checks, bool(self.check_rest) or self.checks_more
            check_cursor = "checks-2" if checks_more else None
        rollup = {"contexts": {"pageInfo": {"hasNextPage": checks_more, "endCursor": check_cursor}, "nodes": checks}}
        pull = {
            "state": self.pr_state,
            "isDraft": self.draft,
            "mergeStateStatus": self.merge_state_rest
            if (thread_after or check_after) and self.merge_state_rest is not None
            else self.merge_state,
            "reviewThreads": {"pageInfo": {"hasNextPage": threads_more, "endCursor": thread_cursor}, "nodes": threads},
            "commits": {
                "nodes": [
                    {
                        "commit": {
                            "oid": self.oid_rest if (thread_after or check_after) else self.oid,
                            "statusCheckRollup": rollup,
                        }
                    }
                ]
            },
        }
        return json.dumps({"data": {"repository": {"pullRequest": pull}}})

    def created(self) -> list[str | None]:
        """The bodies of the pull requests created."""
        return [stdin for args, stdin in self.calls if args[:2] == ("pr", "create")]


@pytest.fixture
def gh(monkeypatch) -> FakeGh:
    """The fake `gh` the commands run."""
    fake = FakeGh()
    monkeypatch.setattr(finish_module, "_gh", fake)
    return fake


@pytest.fixture
def target(run_dir):
    """The general-environments row with a pre-push hook outside the clone, as `core.hooksPath` finds it."""
    hook = run_dir / "hooks/pre-push"
    hook.parent.mkdir()
    hook.write_text(f"#!/bin/sh\ntouch {run_dir}/gate-ran\n")
    hook.chmod(0o755)
    # The row's own setup is the image's Postgres starter; the gate-setup test sets its own.
    return replace(load_target(GRAPH / "targets/general-environments.toml"), pre_push_hook=str(hook), gate_setup=())


def publish_in(repo, run_dir, target, *, note="", body="## Summary\n\nbody\n"):
    """Run `publish` on the repo with the test branch, title and body, writing into the run folder's `out`."""
    return publish(
        repo, run_dir / "out", target=target, branch=BRANCH, title="Fix: a", body=body,
        note=note, log=run_dir / "work/push.log",
    )  # fmt: skip


def origin_has_branch(repo) -> bool:
    """Whether the clone's origin holds the test branch."""
    origin = git(repo, "remote", "get-url", "origin")
    return (
        subprocess.run(["git", "-C", origin, "rev-parse", "--verify", "-q", BRANCH], capture_output=True).returncode
        == 0
    )


def test_a_change_is_pushed_through_the_hook_and_opened_as_a_pull_request(repo, run_dir, target, signed_in, gh):
    """The commit names the signed-in account, the gate runs on the push, and the body opens the pull request."""
    (repo / "a.txt").write_text("fixed\n")
    outcome = publish_in(repo, run_dir, target)
    assert (outcome.state, outcome.pr_url, outcome.branch) == ("opened", URL, BRANCH)
    assert (run_dir / "gate-ran").exists() and origin_has_branch(repo)
    assert git(repo, "log", "-1", "--format=%an") == "Octo Cat"
    assert gh.created() == ["## Summary\n\nbody\n"]
    assert Outcome.model_validate_json((run_dir / "out/outcome.json").read_text()) == outcome


def test_every_later_push_in_the_rounds_runs_the_same_hook(repo, run_dir, target, signed_in, gh):
    """`publish` keeps the hook in the clone's config, so a plain `git push` of a review fix is gated too."""
    (repo / "a.txt").write_text("fixed\n")
    publish_in(repo, run_dir, target)
    assert git(repo, "config", "core.hooksPath") == str(run_dir / "hooks")


def test_publish_forwards_corepack_home_to_the_pre_push_hook(tmp_path, target, gh, monkeypatch):
    """`finish.publish` forwards `COREPACK_HOME` so the pre-push gate uses the image's shared pnpm cache."""
    seen_envs: list[dict[str, str]] = []
    monkeypatch.setenv("COREPACK_HOME", "/opt/corepack")
    monkeypatch.setenv("GE_UNRELATED_SECRET", "ignore-me")
    monkeypatch.setattr(finish_module, "git", lambda *args, **kwargs: "1")
    monkeypatch.setattr(finish_module, "commit_all", lambda *args, **kwargs: None)
    monkeypatch.setattr(finish_module, "_open_pull_request", lambda *args, **kwargs: URL)
    monkeypatch.setattr(
        finish_module,
        "run_streamed",
        lambda argv, *, cwd, env, out_log, out: seen_envs.append(dict(env)) or 0,
    )
    outcome = publish(
        tmp_path / "repo",
        tmp_path / "out",
        target=target,
        branch=BRANCH,
        title="Fix: a",
        body="## Summary\n\nbody\n",
        note="",
        log=tmp_path / "work/push.log",
    )
    assert outcome.state == "opened"
    assert seen_envs and seen_envs[-1]["COREPACK_HOME"] == "/opt/corepack"
    assert "GE_UNRELATED_SECRET" not in seen_envs[-1]


def test_publish_forwards_uv_python_install_dir_to_the_pre_push_hook(tmp_path, target, gh, monkeypatch):
    """`finish.publish` forwards `UV_PYTHON_INSTALL_DIR` so the gate uses pre-installed Python."""
    seen_envs: list[dict[str, str]] = []
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", "/opt/uv-python")
    monkeypatch.setenv("GE_UNRELATED_SECRET", "ignore-me")
    monkeypatch.setattr(finish_module, "git", lambda *args, **kwargs: "1")
    monkeypatch.setattr(finish_module, "commit_all", lambda *args, **kwargs: None)
    monkeypatch.setattr(finish_module, "_open_pull_request", lambda *args, **kwargs: URL)
    monkeypatch.setattr(
        finish_module,
        "run_streamed",
        lambda argv, *, cwd, env, out_log, out: seen_envs.append(dict(env)) or 0,
    )
    outcome = publish(
        tmp_path / "repo",
        tmp_path / "out",
        target=target,
        branch=BRANCH,
        title="Fix: a",
        body="## Summary\n\nbody\n",
        note="",
        log=tmp_path / "work/push.log",
    )
    assert outcome.state == "opened"
    assert seen_envs and seen_envs[-1]["UV_PYTHON_INSTALL_DIR"] == "/opt/uv-python"
    assert "GE_UNRELATED_SECRET" not in seen_envs[-1]


def test_a_failing_gate_pushes_nothing_and_says_what_it_printed(repo, run_dir, target, signed_in, gh):
    """The gate's last lines come back so the actor can fix them and publish again."""
    hook = run_dir / "hooks/pre-push"
    hook.write_text("#!/bin/sh\necho 'ruff: 2 errors'\nexit 1\n")
    (repo / "a.txt").write_text("fixed\n")
    outcome = publish_in(repo, run_dir, target)
    assert outcome.state == "needs_you" and "ruff: 2 errors" in outcome.note
    assert not origin_has_branch(repo) and gh.created() == []


def test_without_a_github_sign_in_nothing_is_pushed(repo, run_dir, target, signed_in, gh):
    """No sign-in on the card means the run asks for one instead of failing a push."""
    gh.signed_in = False
    (repo / "a.txt").write_text("fixed\n")
    outcome = publish_in(repo, run_dir, target)
    assert (outcome.state, outcome.note) == ("needs_you", NO_SIGN_IN)
    assert not origin_has_branch(repo)


def test_a_pull_request_already_open_for_the_branch_is_kept(repo, run_dir, target, signed_in, gh):
    """Publishing again after a failed gate finds the pull request it opened, and opens no second one."""
    gh.open_url = URL
    (repo / "a.txt").write_text("fixed\n")
    assert publish_in(repo, run_dir, target).pr_url == URL
    assert gh.created() == []


def test_a_target_without_a_hook_pushes_with_no_gate(repo, run_dir, target, signed_in, gh):
    """A hook left in the clone does not run when the target row names none."""
    planted = repo / ".git/hooks/pre-push"
    planted.write_text(f"#!/bin/sh\ntouch {run_dir}/planted-ran\nexit 1\n")
    planted.chmod(0o755)
    (repo / "a.txt").write_text("fixed\n")
    outcome = publish_in(repo, run_dir, replace(target, pre_push_hook=""))
    assert outcome.state == "opened" and not (run_dir / "planted-ran").exists()


def test_nothing_changed_pushes_nothing_and_masks_the_note(repo, run_dir, target, signed_in, gh):
    """An empty change is the actor's answer; its note is masked like every outcome."""
    leaked = "ghp_" + "a1B2c3D4" * 5
    outcome = publish_in(repo, run_dir, target, note=f"held back by the age rule {leaked}")
    assert outcome.state == "no_change" and not origin_has_branch(repo)
    assert leaked not in (run_dir / "out/outcome.json").read_text()


def test_publish_appends_the_error_group_the_run_read(repo, run_dir, target, signed_in, gh):
    """The deploy resolves only the group code recorded; the actor's body cannot choose it."""
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/abc123": {"group": {"id": "abc123"}}}))
    (repo / "a.txt").write_text("fixed\n")

    publish_in(repo, run_dir, target)

    assert gh.created()[-1].endswith("\n\nError-Group: projects/p/groups/abc123\n")


def test_publish_ignores_malformed_or_ambiguous_evidence(repo, run_dir, target, signed_in, gh):
    """A broken evidence file is no marker; two groups are ambiguous, not the first one."""
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text("{not json")
    (repo / "a.txt").write_text("fixed\n")
    publish_in(repo, run_dir, target)
    assert gh.created()[-1] == "## Summary\n\nbody\n"

    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/a": {}, "projects/p/groups/b": {}}))
    (repo / "a.txt").write_text("fixed again\n")
    publish_in(repo, run_dir, target)
    assert gh.created()[-1] == "## Summary\n\nbody\n"


def test_publish_removes_body_supplied_markers(repo, run_dir, target, signed_in, gh):
    """The PR body can quote alert text; only the code-written evidence marker survives."""
    (repo / "a.txt").write_text("fixed\n")
    publish_in(
        repo,
        run_dir,
        target,
        body="one\n\nError-Group: projects/p/groups/forged\n\ntwo\n",
    )
    assert "forged" not in gh.created()[-1]
    assert "Error-Group:" not in gh.created()[-1]
    assert gh.created()[-1] == "one\n\ntwo\n"
    (repo / "a.txt").write_text("fixed twice\n")
    publish_in(repo, run_dir, target, body="before\nError-Group: projects/p/groups/forged\nafter\n")
    assert gh.created()[-1] == "before\nafter\n"
    (repo / "a.txt").write_text("fixed three\n")
    publish_in(repo, run_dir, target, body="```\na\n\n\nb\n```\n")
    assert gh.created()[-1] == "```\na\n\n\nb\n```\n"


def test_publish_puts_the_marker_on_an_already_open_pull_request(repo, run_dir, target, signed_in, gh):
    """A run that reuses an open PR updates its body with the current code-owned marker."""
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/abc123": {}}))
    (repo / "a.txt").write_text("fixed\n")
    gh.open_url = URL
    gh.open_body = "## Existing\n\nkeep this text\n"
    publish_in(repo, run_dir, target)
    edited = [stdin for args, stdin in gh.calls if args[:2] == ("pr", "edit")]
    assert edited and "Error-Group: projects/p/groups/abc123" in edited[-1]
    assert "keep this text" in edited[-1]
    gh.open_body = "## Existing\n\nkeep this text\n\nError-Group: projects/p/groups/old\n"
    (repo / "a.txt").write_text("fixed again\n")
    publish_in(repo, run_dir, target)
    edited = [stdin for args, stdin in gh.calls if args[:2] == ("pr", "edit")]
    assert "old" not in edited[-1] and "keep this text" in edited[-1]


def test_an_open_pr_keeps_a_marker_like_line_in_prose(repo, run_dir, target, signed_in, gh):
    """Only the trailing marker is the deploy's; a reproduction snippet keeps its text."""
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/abc123": {}}))
    (repo / "a.txt").write_text("fixed\n")
    gh.open_url = URL
    gh.open_body = "## Existing\n\n```\nError-Group: none in preview\n```\n\nError-Group: projects/p/groups/old\n"
    publish_in(repo, run_dir, target)
    edited = [stdin for args, stdin in gh.calls if args[:2] == ("pr", "edit")]
    assert "Error-Group: none in preview" in edited[-1]
    assert "projects/p/groups/old" not in edited[-1]
    assert edited[-1].rstrip().endswith("Error-Group: projects/p/groups/abc123")


def test_an_open_pr_keeps_trailing_prose_that_is_not_a_group(repo, run_dir, target, signed_in, gh):
    """Only a real group trailer is removed; trailing prose keeps its text."""
    (repo / "a.txt").write_text("fixed\n")
    gh.open_url = URL
    gh.open_body = "## Existing\n\nDiagnostic output:\nError-Group: none in preview\n"
    outcome = publish_in(repo, run_dir, target)
    assert outcome.state == "opened" and outcome.pr_url == URL
    assert not [args for args, _ in gh.calls if args[:2] == ("pr", "edit")]


def test_an_open_pr_with_no_new_marker_drops_only_the_trailing_trailer(repo, run_dir, target, signed_in, gh):
    """A run that names no group clears the old trailer, so deploy resolves nothing stale."""
    (repo / "a.txt").write_text("fixed\n")
    gh.open_url = URL
    gh.open_body = (
        "## Existing\n\n```\nError-Group: projects/p/groups/quoted\n```\n\nError-Group: projects/p/groups/old\n"
    )
    outcome = publish_in(repo, run_dir, target)
    assert outcome.state == "opened" and outcome.pr_url == URL
    edited = [stdin for args, stdin in gh.calls if args[:2] == ("pr", "edit")]
    assert edited
    assert "projects/p/groups/quoted" in edited[-1]
    assert "projects/p/groups/old" not in edited[-1]
    # A trailer with trailing spaces is still code-owned.
    before = len([args for args, _ in gh.calls if args[:2] == ("pr", "edit")])
    gh.open_body = "## Existing\n\nError-Group: projects/p/groups/old   \n \n"
    (repo / "a.txt").write_text("fixed twice\n")
    publish_in(repo, run_dir, target)
    edited = [stdin for args, stdin in gh.calls if args[:2] == ("pr", "edit")]
    assert len(edited) == before + 1
    assert "projects/p/groups/old" not in edited[-1]


def test_an_open_pr_read_failure_keeps_the_url(repo, run_dir, target, signed_in, gh):
    """A body that cannot be read leaves the run needing the user, but the PR URL is known."""
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/abc123": {}}))
    (repo / "a.txt").write_text("fixed\n")
    gh.open_url = URL
    gh.body_fail = "HTTP 502"
    outcome = publish_in(repo, run_dir, target)
    assert outcome.state == "needs_you" and outcome.pr_url == URL
    assert "gh pr view body failed" in outcome.note and "HTTP 502" in outcome.note


def test_an_open_pr_edit_failure_keeps_the_url(repo, run_dir, target, signed_in, gh):
    """A failed edit also keeps the opened PR's URL in the needs_you outcome."""
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/abc123": {}}))
    (repo / "a.txt").write_text("fixed\n")
    gh.open_url = URL
    gh.edit_fail = "HTTP 422"
    outcome = publish_in(repo, run_dir, target)
    assert outcome.state == "needs_you" and outcome.pr_url == URL
    assert "gh pr edit failed" in outcome.note and "HTTP 422" in outcome.note


def test_publish_appends_no_marker_for_no_or_many_groups(repo, run_dir, target, signed_in, gh):
    """No evidence, or evidence of more than one group, leaves the body alone."""
    (repo / "a.txt").write_text("fixed\n")
    publish_in(repo, run_dir, target)
    assert gh.created()[-1] == "## Summary\n\nbody\n"


def test_report_records_how_the_rounds_ended_on_the_published_pull_request(repo, run_dir, target, signed_in, gh):
    """`report` keeps the branch and pull request `publish` wrote, and adds the state and rounds."""
    (repo / "a.txt").write_text("fixed\n")
    publish_in(repo, run_dir, target)
    done = report(run_dir / "out", state="ready", rounds=3, note="")
    assert (done.state, done.rounds, done.pr_url, done.branch) == ("ready", 3, URL, BRANCH)


@pytest.mark.parametrize("case", ["thread", "pending", "draft", "failed", "dirty"])
def test_ready_is_needs_you_when_a_thread_is_open_a_check_is_pending_or_the_pr_is_draft(run_dir, gh, case):
    """A ready claim becomes needs_you, naming the blocker, for an open thread, a pending or
    failed check, a draft, or a merge state other than CLEAN."""
    from alert_triage.execute.finish import Outcome, _write

    if case == "thread":
        gh.threads_open = 1
    elif case == "pending":
        gh.checks = [{"__typename": "CheckRun", "name": "review", "status": "IN_PROGRESS", "conclusion": None}]
    elif case == "draft":
        gh.draft = True
        gh.merge_state = "DRAFT"
    elif case == "failed":
        gh.checks = [{"__typename": "CheckRun", "name": "review", "status": "COMPLETED", "conclusion": "FAILURE"}]
    else:
        gh.merge_state = "DIRTY"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    done = report(run_dir / "out", state="ready", rounds=2, note="claimed")
    assert done.state == "needs_you"
    assert (done.pr_url, done.rounds) == (URL, 2)
    expected = {
        "thread": "1 review thread is still open",
        "pending": "check review is pending",
        "draft": "the pull request is a draft",
        "failed": "check review failed",
        "dirty": "the pull request's merge state is DIRTY",
    }[case]
    assert expected in done.note
    assert len([args for args, _ in gh.calls if args[:2] == ("api", "graphql")]) == 1


def test_a_blocked_ready_can_be_reported_again_once_the_head_is_clear(run_dir, gh):
    """A readiness block is not a failed publish: clearing the thread lets the next ready through."""
    from alert_triage.execute.finish import Outcome, _write

    gh.threads_open = 1
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    blocked = report(run_dir / "out", state="ready", rounds=1, note="claimed")
    assert blocked.state == "needs_you" and blocked.ready_blocked
    gh.threads_open = 0
    again = report(run_dir / "out", state="ready", rounds=2, note="")
    assert again.state == "ready" and not again.ready_blocked


def test_a_closed_pull_request_is_needs_you(run_dir, gh):
    """A closed pull request can still be CLEAN; ready names that it is not open."""
    from alert_triage.execute.finish import Outcome, _write

    gh.pr_state = "CLOSED"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    done = report(run_dir / "out", state="ready", rounds=1, note="")
    assert done.state == "needs_you" and "CLOSED" in done.note


def test_an_open_thread_on_a_later_page_is_needs_you_and_a_clear_later_page_is_ready(run_dir, gh):
    """Another page is read. An open thread there blocks ready; a resolved page does not."""
    from alert_triage.execute.finish import Outcome, _write

    gh.thread_rest = [{"isResolved": False}]
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    blocked = report(run_dir / "out", state="ready", rounds=1, note="")
    assert blocked.state == "needs_you" and "still open" in blocked.note
    gh.thread_rest = [{"isResolved": True}]
    again = report(run_dir / "out", state="ready", rounds=2, note="")
    assert again.state == "ready"


@pytest.mark.parametrize("status", ["FAILURE", "ERROR", "PENDING"])
def test_a_failing_or_pending_status_context_is_needs_you(run_dir, gh, status):
    """A classic commit status blocks ready when it failed or has not finished."""
    from alert_triage.execute.finish import Outcome, _write

    gh.checks = [{"__typename": "StatusContext", "context": "ci", "state": status}]
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    done = report(run_dir / "out", state="ready", rounds=1, note="")
    assert done.state == "needs_you" and "ci" in done.note


def test_a_failing_check_on_a_later_page_is_needs_you(run_dir, gh):
    """A failed check past the first page blocks ready."""
    from alert_triage.execute.finish import Outcome, _write

    gh.check_rest = [{"__typename": "CheckRun", "name": "late", "status": "COMPLETED", "conclusion": "FAILURE"}]
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    done = report(run_dir / "out", state="ready", rounds=1, note="")
    assert done.state == "needs_you" and "check late failed" in done.note


def test_a_head_that_moves_during_the_read_is_needs_you(run_dir, gh):
    """A push between pages is a failed read, not a ready claim on the old checks."""
    from alert_triage.execute.finish import Outcome, _write

    gh.thread_rest = [{"isResolved": True}]
    gh.oid_rest = "def"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    done = report(run_dir / "out", state="ready", rounds=1, note="")
    assert done.state == "needs_you" and "head moved" in done.note


def test_a_merge_state_that_changes_during_the_read_is_needs_you(run_dir, gh):
    """A merge state that changes between pages is named as the pull request changing, not a new head."""
    from alert_triage.execute.finish import Outcome, _write

    gh.thread_rest = [{"isResolved": True}]
    gh.merge_state_rest = "BEHIND"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    done = report(run_dir / "out", state="ready", rounds=1, note="")
    assert done.state == "needs_you" and "state changed" in done.note


def test_the_review_state_read_names_this_pull_request(run_dir, gh):
    """The read asks for this pull request's state, threads and checks."""
    from alert_triage.execute.finish import Outcome, _write

    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    assert report(run_dir / "out", state="ready", rounds=1, note="").state == "ready"
    args = next(call for call, _ in gh.calls if call[:2] == ("api", "graphql"))
    query = next(arg for arg in args if arg.startswith("query="))
    assert "state" in query and "reviewThreads" in query and "statusCheckRollup" in query and "oid" in query
    assert "number=7" in args


def test_a_graphql_error_beside_a_clean_pull_request_is_needs_you(run_dir, gh):
    """A clean-looking page that also carries GraphQL errors is a failed read."""
    from alert_triage.execute.finish import Outcome, _write

    gh.gate_errors = True
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    done = report(run_dir / "out", state="ready", rounds=1, note="")
    assert done.state == "needs_you" and "could not be read" in done.note


def test_a_failed_review_state_read_is_needs_you(run_dir, gh):
    """A ready claim whose one GitHub read fails is needs_you naming that read."""
    from alert_triage.execute.finish import Outcome, _write

    gh.gate_fail = "HTTP 502"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    done = report(run_dir / "out", state="ready", rounds=1, note="claimed")
    assert done.state == "needs_you" and "HTTP 502" in done.note


def test_ready_needs_a_published_pull_request(run_dir):
    """A session that never published cannot call anything ready; it can still say it needs you."""
    with pytest.raises(ValueError, match="publish"):
        report(run_dir / "out", state="ready", rounds=0, note="")
    assert main(["report", "--out", str(run_dir / "out"), "--state", "ready"]) == 2
    assert main(["report", "--out", str(run_dir / "out"), "--state", "needs-you", "--note", "stuck"]) == 0
    kept = json.loads((run_dir / "out/outcome.json").read_text())
    assert (kept["state"], kept["note"], kept["pr_url"]) == ("needs_you", "stuck", None)


def test_the_command_publishes_a_repository_by_its_target_row(repo, run_dir, signed_in, gh, monkeypatch):
    """The skill's command reads the target row (its gate setup included) and the body file the executor wrote."""
    bin_dir = run_dir / "bin"
    bin_dir.mkdir()
    starter = bin_dir / "start-test-postgres"
    starter.write_text(f"#!/bin/sh\ntouch {run_dir}/postgres-started\n")
    starter.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    (repo / "a.txt").write_text("fixed\n")
    body = run_dir / "pr-body.md"
    body.write_text("## Summary\n\nfrom the file\n")
    argv = ["publish", "--repo", str(repo), "--out", str(run_dir / "out"), "--target", "ge-smoke-target",
            "--branch", BRANCH, "--title", "Fix: a", "--body-file", str(body)]  # fmt: skip
    assert main(argv) == 0
    assert json.loads((run_dir / "out/outcome.json").read_text())["state"] == "opened"
    assert gh.created() == ["## Summary\n\nfrom the file\n"] and (run_dir / "postgres-started").exists()


def test_the_command_refuses_a_target_that_has_no_row(repo, run_dir):
    """A target name with no row under targets/ is refused before anything is committed."""
    body = run_dir / "b.md"
    body.write_text("x")
    with pytest.raises(FileNotFoundError):
        main(["publish", "--repo", str(repo), "--out", str(run_dir), "--target", "nowhere", "--branch", BRANCH,
              "--title", "t", "--body-file", str(body)])  # fmt: skip


def test_an_actor_that_committed_its_own_change_still_publishes_it(repo, run_dir, target, signed_in, gh):
    """A session commits before its headless review; a clean tree with commits ahead is a change, not none."""
    git(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "a.txt").write_text("fixed\n")
    git(repo, "commit", "-q", "-am", "Fix: a")
    outcome = publish_in(repo, run_dir, target)
    assert outcome.state == "opened" and origin_has_branch(repo)


def test_the_gate_setup_runs_before_the_push_and_a_failing_one_pushes_nothing(repo, run_dir, target, signed_in, gh):
    """The row's setup (the image's Postgres starter) runs in the clone first; its failure is the run's answer."""
    (repo / "a.txt").write_text("fixed\n")
    ready = replace(target, gate_setup=(f"touch {run_dir}/setup-ran",))
    assert publish_in(repo, run_dir, ready).state == "opened" and (run_dir / "setup-ran").exists()
    broken = replace(target, gate_setup=("sh -c 'echo no postgres; exit 3'",))
    (repo / "a.txt").write_text("fixed again\n")
    outcome = publish_in(repo, run_dir, broken)
    assert outcome.state == "needs_you" and "no postgres" in outcome.note and "gate setup" in outcome.note


def test_the_title_and_body_are_masked_before_they_reach_the_commit_and_pull_request(
    repo, run_dir, target, signed_in, gh
):
    """The body quotes the alert email; a credential in it is masked as every other outcome text is."""
    leaked = "ghp_" + "a1B2c3D4" * 5
    (repo / "a.txt").write_text("fixed\n")
    publish(
        repo, run_dir / "out", target=target, branch=BRANCH, title=f"Fix: {leaked}", body=f"alert said {leaked}\n",
        note="", log=run_dir / "work/push.log",
    )  # fmt: skip
    created = [(args, stdin) for args, stdin in gh.calls if args[:2] == ("pr", "create")]
    assert created and leaked not in str(created) and leaked not in git(repo, "log", "-1", "--format=%B")


def test_a_change_with_no_sign_in_asks_for_one_before_anything_is_committed(repo, run_dir, target, gh, monkeypatch):
    """With no sign-in `before` writes no `.gitconfig`, so a commit would fail for want of an identity;
    the run must end needs-you asking for a sign-in instead (Codex and Greptile, PR 1773)."""
    home = run_dir / "empty-home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n    useConfigOnly = true\n")  # a container's HOME: no identity
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.delenv("EMAIL", raising=False)
    gh.signed_in = False
    (repo / "a.txt").write_text("fixed\n")
    outcome = publish_in(repo, run_dir, target)
    assert (outcome.state, outcome.note) == ("needs_you", NO_SIGN_IN)
    assert git(repo, "status", "--porcelain")  # the change is left uncommitted for the next run


def test_start_continues_the_branch_an_earlier_run_pushed(repo, run_dir, signed_in):
    """Run again on an alert whose run opened a pull request: the executor's `finish start` puts its clone on
    that branch before it edits, so its publish fast-forwards the open PR (Codex and Greptile, PR 1773)."""
    git(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "a.txt").write_text("first run\n")
    git(repo, "commit", "-q", "-am", "first run")
    git(repo, "push", "-q", "origin", BRANCH)
    pushed = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", BRANCH)
    assert main(["start", "--repo", str(repo), "--target", "ge-smoke-target", "--branch", BRANCH]) == 0
    assert (git(repo, "branch", "--show-current"), git(repo, "rev-parse", "HEAD")) == (BRANCH, pushed)


def test_start_without_an_earlier_push_branches_from_the_default_branch(repo, run_dir):
    """A first run starts the bot branch from the default branch, as the fixer's worktree does."""
    assert main(["start", "--repo", str(repo), "--target", "ge-smoke-target", "--branch", BRANCH]) == 0
    assert git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/main")


def test_the_gate_setup_script_finds_runuser_under_the_sandbox_path():
    """A role's PATH is `SANDBOX_PATH` (no sbin), and Debian keeps `runuser` in /usr/sbin,
    so start-test-postgres must add sbin itself (github-actions review, PR 1773)."""
    from ge_core.plugin_exec import SANDBOX_PATH

    script = Path(__file__).resolve().parents[4] / "images" / "plugin-run" / "start-test-postgres.sh"
    lines = script.read_text().splitlines()
    setup = "\n".join(lines[: next(i for i, line in enumerate(lines) if line.startswith('if [ "$(id -u)"'))])
    done = subprocess.run(
        ["sh", "-c", setup + '\necho "$PATH"'], env={"PATH": SANDBOX_PATH}, capture_output=True, text=True, check=True
    )
    assert "/usr/sbin" in done.stdout.strip().split(":")


def test_a_recorded_subagent_review_passes_the_targets_receipt_check(repo, run_dir):
    """`finish review` writes the receipt general-environments' hook reads, so an actor's
    Sonnet 5.5 subagent review counts as rule 6's review (PR 1773)."""
    import importlib.util

    git(repo, "checkout", "-q", "-B", BRANCH)
    (repo / "fix.txt").write_text("fixed\n")
    git(repo, "add", "fix.txt")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "fix")
    findings = run_dir / "findings.json"
    findings.write_text('[{"file": "fix.txt", "summary": "fine"}]')

    args = ["review", "--repo", str(repo), "--target", "ge-smoke-target", "--model", "claude-sonnet-5-5"]
    assert main([*args, "--findings-file", str(findings)]) == 0

    checker = Path(__file__).resolve().parents[4] / "scripts" / "review_receipt.py"
    spec = importlib.util.spec_from_file_location("review_receipt", checker)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (receipt,) = (repo / ".review").glob("*.json")
    base = git(repo, "merge-base", "HEAD", "origin/main")
    assert module.reviewed_head(receipt, base) == (git(repo, "rev-parse", "HEAD"), "")


def test_a_failed_republish_keeps_the_pull_request_it_opened(repo, run_dir, target, gh, signed_in):
    """A review-round republish that fails the gate still names the pull request opened
    earlier, so the closing step can link it in the needs-you message (PR 1773 review)."""
    (repo / "fix.txt").write_text("fixed\n")
    assert publish_in(repo, run_dir, target).pr_url == URL
    gh.open_url = URL
    Path(target.pre_push_hook).write_text("#!/bin/sh\nexit 1\n")
    (repo / "fix.txt").write_text("fixed again\n")

    again = publish_in(repo, run_dir, target)

    assert (again.state, again.pr_url) == ("needs_you", URL)


def test_a_failed_pr_create_after_the_push_ends_needs_you(repo, run_dir, target, gh, signed_in, monkeypatch):
    """The branch is pushed but GitHub refuses `gh pr create`: the outcome says so and
    names the branch, so Run again continues it (PR 1773 review)."""
    real = gh.__call__

    def refuse(repo_, *args, stdin=None):  # noqa: ANN001, ANN202
        """Answer `pr create` with a GitHub error, everything else as before."""
        if args[:2] == ("pr", "create"):
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502: Bad Gateway")
        return real(repo_, *args, stdin=stdin)

    monkeypatch.setattr(finish_module, "_gh", refuse)
    (repo / "fix.txt").write_text("fixed\n")

    done = publish_in(repo, run_dir, target)

    assert (done.state, done.branch, done.pr_url) == ("needs_you", BRANCH, None)
    assert "502" in (done.note or "")
    assert Outcome.model_validate_json((run_dir / "out" / OUTCOME).read_text()).state == "needs_you"


def test_a_marker_only_failure_refuses_ready(repo, run_dir, target, signed_in, gh):
    """The fix is up but its group is not recorded, so ready waits for a republish."""
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/abc123": {}}))
    (repo / "fix.txt").write_text("fixed\n")
    gh.open_url = URL
    gh.edit_fail = "HTTP 422"
    assert publish_in(repo, run_dir, target).state == "needs_you"
    with pytest.raises(ValueError, match="marker was not updated"):
        report(run_dir / "out", state="ready", rounds=1, note="")


def test_ready_is_refused_when_the_pr_lacks_this_runs_marker(repo, run_dir, target, signed_in, gh):
    """A tampered outcome cannot claim ready: the PR body must carry the run's marker."""
    from alert_triage.execute.finish import Outcome, _write

    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/abc123": {}}))
    (repo / "fix.txt").write_text("fixed\n")
    gh.open_url = URL
    gh.open_body = "## Existing\n\nno marker here\n"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    with pytest.raises(ValueError, match="does not carry this run's Error-Group marker"):
        report(run_dir / "out", state="ready", rounds=1, note="")


def test_ready_accepts_the_marker_the_pr_carries(repo, run_dir, target, signed_in, gh):
    """A body ending in deploy's trailing marker lets a marked run be ready."""
    from alert_triage.execute.finish import Outcome, _write

    group = "projects/p/groups/abc123"
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({group: {"group": {"id": "abc123"}}}))
    gh.open_body = f"## Existing\n\nError-Group: {group}\n"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    outcome = report(run_dir / "out", state="ready", rounds=1, note="")
    assert outcome.state == "ready" and outcome.pr_url == URL


def test_ready_accepts_deploy_spacing_and_refuses_a_missing_blank_line(repo, run_dir, target, signed_in, gh):
    """Deploy's trailing shape allows spaces after the colon but needs the blank line."""
    from alert_triage.execute.finish import Outcome, _write

    group = "projects/p/groups/abc123"
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({group: {"group": {"id": "abc123"}}}))
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    gh.open_body = f"## Existing\n\nError-Group:  {group}\n"
    assert report(run_dir / "out", state="ready", rounds=1, note="").state == "ready"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    gh.open_body = f"## Existing\nError-Group: {group}\n"
    with pytest.raises(ValueError, match="does not carry this run's Error-Group marker"):
        report(run_dir / "out", state="ready", rounds=1, note="")


def test_the_marker_shape_matches_deploys():
    """finish's trailer regex is deploy's own shape, not a lookalike."""
    import importlib.util
    from pathlib import Path

    from alert_triage.execute.finish import TRAILING_MARKER

    spec = importlib.util.spec_from_file_location(
        "resolve_error_groups",
        Path(__file__).resolve().parents[4] / "scripts" / "resolve_error_groups.py",
    )
    assert spec is not None and spec.loader is not None
    resolve = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(resolve)

    assert TRAILING_MARKER.pattern == resolve.TRAILING.pattern
    for body, matched in (
        ("## x\n\nError-Group: projects/p/groups/g", True),
        ("## x\nError-Group: projects/p/groups/g", False),
        ("## x\n\nError-Group:  projects/p/groups/g", True),
        ("## x\r\n\r\nError-Group: projects/p/groups/g", False),
    ):
        assert bool(TRAILING_MARKER.search(body)) is matched, body


def test_a_lone_marker_body_is_replaced_on_republish(repo, run_dir, target, signed_in, gh):
    """A body that is only an old marker is still the deploy's and gets replaced."""
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/new": {}}))
    (repo / "a.txt").write_text("fixed\n")
    gh.open_url = URL
    gh.open_body = "Error-Group: projects/p/groups/old"
    publish_in(repo, run_dir, target)
    edited = [stdin for args, stdin in gh.calls if args[:2] == ("pr", "edit")]
    assert edited and "projects/p/groups/old" not in edited[-1]
    assert edited[-1].rstrip().endswith("projects/p/groups/new")


def test_ready_reports_a_body_read_failure_not_a_missing_marker(repo, run_dir, target, signed_in, gh):
    """A transient gh failure is named as such, not as a missing marker."""
    from alert_triage.execute.finish import Outcome, _write

    group = "projects/p/groups/abc123"
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({group: {"group": {"id": "abc123"}}}))
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    gh.body_fail = "HTTP 502"
    with pytest.raises(ValueError, match="gh pr view body failed: HTTP 502"):
        report(run_dir / "out", state="ready", rounds=1, note="")


def test_ready_refuses_a_trailing_marker_for_another_group(repo, run_dir, target, signed_in, gh):
    """A body naming a stale group cannot satisfy the run's own marker."""
    from alert_triage.execute.finish import Outcome, _write

    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({"projects/p/groups/mine": {}}))
    gh.open_body = "## Existing\n\nError-Group: projects/p/groups/stale\n"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    with pytest.raises(ValueError, match="does not carry this run's Error-Group marker"):
        report(run_dir / "out", state="ready", rounds=1, note="")


def test_ready_refuses_a_crlf_body_deploy_cannot_read(repo, run_dir, target, signed_in, gh):
    """Deploy's raw pattern needs LF; a CRLF body must not be accepted as ready."""
    from alert_triage.execute.finish import Outcome, _write

    group = "projects/p/groups/abc123"
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({group: {"group": {"id": "abc123"}}}))
    gh.open_body = f"## x\r\n\r\nError-Group: {group}\r\n"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    with pytest.raises(ValueError, match="does not carry this run's Error-Group marker"):
        report(run_dir / "out", state="ready", rounds=1, note="")


def test_ready_reads_that_runs_published_pr(repo, run_dir, target, signed_in, gh):
    """The ready check asks for the stored PR URL, not any pull request's body."""
    from alert_triage.execute.finish import Outcome, _write

    group = "projects/p/groups/abc123"
    other = "https://github.com/davidbzyk/general-environments/pull/8"
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({group: {"group": {"id": "abc123"}}}))
    gh.bodies = {
        URL: f"## Existing\n\nError-Group: {group}\n",
        other: "## Other\n\nError-Group: projects/p/groups/elsewhere\n",
    }
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    assert report(run_dir / "out", state="ready", rounds=1, note="").state == "ready"
    asked = [args for args, _ in gh.calls if args[:2] == ("pr", "view") and "--json" in args]
    assert asked and all(URL in args for args in asked), asked


def test_ready_refuses_when_only_another_pr_carries_the_marker(repo, run_dir, target, signed_in, gh):
    """A marker on another pull request cannot satisfy this run's ready check."""
    from alert_triage.execute.finish import Outcome, _write

    group = "projects/p/groups/abc123"
    evidence = run_dir / "out" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "error-groups.json").write_text(json.dumps({group: {"group": {"id": "abc123"}}}))
    # Only a read of the wrong PR can pass: this run's PR has no marker, any other does.
    gh.bodies = {URL: "## Mine\n\n"}
    gh.open_body = f"## Other\n\nError-Group: {group}\n"
    _write(run_dir / "out", Outcome(state="opened", branch=BRANCH, pr_url=URL))
    with pytest.raises(ValueError, match="does not carry this run's Error-Group marker"):
        report(run_dir / "out", state="ready", rounds=1, note="")


def test_ready_is_refused_after_a_failed_publish(repo, run_dir, target, gh, signed_in):
    """A republish that failed keeps the earlier PR's link, but the fix it carried never
    went up, so `ready` is refused until a publish succeeds (PR 1773 review)."""
    (repo / "fix.txt").write_text("fixed\n")
    assert publish_in(repo, run_dir, target).state == "opened"
    gh.open_url = URL
    Path(target.pre_push_hook).write_text("#!/bin/sh\nexit 1\n")
    (repo / "fix.txt").write_text("fixed again\n")
    assert publish_in(repo, run_dir, target).state == "needs_you"

    with pytest.raises(ValueError, match="publish again"):
        report(run_dir / "out", state="ready", rounds=1, note="")
