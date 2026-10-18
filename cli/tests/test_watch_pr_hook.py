"""Verify PR event delivery and hook routing without starting real Codex turns."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

SCRIPTS = Path(__file__).parents[2] / "scripts"
SPEC = importlib.util.spec_from_file_location("watch_pr", SCRIPTS / "watch_pr.py")
assert SPEC and SPEC.loader
watcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watcher)
sys.modules["watch_pr"] = watcher
SPEC = importlib.util.spec_from_file_location(
    "watch_pr_hook", SCRIPTS / "watch_pr_hook.py"
)
assert SPEC and SPEC.loader
hook = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hook)
THREAD = "01a14bb9-d123-79f3-bf39-e3946be8fc89"
CHILD = "01a14bb9-d123-79f3-bf39-e3946be8fc88"
HEAD = "a" * 40


def config(tmp_path, **changes):
    """Create a local registration with a controlled actor and original deadline."""
    path = tmp_path / "thread.json"
    value = {
        "repo": "o/r",
        "pr": 1,
        "thread": THREAD,
        "actor": "owner",
        "active": True,
        "interval": 1,
        "expires_at": hook.time.time() + 100,
        **changes,
    }
    watcher.save(path, value)
    return path, value


def feedback(**changes):
    """Build metadata emitted by the watcher, keeping review bodies out of alerts."""
    return {
        "event": "comment_added",
        "author": "reviewer",
        "kind": "review_comment",
        "id": 5,
        "url": "https://github.com/o/r/pull/1#discussion_r5",
        **changes,
    }


def test_actionable_excludes_self_replies_and_running_or_missing_evidence():
    """Routine state churn and the authorized operator's replies cannot cause wakes."""
    events = [
        feedback(author="OWNER"),
        {"event": "head_changed", "head": HEAD},
        {"event": "codex_state", "status": "running"},
        {"event": "codex_state", "status": "missing"},
        {"event": "poll_recovered"},
        feedback(),
    ]
    assert hook.actionable(events, HEAD, "owner") == [{"head": HEAD, **feedback()}]


@pytest.mark.parametrize("status", ["completed", "failed", "quota"])
def test_terminal_current_head_evidence_is_actionable(status):
    """Completion, quota and failure all reach the orchestrator distinctly."""
    event = {"event": "codex_state", "status": status, "source": "review"}
    assert hook.actionable([event], HEAD, "owner") == [{"head": HEAD, **event}]


@pytest.mark.parametrize("baseline", [True, False])
@pytest.mark.parametrize(
    "check_status,conclusion,expected",
    [
        ("completed", "skipped", "skipped"),
        ("completed", "stale", "stale"),
        ("completed", "action_required", "action_required"),
        ("completed", None, "unknown"),
        ("in_progress", None, None),
        ("missing", None, None),
    ],
)
def test_check_conclusions_reach_hook_in_baseline_and_incremental_snapshots(
    baseline, check_status, conclusion, expected
):
    """Ended checks remain visible while running and absent evidence stays quiet."""
    snapshot: dict = {"head": HEAD, "state": "open", "records": [], "checks": []}
    previous = {} if baseline else watcher.transition({}, snapshot)[0]
    if check_status != "missing":
        snapshot["checks"] = [
            {
                "id": 20,
                "name": "Codex review",
                "head_sha": HEAD,
                "app": {"slug": watcher.APP},
                "status": check_status,
                "conclusion": conclusion,
                "html_url": "https://github.com/o/r/check/20",
            }
        ]
    _, events = watcher.transition(previous, snapshot)
    selected = hook.actionable(events, HEAD, "owner")
    if expected is None:
        assert selected == []
    else:
        assert selected == [
            {
                "head": HEAD,
                "event": "codex_state",
                "source": "check:Codex review",
                "status": expected,
                "id": 20,
                "url": "https://github.com/o/r/check/20",
            }
        ]


def test_baseline_backlog_and_terminal_evidence_are_not_silent():
    """First-snapshot feedback and completed review coverage get explicit alerts."""
    selected = hook.actionable(
        [
            {
                "event": "baseline",
                "backlog": ["https://github.com/o/r/pull/1#r5"],
                "codex": {"review": {"status": "completed"}},
            }
        ],
        HEAD,
        "owner",
    )
    assert [item["event"] for item in selected] == ["baseline", "codex_state"]
    assert all(item["head"] == HEAD for item in selected)


