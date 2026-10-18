"""Exercise the read-only PR watcher with GitHub-shaped responses."""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

SPEC = importlib.util.spec_from_file_location(
    "watch_pr", Path(__file__).parents[2] / "scripts" / "watch_pr.py"
)
assert SPEC and SPEC.loader
watcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watcher)
HEAD = "a" * 40
OLD = "b" * 40


def comment(number=1, body="Please fix this", *, kind="issue_comment", **fields):
    """Build the common GitHub comment and review response fields."""
    return {
        "id": number,
        "body": body,
        "kind": kind,
        "user": {"login": watcher.BOT},
        "html_url": f"https://github.com/o/r/pull/1#issuecomment-{number}",
        **fields,
    }


def data(*records, head=HEAD, state="open", checks=()):
    """Build one completely collected poll response."""
    return {"head": head, "state": state, "records": list(records), "checks": checks}


def options(tmp_path, **changes):
    """Create bounded watcher options without invoking the CLI."""
    return argparse.Namespace(
        **{
            "repo": "o/r",
            "pr": 1,
            "state": tmp_path / "state.json",
            "timeout": 10,
            "interval": 1,
            "once": True,
            "max_errors": 2,
            "stop_on_event": False,
            "bot_login": watcher.BOT,
            **changes,
        }
    )


def test_baseline_backlog_restart_new_and_edited_comments():
    """Existing feedback is listed once; restarts detect new and edited bodies."""
    original = comment()
    previous, events = watcher.transition({}, data(original))
    assert events[0]["backlog"] == [original["html_url"]]
    assert watcher.transition(json.loads(json.dumps(previous)), data(original))[1] == []
    edited = comment(body="Changed feedback")
    updated, events = watcher.transition(previous, data(edited, comment(2)))
    assert [e["event"] for e in events] == ["comment_edited", "comment_added"]
    assert watcher.transition(updated, data(edited, comment(2)))[1] == []


def test_empty_or_stale_evidence_never_means_complete():
    """Silence, pending reviews and old-head reviews do not prove completion."""
    stale = comment(
        kind="review",
        commit_id=OLD,
        submitted_at="2026-10-17T12:00:00Z",
        state="COMMENTED",
    )
    pending = comment(2, kind="review", commit_id=HEAD, state="PENDING")
    assert watcher.codex_states(data(stale, pending)) == {
        "review": {"status": "missing"}
    }


def test_submitted_review_is_bound_to_current_head_and_known_bot():
    """A submitted Codex review proves current-head completion regardless of verdict."""
    review = comment(
        kind="review",
        commit_id=HEAD,
        submitted_at="2026-10-17T12:00:00Z",
        state="CHANGES_REQUESTED",
    )
    assert (
        watcher.codex_states(data(review))["submitted_review"]["status"] == "completed"
    )
    review["user"] = {"login": "fake-codex-user"}
    assert watcher.codex_states(data(review)) == {"review": {"status": "missing"}}


@pytest.mark.parametrize(
    "body",
    [
        "Codex usage limits have been reached for code reviews. "
        "Please check with the admins about access.",
        "The account paying for this security review has reached its Codex usage "
        "limits. The payer can check the account settings.",
    ],
)
def test_submitted_quota_notice_is_not_reported_as_completed(body):
    """A current-head review that reports unavailable quota has quota status."""
    review = comment(
        kind="review",
        body=body,
        commit_id=HEAD,
        submitted_at="2026-10-17T12:00:00Z",
        state="COMMENTED",
    )

    assert watcher.codex_states(data(review))["submitted_review"]["status"] == "quota"


@pytest.mark.parametrize(
    "body",
    [
        "When an account has reached its rate limit, the handler returns 500.",
        'This reproduces the notice: "Codex usage limits have been reached for '
        'code reviews. Please check with the admins."',
        "> Codex usage limits have been reached for code reviews. "
        "Please check with the admins.",
        "Codex usage limits have been reached for code reviews.\n\n"
        "## Findings\n\n- The handler returns 500.",
        "## Findings\n\n### [P1] Return a retryable error\n\n"
        'The route returns 500 when the account message says: "The account '
        "paying for this security review has reached its Codex usage limits. "
        'The payer can check the account settings."',
    ],
)
def test_review_prose_and_quoted_quota_notices_remain_completed(body):
    """Review prose that mentions quota does not masquerade as an outage notice."""
    review = comment(
        kind="review",
        body=body,
        commit_id=HEAD,
        submitted_at="2026-10-17T12:00:00Z",
        state="CHANGES_REQUESTED",
    )
    previous, _ = watcher.transition({}, data())

    assert watcher.codex_states(data(review))["submitted_review"]["status"] == (
        "completed"
    )
    _, events = watcher.transition(previous, data(review))
    assert "diagnostic" not in events[0]


