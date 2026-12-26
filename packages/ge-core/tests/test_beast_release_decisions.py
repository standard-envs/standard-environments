"""Fast, boundary-mocked tests of the beast release script."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "infra/beast/release.sh"
COMMIT = "a" * 40


@pytest.mark.parametrize(
    "service_load", ["loaded", "not-found", "lookup-fail", "stop-fail"]
)
def test_cli_cleanup_stops_loaded_followup_before_relinking(
    tmp_path: Path, service_load: str
) -> None:
    """Cleanup stops a loaded follow-up before making checkout safe to update."""
    note = (ROOT / "okf/architectures/live-events.md").read_text()
    block = note.split(
        "retire its installed user unit and retain the one-shot service:", 1
    )[1]
    script = block.split("```bash\n", 1)[1].split("  ```", 1)[0]
    script = "\n".join(line.removeprefix("  ") for line in script.splitlines())
    mock = tmp_path / "mock.sh"
    mock.write_text(
        'systemctl() { printf "%s\\n" "$*" >>"$CALLS"; case "$*" in\n'
        "  *'show -p ActiveState'*) echo inactive ;;\n"
        "  *'show -p LoadState'*ge-cli-run-followup.timer*) echo not-found ;;\n"
        "  *'show -p LoadState'*ge-cli-run-followup.service*)\n"
        '    [[ $SERVICE_LOAD != lookup-fail ]] || return 1; echo "$SERVICE_LOAD" ;;\n'
        "  *'stop ge-cli-run-followup.service'*) [[ $SERVICE_LOAD != stop-fail ]] ;;\n"
        "esac; }\n"
    )
    calls = tmp_path / "calls"
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "BASH_ENV": str(mock),
            "CALLS": str(calls),
            "SERVICE_LOAD": service_load,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    commands = calls.read_text().splitlines()
    stop = "--user stop ge-cli-run-followup.service"
    if service_load in {"lookup-fail", "stop-fail"}:
        assert result.returncode != 0
        assert not any(" link " in c for c in commands)
        return
    assert result.returncode == 0, result.stderr
    assert (stop in commands) == (service_load == "loaded")
    if service_load == "loaded":
        assert commands.index(stop) < next(
            i for i, c in enumerate(commands) if " link " in c
        )


MOCKS = r"""
mkdir() { :; }
flock() {
  printf 'flock <%s>\n' "$*" >>"$TEST_LOG"
  [[ "$*" != '-w 240 8' || "${TEST_HEALER_LOCK_FAIL:-}" != 1 ]]
}
sed() {
  case "$*" in
    *GE_TEMPORAL__ENDPOINT*) printf '%s\n' 'temporal.example:7233' ;;
    *GE_TEMPORAL__NAMESPACE*) printf '%s\n' 'dataset' ;;
    *GE_TEMPORAL__TLS_CA_FILE*) printf '%s\n' "${TEST_CA:-}" ;;
    *GE_TEMPORAL__TLS_CERT_FILE*) printf '%s\n' "${TEST_CERT:-}" ;;
    *GE_TEMPORAL__TLS_KEY_FILE*) printf '%s\n' "${TEST_KEY:-}" ;;
    *GE_TEMPORAL__TLS_SERVER_NAME*) printf '%s\n' "${TEST_NAME:-}" ;;
    *) while IFS= read -r line; do printf '%s\n' "$line"; done ;;
  esac
}
tail() { while IFS= read -r line; do printf '%s\n' "$line"; done; }
command() {
  if [[ "$1" == -v && "$2" == temporal && "${TEST_MISSING_CLI:-}" == 1 ]]; then
    return 1
  fi
  builtin command "$@"
}
temporal() {
  printf 'temporal' >>"$TEST_LOG"
  printf ' <%s>' "$@" >>"$TEST_LOG"
  printf '\n' >>"$TEST_LOG"
  case "$1 $2" in
    'workflow list')
      local n=0
      [[ ! -f "$TEST_COUNT" ]] || IFS= read -r n <"$TEST_COUNT"
      n=$((n + 1)); printf '%s\n' "$n" >"$TEST_COUNT"
      if (( n <= ${TEST_LIST_FAILS:-0} )); then
        printf 'listing unavailable\n' >&2; return 1
      fi
      local clause='TaskQueue="ge-dataset-publish" AND ExecutionStatus="Running"'
      local types=' AND WorkflowType IN ('
      case "$*" in
        *"$clause$types"*"\"${TEST_WORKFLOW:-none}\""*)
          printf '[{"execution":{"workflowId":"job-1","runId":"run-1"}}]\n' ;;
        *) printf '[]\n' ;;
      esac ;;
    'workflow result') return "${TEST_RESULT_EXIT:-0}" ;;
    'workflow describe')
      printf '{"workflowExecutionInfo":{"status":"%s"}}\n' "${TEST_STATUS:-RUNNING}" ;;
    *) printf 'unexpected temporal call\n' >&2; return 1 ;;
  esac
}
jq() { "$TEST_JQ" "$@"; }
systemctl() {
  printf 'systemctl <%s>\n' "$*" >>"$TEST_LOG"
  case "$*" in
    *'is-active ge-release-apply'*)
      printf '%s\n' "${TEST_UNIT_STATE:-inactive}" ;;
    *'restart ge-release-apply'*)
      if [[ -z "${TEST_UNIT_STATE:-}" || "${TEST_UNIT_UNLOADED:-}" == 1 ]]; then
        echo 'unit not found' >&2
        return 1
      fi
      cat "$GE_RELEASE_STATE/release-pending" >>"$TEST_LOG" ;;
    *'show -p NRestarts'*) printf '0\n' ;;
    *'is-active --quiet ge-release-healer.timer'*)
      [[ "${TEST_TIMER_STATE:-inactive}" == active ]] ;;
    *'show -p LoadState'*)
      [[ "${TEST_HEALER_LOOKUP_FAIL:-}" != 1 ]] || return 1
      printf '%s\n' "${TEST_HEALER_LOAD:-loaded}" ;;
    *'show -p ExecStart'*)
      case "${TEST_HEALER_EXEC:-legacy}" in
        legacy) printf '%s\n' 'ExecStart={ path=/old/python ; argv[]=/old/python ; }' ;;
        locked) printf '%s%s%s\n' \
          'ExecStart={ path=/usr/bin/flock ; argv[]=/usr/bin/flock ' \
          "$GE_RELEASE_STATE/healer.lock" ' python scripts/release_healer.py ; }' ;;
        other-lock) printf '%s%s\n' \
          'ExecStart={ path=/usr/bin/flock ; argv[]=/usr/bin/flock ' \
          '/other/lock python scripts/release_healer.py ; }' ;;
        *) printf 'unknown healer fixture\n' >&2; return 1 ;;
      esac ;;
    *'stop ge-release-healer.service'*)
      [[ "${TEST_HEALER_STOP_FAIL:-}" != 1 ]] || return 1 ;;
    *'restart ge-dataset-orchestrator'*)
      [[ "${TEST_RESTART_FAIL:-}" != 1 ]] || return 1 ;;
    *'is-active --quiet ge-dataset-orchestrator'*)
      [[ "${TEST_SETTLE_FAIL:-}" != 1 ]] || return 1 ;;
    *'--user link '*)
      [[ "${TEST_LINK_FAIL:-}" != 1 ]] || return 1 ;;
  esac
}
systemd-run() {
  printf 'systemd-run <%s>\n' "$*" >>"$TEST_LOG"
  if [[ "${TEST_UNIT_STATE:-}" == deactivating || "${TEST_CREATE_FAIL:-}" == 1 ]]; then
    echo 'unit already exists' >&2
    return 1
  fi
}
cp() { /bin/cp "$@"; }
mv() { /bin/mv "$@"; }
cut() { while IFS=$'\t' read -r first rest; do printf '%s\n' "$first"; done; }
tr() { while IFS= read -r line; do printf '%s' "$line"; done; }
git() {
  printf 'git <%s>\n' "$*" >>"$TEST_LOG"
  [[ "${TEST_CHECKOUT_FAIL:-}" != 1 || "$*" != *" checkout "* ]]
}
uv() {
  printf 'uv <%s>\n' "$*" >>"$TEST_LOG"
  [[ "${TEST_SYNC_FAIL:-}" != 1 || "$1" != sync ]]
}
ln() { :; }
sleep() { printf 'sleep <%s>\n' "$*" >>"$TEST_LOG"; }
cat() {
  [[ -r "$1" ]] || return 1
  while IFS= read -r line; do printf '%s\n' "$line"; done <"$1"
}
tailscale() { printf 'tailscale <%s>\n' "$*" >>"$TEST_LOG"; }
rm() { /bin/rm "$@"; }
printf -v script_name '%q' "$TEST_SCRIPT"
eval "function ${script_name}() { /bin/bash \"\$TEST_SCRIPT\" \"\$@\"; }"
"""


@pytest.fixture
def release_box(tmp_path: Path):
    """Install shell-function boundaries without a CLI, service or sleep."""
    state = tmp_path / "state"
    state.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    envfile = tmp_path / "mocks.sh"
    envfile.write_text(MOCKS)
    log = tmp_path / "calls"
    jq = shutil.which("jq")
    assert jq is not None
    env = {
        "HOME": str(home),
        "PATH": "/nonexistent",
        "BASH_ENV": str(envfile),
        "GE_RELEASE_STATE": str(state),
        "GE_RELEASE_WORKTREE": str(home),
        "XDG_RUNTIME_DIR": str(tmp_path),
        "TEST_LOG": str(log),
        "TEST_COUNT": str(tmp_path / "count"),
        "TEST_SCRIPT": str(SCRIPT),
        "TEST_JQ": jq,
    }

    def run(workflow: str, *, apply: bool = False, **overrides: str):
        """Execute the real release with the chosen visibility result."""
        # Review note: no observed timeout supports extending this deadline.
        return subprocess.run(
            ["/bin/bash", str(SCRIPT), "--apply" if apply else COMMIT],
            env={**env, "TEST_WORKFLOW": workflow, **overrides},
            text=True,
            capture_output=True,
            timeout=3,
            check=False,
        )

    return state, log, run


def test_open_images_workflow_defers_before_checkout(release_box) -> None:
    """An image build is protected from a dataset-worker restart."""
    state, log, run = release_box
    result = run("DatasetImagesWorkflow")
    assert result.returncode == 0, result.stderr
    assert (state / "release-pending").read_text().strip() == COMMIT
    calls = log.read_text()
    assert '"DatasetImagesWorkflow"' in calls
    assert "systemd-run" in calls
    assert "git <" not in calls
    restart = "systemctl <--user restart ge-release-apply>"
    assert calls.index(restart) < calls.index("systemd-run")
    assert "systemctl <--user restart" not in calls.replace(restart, "", 1)
    assert "unit not found" not in result.stderr


def test_open_publish_workflow_defers_before_checkout(release_box) -> None:
    """A publication run prevents a dataset-worker restart."""
    state, log, run = release_box
    result = run("DatasetPublishWorkflow")
    assert result.returncode == 0, result.stderr
    assert (state / "release-pending").read_text().strip() == COMMIT
    assert "git <" not in log.read_text()


def test_open_followup_workflow_defers_before_checkout(release_box) -> None:
    """A follow-up import is protected from a dataset-worker restart."""
    state, log, run = release_box
    result = run("DatasetCliRunFollowupWorkflow")
    assert result.returncode == 0, result.stderr
    assert (state / "release-pending").read_text().strip() == COMMIT
    assert '"DatasetCliRunFollowupWorkflow"' in log.read_text()
    assert "git <" not in log.read_text()


def test_unprotected_workflow_releases_immediately(release_box) -> None:
    """A resumable workflow cannot hold a release open."""
    state, log, run = release_box
    result = run("RunnerPublicationWorkflow")
    assert result.returncode == 0, result.stderr
    assert not (state / "release-pending").exists()
    calls = log.read_text()
    assert "git <" in calls
    assert "systemctl <--user restart ge-dataset-orchestrator>" in calls
    assert "systemd-run" not in calls


def test_force_releases_over_open_workflow(release_box) -> None:
    """An explicit force bypasses listing and restarts the worker."""
    state, log, run = release_box
    result = run("DatasetPublishWorkflow", GE_RELEASE_FORCE="1")
    assert result.returncode == 0, result.stderr
    assert not (state / "release-pending").exists()
    calls = log.read_text()
    assert "temporal" not in calls
    assert "systemctl <--user restart ge-dataset-orchestrator>" in calls


def test_newest_commit_replaces_pending_without_a_second_unit(release_box) -> None:
    """A second deploy updates the handoff for the existing apply unit."""
    state, log, run = release_box
    (state / "release-pending").write_text("b" * 40 + "\n")
    result = run("DatasetPublishWorkflow", TEST_UNIT_STATE="active")
    assert result.returncode == 0, result.stderr
    assert (state / "release-pending").read_text().strip() == COMMIT
    assert "systemd-run" not in log.read_text()


@pytest.mark.parametrize("unloaded", ["0", "1"])
def test_deferral_dispatches_after_an_active_unit_read_an_empty_marker(
    release_box, unloaded: str
) -> None:
    """An exiting waiter must restart or be recreated with the new marker."""
    state, log, run = release_box
    result = run(
        "DatasetImagesWorkflow", TEST_UNIT_STATE="active", TEST_UNIT_UNLOADED=unloaded
    )
    assert result.returncode == 0, result.stderr
    assert (state / "release-pending").read_text().strip() == COMMIT
    calls = log.read_text()
    restart = "systemctl <--user restart ge-release-apply>"
    assert restart in calls
    assert calls.index("flock <9>") < calls.index(restart)
    if unloaded == "1":
        assert calls.index(restart) < calls.index("systemd-run")
        assert "--unit=ge-release-apply" in calls
    else:
        assert f"{restart}\n{COMMIT}\n" in calls
        assert "systemd-run" not in calls


def test_stopping_waiter_restarts_while_it_still_owns_the_name(release_box) -> None:
    """A stopping transient cannot be recreated until systemd unloads it."""
    state, log, run = release_box
    result = run("DatasetImagesWorkflow", TEST_UNIT_STATE="deactivating")
    assert result.returncode == 0, result.stderr
    assert (state / "release-pending").read_text().strip() == COMMIT
    calls = log.read_text()
    assert f"systemctl <--user restart ge-release-apply>\n{COMMIT}\n" in calls
    assert "systemd-run" not in calls


def test_failed_dispatch_reports_both_errors_and_keeps_pending(release_box) -> None:
    """A failed handoff must identify the commit and both dispatch failures."""
    state, log, run = release_box
    result = run("DatasetPublishWorkflow", TEST_CREATE_FAIL="1")
    assert result.returncode != 0
    assert (state / "release-pending").read_text().strip() == COMMIT
    assert "Worker restart deferred" not in result.stdout
    assert COMMIT in result.stderr
    assert (
        "restart ge-release-apply" in result.stderr
        and "unit not found" in result.stderr
    )
    assert "systemd-run" in result.stderr and "unit already exists" in result.stderr
    assert "git <" not in log.read_text()


def test_apply_waits_then_restarts_the_pending_commit(release_box) -> None:
    """The apply unit waits for the run before deploying its pending commit."""
    state, log, run = release_box
    (state / "release-pending").write_text(COMMIT + "\n")
    result = run("DatasetPublishWorkflow", apply=True)
    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert calls.index("<workflow> <result>") < calls.index(
        f"checkout --quiet --detach {COMMIT}"
    )
    assert f"checkout --quiet --detach {COMMIT}" in calls
    assert calls.index("flock <9>") < calls.index("git <")
    assert "systemctl <--user restart ge-dataset-orchestrator>" in calls
    assert not (state / "release-pending").exists()


def test_apply_child_restart_failure_preserves_pending(release_box) -> None:
    """A failed recursive release exits the waiter without clearing its marker."""
    state, log, run = release_box
    pending = state / "release-pending"
    pending.write_text(COMMIT + "\n")
    result = run("", apply=True, TEST_RESTART_FAIL="1")
    assert "systemctl <--user restart ge-dataset-orchestrator>" in log.read_text()
    assert result.returncode == 2, result.stderr
    assert pending.read_text().strip() == COMMIT


@pytest.mark.parametrize("force", ["", "1"])
@pytest.mark.parametrize(
    "failure",
    ["TEST_CHECKOUT_FAIL", "TEST_SYNC_FAIL", "TEST_RESTART_FAIL", "TEST_SETTLE_FAIL"],
)
def test_early_failure_leaves_older_release_for_waiter(
    release_box, force: str, failure: str
) -> None:
    """The waiter can still apply its pending release until a replacement settles."""
    state, log, run = release_box
    old = "b" * 40
    pending = state / "release-pending"
    pending.write_text(old + "\n")
    result = run("", GE_RELEASE_FORCE=force, TEST_UNIT_STATE="active", **{failure: "1"})
    assert result.returncode == 1, result.stderr
    assert f"ge-dataset-orchestrator runs {COMMIT}" not in result.stdout
    assert pending.read_text().strip() == old
    waiter = run("", apply=True)
    assert waiter.returncode == 0, waiter.stderr
    assert f"checkout --quiet --detach {old}" in log.read_text()
    assert f"ge-dataset-orchestrator runs {old}" in waiter.stdout
    assert not pending.exists()


@pytest.mark.parametrize("force", ["", "1"])
def test_late_failure_cannot_revive_an_older_release(
    release_box, tmp_path: Path, force: str
) -> None:
    """An older waiter waking after a healer failure must leave the new worker up."""
    state, log, run = release_box
    old = "b" * 40
    pending = state / "release-pending"
    pending.write_text(old + "\n")
    healer = tmp_path / "home/infra/beast/ge-release-healer"
    healer.parent.mkdir(parents=True)
    healer.with_suffix(".service").touch()
    healer.with_suffix(".timer").touch()
    result = run(
        "",
        GE_RELEASE_FORCE=force,
        TEST_UNIT_STATE="active",
        TEST_LINK_FAIL="1",
    )
    assert result.returncode == 1, result.stderr
    assert f"ge-dataset-orchestrator runs {COMMIT}" in result.stdout
    assert "systemctl <--user link " in log.read_text()
    waiter = run("", apply=True)
    assert waiter.returncode == 0, waiter.stderr
    assert f"checkout --quiet --detach {old}" not in log.read_text()
    assert not pending.exists()


def test_release_retires_an_installed_healer_timer(release_box, tmp_path: Path) -> None:
    """A release stops the existing timer and leaves the service for manual use."""
    _, log, run = release_box
    healer = tmp_path / "home/infra/beast/ge-release-healer"
    healer.parent.mkdir(parents=True)
    healer.with_suffix(".service").touch()
    healer.with_suffix(".timer").touch()
    units = tmp_path / "config/systemd/user"
    units.mkdir(parents=True)
    (units / "ge-release-healer.timer").symlink_to(healer.with_suffix(".timer"))

    result = run(
        "", XDG_CONFIG_HOME=str(tmp_path / "config"), TEST_TIMER_STATE="active"
    )

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "systemctl <--user stop ge-release-healer.timer>" in calls
    assert "systemctl <--user disable ge-release-healer.timer>" in calls
    assert (
        calls.index("systemctl <--user stop ge-release-healer.timer>")
        < calls.index("systemctl <--user stop ge-release-healer.service>")
        < calls.index("checkout --quiet --detach")
    )
    assert "enable --now ge-release-healer.timer" not in calls
    assert f"systemctl <--user link {healer}.service>" in calls
    assert not (units / "ge-release-healer.timer").is_symlink()


def test_release_locks_healer_before_checkout(release_box, tmp_path: Path) -> None:
    """The release holds the healer lock before changing the shared worktree."""
    _, log, run = release_box
    state = tmp_path / "home/.local/state/ge"
    state.mkdir(parents=True)

    result = run("", GE_RELEASE_STATE=str(state))

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert (state / "healer.lock").exists()
    assert calls.index("flock <-w 240 8>") < calls.index("checkout --quiet --detach")


def test_healer_service_uses_release_state_lock() -> None:
    """The oneshot acquires the same lock file as the release."""
    unit = (ROOT / "infra/beast/ge-release-healer.service").read_text()
    assert (
        "ExecStart=/usr/bin/flock %h/.local/state/ge/healer.lock "
        "%h/ge-release/.venv/bin/python scripts/release_healer.py"
    ) in unit


def test_healer_lock_timeout_leaves_checkout_untouched(release_box) -> None:
    """A release cannot mutate its worktree without the healer lock."""
    _, log, run = release_box

    result = run("", TEST_HEALER_LOCK_FAIL="1")

    assert result.returncode == 1, result.stderr
    calls = log.read_text()
    assert "flock <-w 240 8>" in calls
    assert "checkout --quiet --detach" not in calls


def test_release_stops_a_loaded_legacy_healer_without_timer(release_box) -> None:
    """A loaded legacy unit is stopped even when no timer link exists."""
    _, log, run = release_box
    result = run("", TEST_HEALER_EXEC="legacy")

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "systemctl <--user show -p ExecStart ge-release-healer.service>" in calls
    assert calls.index(
        "systemctl <--user stop ge-release-healer.service>"
    ) < calls.index("checkout --quiet --detach")


def test_release_leaves_a_locked_healer_waiting(release_box, tmp_path: Path) -> None:
    """A locked unit can wait for the release instead of being stopped."""
    _, log, run = release_box
    timer = tmp_path / "timer"
    timer.touch()
    units = tmp_path / "config/systemd/user"
    units.mkdir(parents=True)
    (units / "ge-release-healer.timer").symlink_to(timer)

    result = run(
        "", XDG_CONFIG_HOME=str(tmp_path / "config"), TEST_HEALER_EXEC="locked"
    )

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "systemctl <--user show -p ExecStart ge-release-healer.service>" in calls
    assert "systemctl <--user stop ge-release-healer.service>" not in calls
    assert "checkout --quiet --detach" in calls


def test_release_stops_a_healer_using_a_different_lock(release_box) -> None:
    """An unrelated flock does not serialize the healer with this release."""
    _, log, run = release_box

    result = run("", TEST_HEALER_EXEC="other-lock")

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert calls.index(
        "systemctl <--user stop ge-release-healer.service>"
    ) < calls.index("checkout --quiet --detach")


def test_release_stops_active_timer_without_unit_file(release_box) -> None:
    """A running timer without its file must stop before checkout."""
    _, log, run = release_box

    result = run("", TEST_TIMER_STATE="active")

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert calls.index("systemctl <--user stop ge-release-healer.timer>") < calls.index(
        "checkout --quiet --detach"
    )


def test_unknown_healer_fixture_fails_before_checkout(release_box) -> None:
    """A misspelled ExecStart fixture must not mimic a legacy unit."""
    _, log, run = release_box

    result = run("", TEST_HEALER_EXEC="misspelled")

    assert result.returncode == 1
    calls = log.read_text()
    assert "systemctl <--user show -p ExecStart ge-release-healer.service>" in calls
    assert "checkout --quiet --detach" not in calls


@pytest.mark.parametrize(
    "failure", ["TEST_HEALER_LOOKUP_FAIL", "TEST_HEALER_STOP_FAIL"]
)
def test_release_does_not_checkout_when_legacy_stop_fails(
    release_box, failure: str
) -> None:
    """A failed service lookup or stop cannot lead to checkout."""
    _, log, run = release_box

    result = run("", **{failure: "1"})

    assert result.returncode == 1
    calls = log.read_text()
    assert (
        "systemctl <--user show -p LoadState --value ge-release-healer.service>"
        in calls
    )
    assert "checkout --quiet --detach" not in calls
    if failure == "TEST_HEALER_STOP_FAIL":
        assert "systemctl <--user stop ge-release-healer.service>" in calls


def test_release_skips_a_missing_legacy_healer(release_box, tmp_path: Path) -> None:
    """A timer link without a service does not block retirement."""
    _, log, run = release_box
    units = tmp_path / "config/systemd/user"
    units.mkdir(parents=True)
    (units / "ge-release-healer.timer").symlink_to(tmp_path / "missing")

    result = run(
        "", XDG_CONFIG_HOME=str(tmp_path / "config"), TEST_HEALER_LOAD="not-found"
    )

    assert result.returncode == 0, result.stderr
    assert "systemctl <--user stop ge-release-healer.service>" not in log.read_text()


def test_release_disables_an_inactive_healer_timer(release_box, tmp_path: Path) -> None:
    """An inactive but enabled timer is disabled without a stop."""
    _, log, run = release_box
    timer = tmp_path / "timer"
    timer.touch()
    units = tmp_path / "config/systemd/user"
    units.mkdir(parents=True)
    (units / "ge-release-healer.timer").symlink_to(timer)

    result = run(
        "", XDG_CONFIG_HOME=str(tmp_path / "config"), TEST_TIMER_STATE="inactive"
    )

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "systemctl <--user stop ge-release-healer.timer>" not in calls
    assert "systemctl <--user disable ge-release-healer.timer>" in calls
    assert not (units / "ge-release-healer.timer").is_symlink()


@pytest.mark.parametrize("direct_link", [True, False])
def test_release_removes_dangling_healer_timer_links(
    release_box, tmp_path: Path, direct_link: bool
) -> None:
    """A prior missing unit cannot leave its timer links behind."""
    _, log, run = release_box
    units = tmp_path / "config/systemd/user"
    wants = units / "timers.target.wants"
    wants.mkdir(parents=True)
    if direct_link:
        (units / "ge-release-healer.timer").symlink_to(tmp_path / "missing")
    (wants / "ge-release-healer.timer").symlink_to(units / "ge-release-healer.timer")

    result = run(
        "", XDG_CONFIG_HOME=str(tmp_path / "config"), TEST_TIMER_STATE="inactive"
    )

    assert result.returncode == 0, result.stderr
    assert "systemctl <--user disable ge-release-healer.timer>" not in log.read_text()
    assert not (units / "ge-release-healer.timer").is_symlink()
    assert not (wants / "ge-release-healer.timer").is_symlink()


def test_apply_listing_failure_preserves_pending_for_systemd_retry(release_box) -> None:
    """A failed apply listing exits for systemd to retry the unit."""
    state, log, run = release_box
    (state / "release-pending").write_text(COMMIT + "\n")
    result = run("DatasetPublishWorkflow", apply=True, TEST_LIST_FAILS="1")
    assert result.returncode == 1
    assert (state / "release-pending").read_text().strip() == COMMIT
    calls = log.read_text()
    assert calls.count("<workflow> <list>") == 1
    assert "git <" not in calls


@pytest.mark.parametrize(
    "status,expected",
    [
        ("WORKFLOW_EXECUTION_STATUS_COMPLETED", 0),
        ("WORKFLOW_EXECUTION_STATUS_FAILED", 0),
        ("WORKFLOW_EXECUTION_STATUS_CANCELED", 0),
        ("WORKFLOW_EXECUTION_STATUS_TERMINATED", 0),
        ("WORKFLOW_EXECUTION_STATUS_TIMED_OUT", 0),
        ("WORKFLOW_EXECUTION_STATUS_CONTINUED_AS_NEW", 0),
        ("WORKFLOW_EXECUTION_STATUS_RUNNING", 1),
    ],
)
def test_failed_wait_checks_terminal_status(
    release_box, status: str, expected: int
) -> None:
    """A failed wait advances only when Temporal says that run ended."""
    _state, log, run = release_box
    result = run(
        "DatasetPublishWorkflow", apply=True, TEST_RESULT_EXIT="1", TEST_STATUS=status
    )
    assert result.returncode == expected, result.stderr
    calls = log.read_text()
    assert "<workflow> <result>" in calls
    assert "<workflow> <describe>" in calls
    assert "git <" not in calls


def test_failed_listing_retries_without_releasing(release_box) -> None:
    """A permanently unavailable listing fails closed with retry evidence."""
    state, log, run = release_box
    result = run("DatasetPublishWorkflow", TEST_LIST_FAILS="4")
    assert result.returncode == 70
    assert not (state / "release-pending").exists()
    calls = log.read_text()
    assert calls.count("<workflow> <list>") == 4
    assert "sleep <2>" in calls and "sleep <4>" in calls and "sleep <8>" in calls
    assert "tailscale <status --peers=false>" in calls
    assert "listing try 4 of 4 failed" in result.stderr
    assert "git <" not in calls


def test_tls_values_reach_temporal_unchanged(release_box) -> None:
    """Configured TLS values become arguments of the real CLI call."""
    _state, log, run = release_box
    result = run(
        "DatasetImagesWorkflow",
        TEST_CA="ca file",
        TEST_CERT="cert file",
        TEST_KEY="key file",
        TEST_NAME="temporal.internal",
    )
    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    for option, value in [
        ("--address", "temporal.example:7233"),
        ("--namespace", "dataset"),
        ("--tls-ca-path", "ca file"),
        ("--tls-cert-path", "cert file"),
        ("--tls-key-path", "key file"),
        ("--tls-server-name", "temporal.internal"),
    ]:
        assert f"<{option}> <{value}>" in calls


def test_missing_cli_fails_before_release(release_box) -> None:
    """A missing Temporal CLI cannot be mistaken for an idle worker."""
    state, log, run = release_box
    result = run("DatasetPublishWorkflow", TEST_MISSING_CLI="1")
    assert result.returncode == 70
    assert "temporal is not on PATH" in result.stderr
    assert not (state / "release-pending").exists()
    assert not log.exists() or "git <" not in log.read_text()


def test_transient_listing_failure_retries_and_then_defers(release_box) -> None:
    """A later successful listing is used after failure-only backoff."""
    state, log, run = release_box
    result = run("DatasetImagesWorkflow", TEST_LIST_FAILS="2")
    assert result.returncode == 0, result.stderr
    assert (state / "release-pending").read_text().strip() == COMMIT
    calls = log.read_text()
    assert calls.count("<workflow> <list>") == 3
    assert "sleep <2>" in calls and "sleep <4>" in calls
    assert "sleep <8>" not in calls
    assert "git <" not in calls


def test_failed_restart_keeps_pending_commit(release_box) -> None:
    """A restart failure cannot discard a still-pending release."""
    state, log, run = release_box
    (state / "release-pending").write_text(COMMIT + "\n")
    result = run("RunnerPublicationWorkflow", TEST_RESTART_FAIL="1")
    assert result.returncode != 0
    assert (state / "release-pending").read_text().strip() == COMMIT
    assert "systemctl <--user restart ge-dataset-orchestrator>" in log.read_text()