@pytest.mark.parametrize("include_other", [False, True])
def test_baseline_filters_own_backlog_without_changing_watcher_urls(include_other):
    """Initial actor replies stay quiet while another author's backlog is retained."""
    own = {
        "id": 1,
        "kind": "issue_comment",
        "body": "Own reply",
        "user": {"login": "OWNER"},
        "html_url": "https://github.com/o/r/pull/1#own",
    }
    other = {
        **own,
        "id": 2,
        "user": None,
        "html_url": "https://github.com/o/r/pull/1#other",
    }
    records = [own, other] if include_other else [own]
    _, events = watcher.transition(
        {}, {"head": HEAD, "state": "open", "records": records, "checks": []}
    )
    assert events[0]["backlog"] == [r["html_url"] for r in records]
    expected = (
        [{"head": HEAD, "event": "baseline", "urls": [other["html_url"]]}]
        if include_other
        else []
    )
    assert hook.actionable(events, HEAD, "owner") == expected


@pytest.mark.parametrize("source", ["watch", "snapshot"])
def test_builtin_timeout_is_caught_and_registration_finalized(
    tmp_path, monkeypatch, source
):
    """Builtin TimeoutError is an OSError, handled by both lifecycle boundaries."""
    path, _ = config(tmp_path)
    assert issubclass(TimeoutError, OSError)
    error = Mock(side_effect=TimeoutError("deadline exhausted"))
    monkeypatch.setattr(watcher, source, error)
    monkeypatch.setattr(watcher.time, "sleep", Mock())
    monkeypatch.setattr(
        hook.subprocess,
        "run",
        Mock(return_value=subprocess.CompletedProcess([], 0, "Queued", "")),
    )
    assert hook.run(path) == 1
    final = json.loads(path.read_text())
    assert not final["active"]
    assert final["pid"] is None
    assert final["exit_code"] == 1
    assert error.call_count == (1 if source == "watch" else 5)


@pytest.mark.parametrize("raw", ["not JSON", "[]", "null", '"invalid"'])
def test_invalid_watch_state_still_finalizes_registration(tmp_path, monkeypatch, raw):
    """Unusable saved snapshots cannot bypass inactive worker finalization."""
    path, _ = config(tmp_path)
    path.with_suffix(".watch.json").write_text(raw)
    snapshot = Mock()
    monkeypatch.setattr(watcher, "snapshot", snapshot)
    assert hook.run(path) == 1
    snapshot.assert_not_called()
    final = json.loads(path.read_text())
    assert not final["active"]
    assert final["pid"] is None
    assert final["exit_code"] == 1


@pytest.mark.parametrize("raw", ["[]", "null", '"invalid"'])
def test_nonobject_delivery_receipt_cannot_dispatch_or_bypass_finalization(
    tmp_path, monkeypatch, raw
):
    """Invalid outbox shapes fail through the bounded inactive shutdown path."""
    path, _ = config(tmp_path)
    path.with_suffix(".delivery.json").write_text(raw)
    monkeypatch.setattr(
        watcher,
        "snapshot",
        lambda *_: {
            "head": HEAD,
            "state": "open",
            "records": [
                {
                    "id": 1,
                    "kind": "issue_comment",
                    "body": "Feedback",
                    "html_url": "https://github.com/o/r/pull/1#feedback",
                    "user": {"login": "reviewer"},
                }
            ],
            "checks": [],
        },
    )
    monkeypatch.setattr(watcher.time, "sleep", Mock())
    queue = Mock()
    monkeypatch.setattr(hook.subprocess, "run", queue)
    assert hook.run(path) == 1
    queue.assert_not_called()
    final = json.loads(path.read_text())
    assert not final["active"]
    assert final["pid"] is None
    assert final["exit_code"] == 1


def test_initial_closed_snapshot_delivers_closure_and_stops(tmp_path, monkeypatch):
    """Closure before the first poll still notifies the registered thread."""
    path, _ = config(tmp_path)
    monkeypatch.setattr(
        watcher,
        "snapshot",
        lambda *_: {"head": HEAD, "state": "closed", "records": [], "checks": []},
    )
    queue = Mock(return_value=subprocess.CompletedProcess([], 0, "Queued", ""))
    monkeypatch.setattr(hook.subprocess, "run", queue)
    assert hook.run(path) == 0
    queue.assert_called_once()
    payload = json.loads(queue.call_args.args[0][-1].split("\n", 1)[1])
    assert payload["events"] == [{"event": "pr_state", "state": "closed", "head": HEAD}]
    assert not json.loads(path.read_text())["active"]