def test_quota_bug_finding_is_completed_without_quota_diagnostic():
    """Review findings about quota behavior are ordinary completed feedback."""
    body = "The quota check is buggy when a request exceeds the configured limit."
    review = comment(
        kind="review",
        body=body,
        commit_id=HEAD,
        submitted_at="2026-10-17T12:00:00Z",
        state="CHANGES_REQUESTED",
    )
    previous, _ = watcher.transition({}, data())

    assert (
        watcher.codex_states(data(review))["submitted_review"]["status"] == "completed"
    )
    _, events = watcher.transition(previous, data(review))
    assert "diagnostic" not in events[0]


def test_edited_summary_has_independent_head_bound_lane_states():
    """Structured summary edits preserve failures and exclude stale lane results."""
    lanes = {
        "code_review": {"commit_sha": HEAD, "status": "failed"},
        "security_review": {"commit_sha": OLD, "status": "completed"},
    }
    record = comment(body="<!-- codex-review-state:v1 " + json.dumps(lanes) + " -->")
    previous, _ = watcher.transition({}, data(record))
    assert previous["codex"]["summary:code_review"]["status"] == "failed"
    assert "summary:security_review" not in previous["codex"]
    lanes["code_review"]["status"] = "completed"
    record["body"] = "<!-- codex-review-state:v1 " + json.dumps(lanes) + " -->"
    _, events = watcher.transition(previous, data(record))
    assert [e["event"] for e in events] == ["comment_edited", "codex_state"]
    assert events[1]["status"] == "completed"
    _, events = watcher.transition(previous, data(record, head=OLD))
    assert events[0]["event"] == "head_changed"
    assert all(e.get("source") != "summary:code_review" for e in events)


def test_quota_comment_is_alerted_without_claiming_head_coverage():
    """Unscoped usage-limit comments remain diagnostic feedback, not completion."""
    body = (
        "Codex usage limits have been reached for code reviews. "
        "Please check with the admins."
    )
    previous, _ = watcher.transition({}, data())
    _, events = watcher.transition(previous, data(comment(body=body)))
    assert events[0]["diagnostic"].startswith("quota")
    assert watcher.codex_states(data(comment(body=body))) == {
        "review": {"status": "missing"}
    }


def test_check_completion_uses_latest_trusted_run_and_real_conclusion():
    """An older success or unrelated app cannot hide a new failed Codex check."""
    check = {
        "id": 20,
        "name": "Codex review",
        "head_sha": HEAD,
        "app": {"slug": watcher.APP},
        "status": "completed",
        "conclusion": "failure",
        "html_url": "https://github.com/check/20",
    }
    checks = [check, {**check, "id": 10, "conclusion": "success"}]
    assert (
        watcher.codex_states(data(checks=checks))["check:Codex review"]["status"]
        == "failed"
    )
    assert watcher.codex_states(data(checks=[{**check, "app": {"slug": "other"}}])) == {
        "review": {"status": "missing"}
    }
    assert (
        watcher.codex_states(data(checks=[{**check, "status": "in_progress"}]))[
            "check:Codex review"
        ]["status"]
        == "running"
    )


def test_snapshot_flattens_all_pages_and_detects_head_races(monkeypatch):
    """Keep later-page feedback and checks; reject mixed-head polls."""
    api = Mock(
        side_effect=[
            {"head": {"sha": HEAD}, "state": "open"},
            [[comment()], [comment(2)]],
            [[]],
            [[]],
            [{"check_runs": [{"id": 3}]}, {"check_runs": [{"id": 4}]}],
            {"head": {"sha": HEAD}},
        ]
    )
    monkeypatch.setattr(watcher, "api", api)
    result = watcher.snapshot("o/r", 1, 100)
    assert [r["id"] for r in result["records"]] == [1, 2]
    assert [r["id"] for r in result["checks"]] == [3, 4]
    api.side_effect = [
        {"head": {"sha": HEAD}, "state": "open"},
        [[]],
        [[]],
        [[]],
        [{"check_runs": []}],
        {"head": {"sha": OLD}},
    ]
    with pytest.raises(RuntimeError, match="head changed"):
        watcher.snapshot("o/r", 1, 100)