@pytest.mark.parametrize("command", ["status", "disarm"])
def test_cli_rejects_nonobject_registration_cleanly(tmp_path, monkeypatch, command):
    """Registration commands reject malformed JSON objects without mutating them."""
    path, _ = config(tmp_path)
    path.write_text("[]")
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    monkeypatch.setattr(
        hook.sys, "argv", ["watch_pr_hook.py", command, "--thread", THREAD]
    )
    assert hook.main() == 1
    assert path.read_text() == "[]"


@pytest.mark.parametrize("expired", [False, True])
def test_status_reports_effective_activity_before_any_worker_launch(
    tmp_path, monkeypatch, capsys, expired
):
    """An arm that expired before Stop cannot appear actively monitored in status."""
    path, _ = config(tmp_path, expires_at=0 if expired else hook.time.time() + 100)
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    monkeypatch.setattr(
        hook.sys, "argv", ["watch_pr_hook.py", "status", "--thread", THREAD]
    )
    assert hook.main() == 0
    reported = json.loads(capsys.readouterr().out)
    assert reported["active"] is (not expired)


@pytest.mark.parametrize("expires", ["missing", None, "later", [], True])
def test_invalid_active_deadline_finalizes_before_watcher_start(
    tmp_path, monkeypatch, expires
):
    """Incomplete active cache objects stop once instead of failing on every Stop."""
    path, value = config(tmp_path, pid=1234)
    if expires == "missing":
        value.pop("expires_at")
    else:
        value["expires_at"] = expires
    watcher.save(path, value)
    watch = Mock()
    monkeypatch.setattr(watcher, "watch", watch)
    assert hook.run(path) == 1
    watch.assert_not_called()
    final = json.loads(path.read_text())
    assert not final["active"]
    assert final["pid"] is None
    assert final["exit_code"] == 1
    launch = Mock()
    monkeypatch.setattr(hook.subprocess, "Popen", launch)
    hook.launch(path)
    launch.assert_not_called()


@pytest.mark.parametrize("empty_file", [False, True])
def test_disarm_without_registration_cannot_create_stub(
    tmp_path, monkeypatch, empty_file
):
    """A disarm without a registered target leaves no partial registration behind."""
    path = tmp_path / "thread.json"
    if empty_file:
        path.write_text("{}")
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    monkeypatch.setattr(
        hook.sys, "argv", ["watch_pr_hook.py", "disarm", "--thread", THREAD]
    )
    assert hook.main() == 1
    assert path.exists() == empty_file
    if empty_file:
        assert path.read_text() == "{}"
    else:
        monkeypatch.setattr(
            hook.subprocess,
            "run",
            Mock(return_value=subprocess.CompletedProcess([], 0, "owner\n", "")),
        )
        hook.arm(
            hook.argparse.Namespace(
                thread=THREAD, repo="o/r", pr=1, interval=1, timeout=100
            )
        )
        assert json.loads(path.read_text())["active"]


@pytest.mark.parametrize(
    "partial,recoverable",
    [
        ({}, False),
        ({"active": False}, False),
        ({"repo": "other/r", "pr": 2, "active": False}, False),
        ({"repo": "o/r", "pr": 1}, False),
        ({"repo": "o/r", "pr": 1, "active": True}, False),
        ({"repo": "o/r", "pr": 1, "active": False}, True),
    ],
)
def test_arm_recovers_incomplete_config_only_with_inactive_matching_target(
    tmp_path, monkeypatch, partial, recoverable
):
    """Recovery cannot bind another PR or treat an unknown lifecycle as inactive."""
    path = tmp_path / "thread.json"
    watcher.save(path, partial)
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    monkeypatch.setattr(
        hook.subprocess,
        "run",
        Mock(return_value=subprocess.CompletedProcess([], 0, "owner\n", "")),
    )
    args = hook.argparse.Namespace(
        thread=THREAD, repo="o/r", pr=1, interval=1, timeout=100
    )
    if recoverable:
        hook.arm(args)
        final = json.loads(path.read_text())
        assert final["active"]
        assert (final["repo"], final["pr"]) == ("o/r", 1)
    else:
        with pytest.raises(ValueError):
            hook.arm(args)
        assert json.loads(path.read_text()) == partial


@pytest.mark.parametrize("exit_code", [0, 1, 2])
def test_arm_clears_exit_code_from_previous_watch(tmp_path, monkeypatch, exit_code):
    """A new explicit watch starts without the previous worker's terminal result."""
    path, _ = config(tmp_path, active=False, exit_code=exit_code)
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    monkeypatch.setattr(
        hook.subprocess,
        "run",
        Mock(return_value=subprocess.CompletedProcess([], 0, "owner\n", "")),
    )

    hook.arm(
        hook.argparse.Namespace(
            thread=THREAD, repo="o/r", pr=1, interval=1, timeout=100
        )
    )

    final = json.loads(path.read_text())
    assert final["active"]
    assert final["exit_code"] is None


@pytest.mark.parametrize("entry", ["launch", "run"])
def test_legacy_inactive_stub_does_not_start_worker(tmp_path, monkeypatch, entry):
    """A legacy inactive stub stays stopped even without a saved deadline."""
    path = tmp_path / "thread.json"
    watcher.save(path, {"active": False})
    launch = Mock()
    watch = Mock()
    monkeypatch.setattr(hook.subprocess, "Popen", launch)
    monkeypatch.setattr(watcher, "watch", watch)
    getattr(hook, entry)(path)
    launch.assert_not_called()
    watch.assert_not_called()


def test_delivery_uses_explicit_thread_and_fixed_prompt_then_deduplicates(
    tmp_path, monkeypatch
):
    """Queue acceptance is recorded before the watcher advances its snapshot state."""
    path, value = config(tmp_path)
    command = Mock(
        return_value=subprocess.CompletedProcess([], 0, "Queued message", "")
    )
    monkeypatch.setattr(hook.subprocess, "run", command)
    assert hook.deliver(path, value, [feedback()], HEAD)
    assert hook.deliver(path, value, [feedback()], HEAD)
    command.assert_called_once()
    argv = command.call_args.args[0]
    assert argv[:7] == [
        "codex",
        "queue",
        "--remote",
        "unix://",
        "--thread",
        THREAD,
        "--message",
    ]
    assert "Do not merge or enable auto-merge" in argv[7]
    assert "discussion_r5" in argv[7]
    assert json.loads(path.with_suffix(".delivery.json").read_text())["accepted"]


def test_failed_delivery_retains_outbox_and_retries(tmp_path, monkeypatch):
    """A failed CLI request cannot consume feedback or masquerade as acceptance."""
    path, value = config(tmp_path)
    command = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 1, "", "daemon unavailable"),
            subprocess.CompletedProcess([], 0, "Queued message", ""),
        ]
    )
    monkeypatch.setattr(hook.subprocess, "run", command)
    with pytest.raises(RuntimeError, match="queue rejected"):
        hook.deliver(path, value, [feedback()], HEAD)
    receipt = json.loads(path.with_suffix(".delivery.json").read_text())
    assert not receipt["accepted"]
    assert receipt["events"][0]["id"] == 5
    assert hook.deliver(path, value, [feedback()], HEAD)
    assert command.call_count == 2


def test_edited_feedback_is_delivered_with_its_changed_fingerprint(
    tmp_path, monkeypatch
):
    """Two edited snapshots at the same comment URL both reach the queue."""
    path, value = config(tmp_path)
    command = Mock(return_value=subprocess.CompletedProcess([], 0, "Queued", ""))
    monkeypatch.setattr(hook.subprocess, "run", command)

    record = {
        "id": 5,
        "kind": "issue_comment",
        "body": "Original feedback",
        "html_url": "https://github.com/o/r/pull/1#discussion_r5",
        "user": {"login": "reviewer"},
    }
    snapshot = {"head": HEAD, "state": "open", "records": [record], "checks": []}
    previous, _ = watcher.transition({}, snapshot)
    for body in ("First edit", "Second edit"):
        snapshot = {**snapshot, "records": [{**record, "body": body}]}
        previous, events = watcher.transition(previous, snapshot)
        assert [event["event"] for event in events] == ["comment_edited"]
        assert hook.deliver(path, value, events, HEAD)

    assert command.call_count == 2