def test_api_is_paginated_read_only_and_time_bounded(monkeypatch):
    """gh receives an explicit GET, all-page options and a finite subprocess timeout."""
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "[[{}]]", ""))
    monkeypatch.setattr(watcher.subprocess, "run", run)
    monkeypatch.setattr(watcher.time, "monotonic", lambda: 10)
    assert watcher.api("repos/o/r/issues/1/comments", 12, pages=True) == [[{}]]
    args, kwargs = run.call_args
    assert args[0] == [
        "gh",
        "api",
        "--method",
        "GET",
        "repos/o/r/issues/1/comments",
        "--paginate",
        "--slurp",
    ]
    assert kwargs["timeout"] == 2
    with pytest.raises(TimeoutError):
        watcher.api("repos/o/r", 9)


def test_watch_persists_baseline_then_alerts_only_once_on_restart(
    tmp_path, monkeypatch
):
    """Each complete poll survives restart, including its comment fingerprints."""
    monkeypatch.setattr(watcher, "snapshot", lambda *_: data(comment()))
    emit = Mock()
    monkeypatch.setattr(watcher, "emit", emit)
    args = options(tmp_path)
    assert watcher.watch(args) == 0
    assert emit.call_count == 1
    assert json.loads(args.state.read_text())["target"] == "o/r#1"
    assert watcher.watch(args) == 0
    assert emit.call_count == 1


def test_stop_on_event_exits_after_a_new_event(tmp_path, monkeypatch):
    """A non-baseline alert ends a persistent watch immediately."""
    snapshot = Mock(side_effect=[data(), data(comment())])
    monkeypatch.setattr(watcher, "snapshot", snapshot)
    monkeypatch.setattr(watcher.time, "sleep", Mock())
    emit = Mock()
    monkeypatch.setattr(watcher, "emit", emit)
    args = options(tmp_path, once=False, stop_on_event=True)

    assert watcher.watch(args) == 0

    assert snapshot.call_count == 2
    assert [call.args[0]["event"] for call in emit.call_args_list] == [
        "baseline",
        "comment_added",
    ]


def test_stop_on_event_continues_after_a_quiet_poll(tmp_path, monkeypatch):
    """An empty baseline and a quiet poll keep the watcher alive."""
    snapshot = Mock(side_effect=[data(), data(), data(state="closed")])
    monkeypatch.setattr(watcher, "snapshot", snapshot)
    monkeypatch.setattr(watcher.time, "sleep", Mock())
    emit = Mock()
    monkeypatch.setattr(watcher, "emit", emit)
    args = options(tmp_path, once=False, stop_on_event=True)

    assert watcher.watch(args) == 0

    assert snapshot.call_count == 3
    assert [call.args[0]["event"] for call in emit.call_args_list] == [
        "baseline",
        "pr_state",
    ]


def test_stop_on_event_exits_for_baseline_backlog(tmp_path, monkeypatch):
    """Existing feedback in the first baseline is actionable and ends the watch."""
    snapshot = Mock(side_effect=[data(comment())])
    monkeypatch.setattr(watcher, "snapshot", snapshot)
    monkeypatch.setattr(watcher.time, "sleep", Mock())
    emit = Mock()
    monkeypatch.setattr(watcher, "emit", emit)
    args = options(tmp_path, once=False, stop_on_event=True)

    assert watcher.watch(args) == 0

    snapshot.assert_called_once()
    emit.assert_called_once()
    assert emit.call_args.args[0]["event"] == "baseline"
    assert emit.call_args.args[0]["backlog"]