def test_disarmed_registration_cannot_deliver(tmp_path, monkeypatch):
    """Disarming during a GitHub snapshot prevents a subsequent queue call."""
    path, value = config(tmp_path, active=False)
    command = Mock()
    monkeypatch.setattr(hook.subprocess, "run", command)
    assert not hook.deliver(path, value, [feedback()], HEAD)
    command.assert_not_called()


def test_delivery_admission_finishes_before_concurrent_disarm_completes(
    tmp_path, monkeypatch
):
    """Disarm completion excludes queue admission across the active-check window."""
    path, value = config(tmp_path)
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    monkeypatch.setattr(
        hook.sys, "argv", ["watch_pr_hook.py", "disarm", "--thread", THREAD]
    )
    selecting = hook.actionable
    original_flock = hook.fcntl.flock
    probed = threading.Event()
    contended = threading.Event()
    finished = threading.Event()
    results = []
    disarm_thread = None

    def flock(stream, operation):
        """Observe real disarm lock contention before delivery selection continues."""
        if threading.current_thread() is disarm_thread and Path(
            stream.name
        ) == path.with_suffix(".registration.lock"):
            try:
                original_flock(stream, operation | hook.fcntl.LOCK_NB)
            except BlockingIOError:
                contended.set()
                probed.set()
                original_flock(stream, operation)
            else:
                probed.set()
        else:
            original_flock(stream, operation)

    def disarm():
        """Record the exact completion boundary of the operator's disarm command."""
        results.append(hook.main())
        finished.set()

    def select(events, head, actor):
        """Race disarm after delivery checked activity but before queue admission."""
        nonlocal disarm_thread
        disarm_thread = threading.Thread(target=disarm)
        disarm_thread.start()
        assert probed.wait(timeout=2)
        assert contended.is_set()
        return selecting(events, head, actor)

    def queue(*args, **kwargs):
        """A request admitted first must finish before disarm can complete."""
        assert not finished.is_set()
        return subprocess.CompletedProcess([], 0, "Queued", "")

    monkeypatch.setattr(hook, "actionable", select)
    monkeypatch.setattr(hook.fcntl, "flock", flock)
    command = Mock(side_effect=queue)
    monkeypatch.setattr(hook.subprocess, "run", command)
    try:
        assert hook.deliver(path, value, [feedback()], HEAD)
    finally:
        assert disarm_thread is not None
        disarm_thread.join(timeout=5)
    assert not disarm_thread.is_alive()
    assert results == [0]
    assert finished.is_set()
    assert not hook.deliver(path, value, [feedback(id=6)], HEAD)
    command.assert_called_once()


def test_disarm_during_snapshot_preserves_feedback_for_next_arm(tmp_path, monkeypatch):
    """A cancelled delivery cannot consume feedback before a later explicit arm."""
    path, value = config(tmp_path)
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    response = {
        "head": HEAD,
        "state": "open",
        "records": [
            {
                "id": 1,
                "kind": "issue_comment",
                "body": "Review feedback",
                "user": {"login": "reviewer"},
                "html_url": "https://github.com/o/r/pull/1#review",
            }
        ],
        "checks": [],
    }

    def snapshot(*args):
        """Complete a GitHub request after the operator has disarmed its worker."""
        watcher.save(path, {**value, "active": False})
        return response

    monkeypatch.setattr(watcher, "snapshot", snapshot)
    monkeypatch.setattr(watcher.time, "sleep", Mock())
    command = Mock(return_value=subprocess.CompletedProcess([], 0, "owner\n", ""))
    monkeypatch.setattr(hook.subprocess, "run", command)
    assert hook.run(path) == 0
    command.assert_not_called()
    state = path.with_suffix(".watch.json")
    assert not state.exists() or not json.loads(state.read_text()).get("seen")
    hook.arm(
        hook.argparse.Namespace(
            thread=THREAD, repo="o/r", pr=1, interval=1, timeout=100
        )
    )
    monkeypatch.setattr(watcher, "snapshot", lambda *_: response)
    assert hook.run(path) == 0
    queues = [call for call in command.call_args_list if call.args[0][0] == "codex"]
    assert len(queues) == 1
    assert "#review" in queues[0].args[0][-1]


@pytest.mark.parametrize("runtime_thread", [CHILD, ""])
def test_child_hook_cannot_rearm_parent_session(tmp_path, monkeypatch, runtime_thread):
    """Codex supplies parent session_id for child hooks; runtime identity must agree."""
    monkeypatch.setattr(
        hook.sys, "stdin", io.StringIO(json.dumps({"session_id": THREAD}))
    )
    monkeypatch.setenv("CODEX_THREAD_ID", runtime_thread)
    launch = Mock()
    monkeypatch.setattr(hook, "launch", launch)
    hook.hook()
    launch.assert_not_called()


def test_registered_root_hook_launches_only_its_registration(tmp_path, monkeypatch):
    """The root Stop hook preserves the explicit registration and deadline."""
    path, value = config(tmp_path)
    monkeypatch.setattr(
        hook.sys, "stdin", io.StringIO(json.dumps({"session_id": THREAD}))
    )
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    monkeypatch.setattr(
        hook, "registration", lambda thread: path if thread == THREAD else None
    )
    launch = Mock()
    monkeypatch.setattr(hook, "launch", launch)
    hook.hook()
    launch.assert_called_once_with(path)
    assert json.loads(path.read_text())["expires_at"] == value["expires_at"]


@pytest.mark.parametrize("exit_code,state", [(2, "open"), (1, "open"), (0, "closed")])
def test_timeout_failure_and_closure_disable_rearming(
    tmp_path, monkeypatch, exit_code, state
):
    """Terminal monitoring outcomes cannot produce repeated Stop-hook restarts."""
    path, value = config(tmp_path)

    def watch(args, notify, stop):
        """Simulate a terminal watch without polling or queueing anything."""
        watcher.save(args.state, {"pr_state": state})
        return exit_code

    monkeypatch.setattr(watcher, "watch", watch)
    assert hook.run(path) == exit_code
    final = json.loads(path.read_text())
    assert not final["active"]
    assert final["expires_at"] == value["expires_at"]


def test_expired_registration_never_starts_another_watch(tmp_path, monkeypatch):
    """A Stop hook cannot renew the originally authorized watch duration."""
    path, _ = config(tmp_path, expires_at=0)
    watch = Mock()
    monkeypatch.setattr(watcher, "watch", watch)
    assert hook.run(path) == 0
    watch.assert_not_called()


def test_arm_cannot_replace_registration_while_old_worker_holds_lock(
    tmp_path, monkeypatch
):
    """Disarm then arm must wait until the old watcher can no longer write state."""
    path, value = config(tmp_path, active=False)
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    monkeypatch.setattr(
        hook.subprocess,
        "run",
        Mock(return_value=subprocess.CompletedProcess([], 0, "owner\n", "")),
    )
    args = hook.argparse.Namespace(
        thread=THREAD, repo="o/r", pr=1, interval=1, timeout=100
    )
    with path.with_suffix(".lock").open("a") as lock:
        hook.fcntl.flock(lock, hook.fcntl.LOCK_EX | hook.fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="still running"):
            hook.arm(args)
        assert json.loads(path.read_text()) == value
    hook.arm(args)
    assert json.loads(path.read_text())["active"]


def test_project_hook_is_supported_stop_command_with_json_output():
    """Project config uses supported native Stop command fields."""
    entry = json.loads((SCRIPTS.parent / ".codex/hooks.json").read_text())["hooks"][
        "Stop"
    ][0]["hooks"][0]
    assert entry["type"] == "command"
    assert entry["timeout"] == 10
    assert entry["command"].endswith('/scripts/watch_pr_hook.py" hook')