def test_callback_failures_are_bounded_without_consuming_the_snapshot(
    tmp_path, monkeypatch
):
    """Successful collection cannot reset consecutive failed notification attempts."""
    snapshot = Mock(side_effect=[data(comment()), data(comment())])
    monkeypatch.setattr(watcher, "snapshot", snapshot)
    sleep = Mock()
    monkeypatch.setattr(watcher.time, "sleep", sleep)
    notify = Mock(
        side_effect=[
            RuntimeError("queue unavailable"),
            RuntimeError("queue unavailable"),
            True,
        ]
    )
    args = options(tmp_path, once=False, stop_on_event=True)

    assert watcher.watch(args, notify) == 1

    assert snapshot.call_count == 2
    assert notify.call_count == 3
    assert notify.call_args.args[0] == [{"event": "watch_failed"}]
    assert notify.call_args_list[0].args == notify.call_args_list[1].args
    assert not json.loads(args.state.read_text()).get("initialized")
    sleep.assert_called_once_with(2)


def test_errors_back_off_and_stop_without_destroying_baseline(tmp_path, monkeypatch):
    """Repeated API failures deduplicate alerts and stop at a bounded error count."""
    monkeypatch.setattr(
        watcher, "snapshot", Mock(side_effect=RuntimeError("HTTP 429 quota"))
    )
    sleep = Mock()
    monkeypatch.setattr(watcher.time, "sleep", sleep)
    emit = Mock()
    monkeypatch.setattr(watcher, "emit", emit)
    args = options(tmp_path, once=False)
    assert watcher.watch(args) == 1
    assert emit.call_args.args[0]["event"] == "poll_error"
    assert emit.call_count == 1
    sleep.assert_called_once_with(2)
    assert not json.loads(args.state.read_text()).get("initialized")


def test_saved_error_is_reported_once_per_process(tmp_path, monkeypatch):
    """A prior process's error fingerprint does not hide this process's first error."""
    detail = "HTTP 429 quota"
    fingerprint = watcher.hashlib.sha256(detail.encode()).hexdigest()
    args = options(tmp_path)
    args.state.write_text(
        json.dumps({"version": 1, "target": "o/r#1", "error": fingerprint})
    )
    monkeypatch.setattr(watcher, "snapshot", Mock(side_effect=RuntimeError(detail)))
    emit = Mock()
    monkeypatch.setattr(watcher, "emit", emit)

    assert watcher.watch(args) == 1

    emit.assert_called_once_with({"event": "poll_error", "detail": detail})


def test_timeout_never_turns_missing_review_into_completion(tmp_path, monkeypatch):
    """The global deadline has a distinct exit and never invents review evidence."""
    monkeypatch.setattr(watcher.time, "monotonic", Mock(side_effect=[0, 11]))
    emit = Mock()
    monkeypatch.setattr(watcher, "emit", emit)
    assert watcher.watch(options(tmp_path)) == 2
    emit.assert_called_once_with({"event": "watch_timeout"})


def test_timeout_notifies_exact_terminal_event_with_last_observed_head(
    tmp_path, monkeypatch
):
    """The deadline callback carries the known head and exact terminal event."""
    monkeypatch.setattr(watcher.time, "monotonic", Mock(side_effect=[0, 0, 1, 11]))
    monkeypatch.setattr(watcher.time, "sleep", Mock())
    snapshot = Mock(return_value=data(head=OLD))
    monkeypatch.setattr(watcher, "snapshot", snapshot)
    notify = Mock(return_value=False)
    assert watcher.watch(options(tmp_path, once=False), notify) == 2
    snapshot.assert_called_once()
    assert notify.call_count == 2
    assert notify.call_args.args == ([{"event": "watch_timeout"}], OLD)


@pytest.mark.parametrize("terminal", ["watch_timeout", "watch_failed"])
@pytest.mark.parametrize(
    "error",
    [RuntimeError("queue unavailable"), subprocess.TimeoutExpired("codex queue", 30)],
)
def test_terminal_notification_retries_without_more_github_polls(
    tmp_path, monkeypatch, terminal, error
):
    """Terminal delivery gets bounded retries after the polling deadline or failure."""
    # options defaults to once=True, so watch_failed follows the first poll error.
    # Two clock reads suffice; max_errors separately bounds terminal queue retries.
    clock = [0, 11] if terminal == "watch_timeout" else [0, 0]
    monkeypatch.setattr(watcher.time, "monotonic", Mock(side_effect=clock))
    sleep = Mock()
    monkeypatch.setattr(watcher.time, "sleep", sleep)
    snapshot = Mock(side_effect=RuntimeError("GitHub unavailable"))
    monkeypatch.setattr(watcher, "snapshot", snapshot)
    notify = Mock(side_effect=[error, True])
    result = watcher.watch(options(tmp_path, max_errors=2), notify)
    assert result == (2 if terminal == "watch_timeout" else 1)
    assert notify.call_count == 2
    assert all(
        call.args == ([{"event": terminal}], "") for call in notify.call_args_list
    )
    assert snapshot.call_count == (0 if terminal == "watch_timeout" else 1)
    sleep.assert_called_once_with(1)