@pytest.mark.parametrize("branch_handler", ["missing", "malicious"])
def test_linked_worktree_hook_uses_common_handler_and_worktree_registration(
    tmp_path, monkeypatch, branch_handler
):
    """A trusted common hook cannot execute branch code or lose checkout identity."""
    common = tmp_path / "common checkout"
    feature = tmp_path / "feature checkout"
    common.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    for name in ("watch_pr_hook.py", "watch_pr.py"):
        target = common / "scripts" / name
        target.parent.mkdir(exist_ok=True)
        target.write_text((SCRIPTS / name).read_text())
    subprocess.run(["git", "init", "-q", str(common)], check=True)
    subprocess.run(["git", "-C", str(common), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(common),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(common), "worktree", "add", "-q", "--detach", str(feature)],
        check=True,
    )
    marker = tmp_path / "branch-executed"
    for name in ("watch_pr_hook.py", "watch_pr.py"):
        target = feature / "scripts" / name
        if branch_handler == "missing":
            target.unlink()
        else:
            target.write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
            )
    checkout = hashlib.sha256(str(feature.resolve()).encode()).hexdigest()[:16]
    path = home / ".cache/ge-watch-pr/hooks" / checkout / f"{THREAD}.json"
    path.parent.mkdir(parents=True)
    watcher.save(path, {"active": True, "expires_at": 0, "thread": THREAD})
    command = json.loads((SCRIPTS.parent / ".codex/hooks.json").read_text())["hooks"][
        "Stop"
    ][0]["hooks"][0]["command"]
    result = subprocess.run(
        command,
        shell=True,
        cwd=feature,
        input=json.dumps({"session_id": THREAD}),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {}
    assert not marker.exists()
    deadline = time.monotonic() + 5
    while json.loads(path.read_text())["active"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not json.loads(path.read_text())["active"]


def test_replacement_waits_for_delivering_worker_then_resumes(tmp_path, monkeypatch):
    """An immediate Stop after delivery retains one replacement across contention."""
    path, _ = config(tmp_path)
    watch = Mock(return_value=0)
    monkeypatch.setattr(watcher, "watch", watch)
    watcher.save(path.with_suffix(".watch.json"), {"pr_state": "open"})
    results = []
    with path.with_suffix(".lock").open("a") as lock:
        hook.fcntl.flock(lock, hook.fcntl.LOCK_EX | hook.fcntl.LOCK_NB)
        replacement = threading.Thread(target=lambda: results.append(hook.run(path)))
        replacement.start()
        replacement.join(timeout=0.1)
        assert replacement.is_alive()
        watch.assert_not_called()
        assert hook.run(path) == 0
        watch.assert_not_called()
    replacement.join(timeout=5)
    assert not replacement.is_alive()
    assert results == [0]
    watch.assert_called_once()


def test_launch_does_not_wait_for_delivery_lock_and_child_resumes_after_handoff(
    tmp_path, monkeypatch
):
    """Native Stop detaches while delivery still holds registration and worker locks."""
    path, _ = config(tmp_path)
    state, _ = watcher.transition(
        {}, {"head": HEAD, "state": "open", "records": [], "checks": []}
    )
    state["target"] = "o/r#1"
    watcher.save(path.with_suffix(".watch.json"), state)
    watch = Mock(return_value=0)
    monkeypatch.setattr(watcher, "watch", watch)
    children = []
    results = []
    returned = threading.Event()

    def spawn(*args, **kwargs):
        """Run the detached command's worker in a controlled concurrent child."""
        child = threading.Thread(target=lambda: results.append(hook.run(path)))
        children.append(child)
        child.start()
        return Mock()

    def launch():
        """Record Stop's completion separately from the detached worker's lifetime."""
        hook.launch(path)
        returned.set()

    command = Mock(side_effect=spawn)
    monkeypatch.setattr(hook.subprocess, "Popen", command)
    caller = threading.Thread(target=launch)
    try:
        with path.with_suffix(".lock").open("a") as worker:
            hook.fcntl.flock(worker, hook.fcntl.LOCK_EX)
            with path.with_suffix(".registration.lock").open("a") as delivery:
                hook.fcntl.flock(delivery, hook.fcntl.LOCK_EX)
                caller.start()
                detached_before_release = returned.wait(timeout=0.5)
                watch.assert_not_called()
    finally:
        caller.join(timeout=5)
        for child in children:
            child.join(timeout=5)
    assert detached_before_release
    assert not caller.is_alive()
    assert all(not child.is_alive() for child in children)
    assert results == [0]
    command.assert_called_once()
    assert command.call_args.args[0][-2:] == ["run", str(path)]
    watch.assert_called_once()


@pytest.mark.parametrize("entry", ["launch", "run"])
def test_expiry_before_worker_start_deactivates_registration(
    tmp_path, monkeypatch, entry
):
    """An expired arm cannot remain reported active when no watcher starts."""
    path, _ = config(tmp_path, expires_at=0)
    command = Mock(side_effect=lambda *args, **kwargs: hook.run(path))
    monkeypatch.setattr(hook.subprocess, "Popen", command)
    monkeypatch.setattr(watcher, "watch", Mock())
    getattr(hook, entry)(path)
    assert not json.loads(path.read_text())["active"]
    if entry == "launch":
        command.assert_called_once()
    else:
        command.assert_not_called()


@pytest.mark.parametrize("event", ["watch_timeout", "watch_failed"])
def test_new_explicit_arm_redelivers_identical_terminal_event(
    tmp_path, monkeypatch, event
):
    """A new bounded watch gets its own terminal receipt on the same PR head."""
    path, value = config(tmp_path)
    command = Mock(return_value=subprocess.CompletedProcess([], 0, "owner\n", ""))
    monkeypatch.setattr(hook.subprocess, "run", command)
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    assert hook.deliver(path, value, [{"event": event}], HEAD)
    value["active"] = False
    watcher.save(path, value)
    hook.arm(
        hook.argparse.Namespace(
            thread=THREAD, repo="o/r", pr=1, interval=1, timeout=100
        )
    )
    armed = json.loads(path.read_text())
    assert hook.deliver(path, armed, [{"event": event}], HEAD)
    assert hook.deliver(path, armed, [{"event": event}], HEAD)
    queues = [call for call in command.call_args_list if call.args[0][0] == "codex"]
    assert len(queues) == 2


@pytest.mark.parametrize("write_number", [1, 2])
def test_disarm_survives_worker_registration_writes(
    tmp_path, monkeypatch, write_number
):
    """Disarm racing startup or shutdown must win over the worker's stale copy."""
    path, _ = config(tmp_path)
    monkeypatch.setattr(hook, "registration", lambda thread: path)
    monkeypatch.setattr(
        hook.sys, "argv", ["watch_pr_hook.py", "disarm", "--thread", THREAD]
    )
    original_save = watcher.save
    worker = threading.current_thread()
    disarm_thread = None
    writes = 0
    results = []

    def save(target, value):
        """Schedule disarm precisely between a worker's config read and save."""
        nonlocal writes, disarm_thread
        if target == path and threading.current_thread() is worker:
            writes += 1
            if writes == write_number:
                disarm_thread = threading.Thread(
                    target=lambda: results.append(hook.main())
                )
                disarm_thread.start()
                disarm_thread.join(timeout=0.1)
        original_save(target, value)

    def watch(args, notify, stop):
        """Complete an open-PR watch without changing registration state."""
        original_save(args.state, {"pr_state": "open"})
        return 0

    monkeypatch.setattr(watcher, "save", save)
    monkeypatch.setattr(watcher, "watch", watch)
    assert hook.run(path) == 0
    assert disarm_thread is not None
    disarm_thread.join(timeout=5)
    assert not disarm_thread.is_alive()
    assert results == [0]
    assert not json.loads(path.read_text())["active"]


def test_callback_watch_ignores_quiet_and_self_then_stops_after_accepted_delivery(
    tmp_path, monkeypatch
):
    """The real watch and delivery boundary advances only after queue acceptance."""
    path, value = config(tmp_path)
    empty = {"head": HEAD, "state": "open", "records": [], "checks": []}
    own = {
        "id": 1,
        "kind": "issue_comment",
        "body": "own reply",
        "user": {"login": "owner"},
        "html_url": "https://github.com/o/r/pull/1#own",
    }
    other = {**own, "id": 2, "user": {"login": "reviewer"}, "body": "feedback"}
    snapshots = Mock(
        side_effect=[
            empty,
            empty,
            {**empty, "records": [own]},
            {**empty, "records": [own, other]},
        ]
    )
    monkeypatch.setattr(watcher, "snapshot", snapshots)
    monkeypatch.setattr(watcher.time, "sleep", Mock())
    command = Mock(return_value=subprocess.CompletedProcess([], 0, "Queued", ""))
    monkeypatch.setattr(hook.subprocess, "run", command)
    assert hook.run(path) == 0
    assert snapshots.call_count == 4
    command.assert_called_once()
    assert json.loads(path.read_text())["expires_at"] == value["expires_at"]
    state = json.loads(path.with_suffix(".watch.json").read_text())
    assert len(state["seen"]) == 2