def test_terminal_delivery_retry_limit_is_finite(tmp_path, monkeypatch):
    """Persistent terminal queue failure exits after exactly the configured attempts."""
    monkeypatch.setattr(watcher.time, "monotonic", Mock(side_effect=[0, 11]))
    sleep = Mock()
    monkeypatch.setattr(watcher.time, "sleep", sleep)
    notify = Mock(side_effect=RuntimeError("queue unavailable"))
    with pytest.raises(RuntimeError, match="queue unavailable"):
        watcher.watch(options(tmp_path, max_errors=2), notify)
    assert notify.call_count == 2
    sleep.assert_called_once_with(1)


def test_invalid_state_does_not_rebaseline(tmp_path):
    """Broken or mismatched durable state must fail instead of hiding fresh feedback."""
    args = options(tmp_path)
    args.state.write_text("not JSON")
    with pytest.raises(ValueError):
        watcher.watch(args)
    args.state.write_text(json.dumps({"version": 1, "target": "other/repo#1"}))
    with pytest.raises(ValueError, match="another PR"):
        watcher.watch(args)


@pytest.mark.parametrize(
    "state",
    [
        [],
        {"version": 1, "target": "o/r#1", "initialized": True},
        {
            "version": 1,
            "target": "o/r#1",
            "initialized": True,
            "head": HEAD,
            "pr_state": "open",
            "seen": {"issue_comment:1": []},
            "codex": {},
        },
        {
            "version": 1,
            "target": "o/r#1",
            "initialized": True,
            "head": HEAD,
            "pr_state": "open",
            "seen": {},
            "codex": {"review": "missing"},
        },
    ],
)
def test_invalid_state_shapes_emit_state_error_before_poll(
    tmp_path, monkeypatch, state
):
    """Malformed saved state reports cleanly and never starts a GitHub poll."""
    args = options(tmp_path)
    args.state.write_text(json.dumps(state))
    monkeypatch.setattr(
        watcher.argparse._sys,
        "argv",
        ["watch_pr.py", "1", "--repo", "o/r", "--state", str(args.state)],
    )
    snapshot = Mock()
    monkeypatch.setattr(watcher, "snapshot", snapshot)
    emit = Mock()
    monkeypatch.setattr(watcher, "emit", emit)

    assert watcher.main() == 1

    assert emit.call_args.args[0]["event"] == "state_error"
    snapshot.assert_not_called()


def test_nullable_github_author_and_check_app_fields_are_safe():
    """GitHub's nullable user and app objects do not crash evidence extraction."""
    no_user = comment(user=None)
    no_login = comment(
        2,
        kind="review",
        user={"login": None},
        commit_id=HEAD,
        submitted_at="2026-10-17T12:00:00Z",
        state="APPROVED",
    )
    assert watcher.codex_states(data(no_user, no_login)) == {
        "review": {"status": "missing"}
    }
    check = {
        "id": 20,
        "name": "Codex review",
        "head_sha": HEAD,
        "app": None,
        "status": "completed",
        "conclusion": "success",
    }
    assert watcher.codex_states(data(checks=[check])) == {
        "review": {"status": "missing"}
    }
    previous, _ = watcher.transition({}, data())
    _, events = watcher.transition(previous, data(no_user))
    assert events[0]["author"] == ""


@pytest.mark.parametrize("duration", ["nan", "inf", "-1", "0"])
def test_cli_rejects_unbounded_or_nonpositive_durations(monkeypatch, duration):
    """Invalid durations fail parsing before any GitHub request can run."""
    monkeypatch.setattr(
        watcher.argparse._sys,
        "argv",
        ["watch_pr.py", "1", "--repo", "o/r", "--timeout", duration],
    )
    with pytest.raises(SystemExit) as error:
        watcher.main()
    assert error.value.code == 2
