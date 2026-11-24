"""infra/beast/release.sh against stub temporal, git, uv, systemctl and systemd-run:
a release waits for open dataset runs, then applies the newest commit."""

from __future__ import annotations

import ast
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "infra" / "beast" / "release.sh"
MAIN = ROOT / "services" / "orchestrator" / "src" / "ge_orchestrator" / "main.py"
OLD = "a" * 40
NEW = "b" * 40


def _private_jq(bin_dir: Path) -> None:
    """Expose this machine's jq on the unit's private PATH.
    That PATH is only /usr/bin:/bin, which has no Homebrew jq."""
    found = shutil.which("jq")
    if found is None:
        return
    tool = bin_dir / "jq"
    tool.write_text(f'#!/usr/bin/env bash\nexec {shlex.quote(found)} "$@"\n')
    tool.chmod(0o755)


def _bash() -> str:
    """The shell that runs the script.
    Bash 3.2 runs it; each substitution checks its own status."""
    # Review (PR 2718), shown invalid: run and _apply both call this, so the
    # bash 3.2 choice stays one place. Inlining "bash" would let one site drift.
    return "bash"


def _link_tools(tools: Path, directories: tuple[Path, ...]) -> None:
    """Symlink every tool except jq, once.
    A dangling link is present, so exists() would link the same name twice."""
    for directory in directories:
        for entry in directory.iterdir():
            if entry.name == "jq":
                continue
            dest = tools / entry.name
            if dest.is_symlink() or dest.exists():
                continue
            dest.symlink_to(entry)


#: Every workflow the dataset worker registers, decided once: a restart either must
#: wait for it (the script's `protected` list) or may interrupt it.
PROTECTED = {"DatasetPublishWorkflow", "DatasetImagesWorkflow"}
EXEMPT = {
    # Open for days and resumable, so waiting would block every deploy.
    "RunnerPublicationWorkflow",
    # Short; a restart retries them at once.
    "CatalogSyncWorkflow",
    "ImageLivenessWorkflow",
}

STUBS = {
    "temporal": """#!/usr/bin/env bash
echo "temporal $*" >>"$HOME/fake/calls"
{ echo CALL; printf 'ARG:%s\n' "$@"; } >>"$HOME/fake/argv"
case "$1 $2" in
  "workflow describe")
    [[ ! -e "$HOME/fake/describe-fails" ]] || exit 1
    status="$(cat "$HOME/fake/describe-status" 2>/dev/null || echo RUNNING)"
    jq -n --arg s "WORKFLOW_EXECUTION_STATUS_${status}" \
      '{workflowExecutionInfo: {status: $s}}' ;;
  "workflow list")
    [[ ! -e "$HOME/fake/list-fails" ]] || exit 1
    n=$(( $(cat "$HOME/fake/n" 2>/dev/null || echo 0) + 1 )); echo "$n" >"$HOME/fake/n"
    [[ "$n" != "$(cat "$HOME/fake/list-fails-at" 2>/dev/null)" ]] || exit 1
    [[ "$n" -gt "$(cat "$HOME/fake/list-fails-until" 2>/dev/null || echo 0)" ]] || {
      echo "Error: failed reaching server: context deadline exceeded" >&2; exit 1; }
    [[ ! -e "$HOME/fake/list-warns" ]] || echo "Warning: a deprecated flag" >&2
    f="$HOME/fake/running.$n"; [[ -e "$f" ]] || f="$HOME/fake/running"
    jq -nR '[inputs | select(length > 0)
      | {execution: {workflowId: ., runId: (. + "-run")}}]' <"$f" ;;
  "workflow result")
    [[ ! -e "$HOME/fake/result-fails" ]] || exit 1
    while [[ "$1" != --workflow-id ]]; do shift; done
    [[ ! -e "$HOME/fake/result-keeps" ]] || exit 0
    grep -vx "$2" "$HOME/fake/running" >"$HOME/fake/running.tmp" || true
    mv "$HOME/fake/running.tmp" "$HOME/fake/running" ;;
esac
""",
    "git": """#!/usr/bin/env bash
echo "git $*" >>"$HOME/fake/calls"
[[ ! -e "$HOME/fake/git-fails" ]] || exit 1
""",
    "uv": """#!/usr/bin/env bash
echo "uv $*" >>"$HOME/fake/calls"
""",
    "sleep": """#!/usr/bin/env bash
echo "sleep $*" >>"$HOME/fake/calls"
""",
    "tailscale": """#!/usr/bin/env bash
echo "tailscale $*" >>"$HOME/fake/calls"
echo "TAILSCALE-OUT $1"
""",
    "systemd-run": """#!/usr/bin/env bash
echo "systemd-run $*" >>"$HOME/fake/calls"
[[ ! -e "$HOME/fake/systemd-run-fails" ]]
""",
    # The script locks with flock. These tests take no second holder.
    "flock": "#!/usr/bin/env bash\nexit 0\n",
    "systemctl": """#!/usr/bin/env bash
echo "systemctl $*" >>"$HOME/fake/calls"
case "$2" in
  is-active)
    if [[ "$3" == ge-release-apply ]]; then
      state="$(cat "$HOME/fake/unit-active" 2>/dev/null || echo inactive)"
      echo "${state:-active}"
      [[ "${state:-active}" == active ]]
      exit
    fi
    [[ "$4" == ge-dataset-orchestrator ]] ;;
  link) [[ ! -e "$HOME/fake/link-fails" ]] ;;
  show) echo 0 ;;
esac
""",
}


class Box:
    """A fake HOME holding the stubs, the orchestrator env and the state folder."""

    def __init__(self, root: Path) -> None:
        """Lay out the fake home, the stub tools and the worker env."""
        self.home = root / "home"
        self.fake = self.home / "fake"
        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        self.fake.mkdir()
        for name, body in STUBS.items():
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        _private_jq(bin_dir)
        env = self.home / ".config" / "ge" / "orchestrator.env"
        env.parent.mkdir(parents=True)
        env.write_text(
            "".join(
                f"GE_TEMPORAL__{key}=x\n"
                for key in (
                    "ENDPOINT",
                    "NAMESPACE",
                    "TLS_CA_FILE",
                    "TLS_CERT_FILE",
                    "TLS_KEY_FILE",
                    "TLS_SERVER_NAME",
                )
            )
        )
        (self.home / "ge-release").mkdir()
        (self.home / "Projects" / "general-environments").mkdir(parents=True)
        self.root = root
        self.state = self.home / ".local" / "state" / "ge"
        self.running([])

    def running(self, ids: list[str], *, call: int | None = None) -> None:
        """Set the open protected workflows one listing call (or every call) returns."""
        name = "running" if call is None else f"running.{call}"
        (self.fake / name).write_text("".join(f"{i}\n" for i in ids))

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        """Run release.sh with a clean environment and the box's paths."""
        return subprocess.run(
            [_bash(), str(SCRIPT), *args],
            capture_output=True,
            text=True,
            check=False,
            env={**_env(self), **env},
        )

    def argv(self, *lead: str) -> list[list[str]]:
        """Each recorded temporal call's arguments, one list per call."""
        path = self.fake / "argv"
        blocks = path.read_text().split("CALL\n")[1:] if path.exists() else []
        calls = [[a.removeprefix("ARG:") for a in b.splitlines()] for b in blocks]
        return [c for c in calls if c[: len(lead)] == list(lead)]

    def calls(self, prefix: str = "") -> list[str]:
        """The stub tools' recorded calls that start with `prefix`."""
        path = self.fake / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        return [line for line in lines if line.startswith(prefix)]

    @property
    def pending(self) -> str | None:
        """The pending commit, or None."""
        path = self.state / "release-pending"
        return path.read_text().strip() if path.exists() else None


@pytest.fixture
def box(tmp_path: Path) -> Box:
    """A fresh box per test."""
    return Box(tmp_path)


def test_an_idle_worker_is_released_at_once(box: Box) -> None:
    """With nothing open, the release checks out, syncs and restarts straight away."""
    result = box.run(NEW)

    assert result.returncode == 0, result.stderr
    assert box.calls("systemctl --user restart ge-dataset-orchestrator")
    assert not box.calls("systemd-run")
    assert box.pending is None


def test_an_idle_release_finds_jq_when_the_restricted_path_has_none(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing runs when the unit PATH has no jq.
    The private bin holds the jq installed on this machine."""
    tools = box.root / "no-jq"
    tools.mkdir()
    pair = box.root / "shared-dangling"
    left, right = pair / "left", pair / "right"
    left.mkdir(parents=True)
    right.mkdir()
    for directory in (left, right):
        (directory / "missing-tool").symlink_to(pair / "absent")
    _link_tools(tools, (left, right, Path("/bin"), Path("/usr/bin")))
    original = _env

    def hidden(found: Box) -> dict[str, str]:
        """Point the unit at a PATH that has no jq.
        The private bin still supplies this machine's jq."""
        env = original(found)
        env["PATH"] = str(tools)
        return env

    monkeypatch.setattr(sys.modules[__name__], "_env", hidden)
    result = box.run(NEW)

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.argv("workflow", "list"), result.stdout + result.stderr


def test_a_release_waits_for_an_open_run_and_touches_nothing(box: Box) -> None:
    """An open run defers all of it, since a checkout or sync would swap live code."""
    box.running(["dataset-publish-1"])

    result = box.run(NEW)

    assert result.returncode == 0, result.stderr
    assert "::notice title=Worker restart deferred::dataset-publish-1" in result.stdout
    assert NEW in result.stdout
    assert box.pending == NEW
    assert not box.calls("git")
    assert not box.calls("uv")
    assert not box.calls("systemctl --user restart")
    (start,) = box.calls("systemd-run")
    assert "--unit=ge-release-apply" in start
    assert "Restart=on-failure" in start
    assert "RestartSec=60" in start
    assert "RestartPreventExitStatus=2" in start
    assert (box.state / "release-apply.sh").read_text() == SCRIPT.read_text()


def test_the_query_names_the_protected_types_and_not_runner_publication(
    box: Box,
) -> None:
    """Runner publications stay open for days and must not block deploys."""
    box.run(NEW)

    (listing,) = box.calls("temporal workflow list")
    assert '"DatasetPublishWorkflow","DatasetImagesWorkflow"' in listing
    assert 'ExecutionStatus="Running"' in listing
    assert 'TaskQueue="ge-dataset-publish"' in listing
    assert "RunnerPublicationWorkflow" not in listing


def test_a_second_merge_replaces_the_pending_commit_and_starts_no_second_unit(
    box: Box,
) -> None:
    """The newest merge wins and the one waiting unit applies it."""
    box.running(["dataset-publish-1"])
    box.run(OLD)
    (box.fake / "unit-active").write_text("")

    box.run(NEW)

    assert box.pending == NEW
    assert len(box.calls("systemd-run")) == 1


def test_force_releases_over_an_open_run(box: Box) -> None:
    """GE_RELEASE_FORCE is the hand override for a run that hangs."""
    box.running(["dataset-publish-1"])

    result = box.run(NEW, GE_RELEASE_FORCE="1")

    assert result.returncode == 0, result.stderr
    assert box.calls("systemctl --user restart ge-dataset-orchestrator")


def test_a_failed_listing_neither_releases_nor_defers(box: Box) -> None:
    """Without a listing the release fails (70) instead of guessing either way."""
    (box.fake / "list-fails").write_text("")

    result = box.run(NEW)

    assert result.returncode == 70
    assert not box.calls("systemctl --user restart")
    assert box.pending is None


STALL = "Error: failed reaching server: context deadline exceeded"


def _tries(result: subprocess.CompletedProcess[str]) -> list[str]:
    """The stderr line each failed listing try left, in order."""
    return [line for line in result.stderr.splitlines() if "listing try" in line]


def test_a_listing_that_stalls_twice_is_tried_again_and_the_release_goes_on(
    box: Box,
) -> None:
    """A stalled listing waits 2 s, then 4 s, and the third call lets the release on."""
    (box.fake / "list-fails-until").write_text("2")

    result = box.run(NEW)

    assert result.returncode == 0, result.stderr
    assert len(box.calls("temporal workflow list")) == 3
    assert _tries(result) == [
        f"release.sh: listing try 1 of 4 failed: {STALL}",
        f"release.sh: listing try 2 of 4 failed: {STALL}",
    ]
    assert box.calls("sleep")[:2] == ["sleep 2", "sleep 4"]
    assert not box.calls("tailscale")
    assert box.calls("systemctl --user restart ge-dataset-orchestrator")
    assert box.pending is None


def test_an_open_run_in_a_retried_listing_still_defers_the_release(box: Box) -> None:
    """IDs from a successful retry reach the caller: the release defers, no restart."""
    box.running(["dataset-publish-1"])
    (box.fake / "list-fails-until").write_text("1")

    result = box.run(NEW)

    assert result.returncode == 0, result.stderr
    assert len(box.calls("temporal workflow list")) == 2
    assert len(_tries(result)) == 1
    assert "::notice title=Worker restart deferred::dataset-publish-1" in result.stdout
    assert box.pending == NEW
    assert not box.calls("git")
    assert not box.calls("systemctl --user restart")


def test_a_listing_that_always_stalls_gives_up_after_four_tries_with_evidence(
    box: Box,
) -> None:
    """The fourth failure exits 70 as before and prints what tailscale sees."""
    env = box.home / ".config" / "ge" / "orchestrator.env"
    env.write_text(
        "GE_TEMPORAL__ENDPOINT=temporal.example:7233\nGE_TEMPORAL__NAMESPACE=x\n"
    )
    (box.fake / "list-fails-until").write_text("99")

    result = box.run(NEW)

    assert result.returncode == 70
    assert len(box.calls("temporal workflow list")) == 4
    assert box.calls("sleep") == ["sleep 2", "sleep 4", "sleep 8"]
    assert _tries(result)[-1] == f"release.sh: listing try 4 of 4 failed: {STALL}"
    assert len(_tries(result)) == 4
    assert box.calls("tailscale") == [
        "tailscale status --peers=false",
        "tailscale ping -c 1 temporal.example",
    ]
    assert "TAILSCALE-OUT status" in result.stderr
    assert not box.calls("systemctl --user restart")
    assert box.pending is None


def test_a_listing_that_answers_first_time_makes_one_call(box: Box) -> None:
    """The good path makes no second call, waits for nothing and prints no failure."""
    result = box.run(NEW)

    assert result.returncode == 0, result.stderr
    assert len(box.calls("temporal workflow list")) == 1
    assert not _tries(result)
    assert "sleep 2" not in box.calls("sleep")
    assert not box.calls("tailscale")


def test_a_warning_the_cli_prints_on_a_good_listing_reaches_the_log(box: Box) -> None:
    """Capturing a try's stderr must not swallow what a successful listing prints."""
    (box.fake / "list-warns").write_text("")

    result = box.run(NEW)

    assert result.returncode == 0, result.stderr
    assert "Warning: a deprecated flag" in result.stderr
    assert not _tries(result)


def test_the_final_failure_without_tailscale_still_exits_70(box: Box) -> None:
    """A host with no tailscale on its PATH still gets four tries and exit 70."""
    (box.home / ".local" / "bin" / "tailscale").unlink()
    (box.fake / "list-fails-until").write_text("99")

    result = box.run(NEW)

    assert result.returncode == 70
    assert len(box.calls("temporal workflow list")) == 4
    assert len(_tries(result)) == 4
    assert "not found" not in result.stderr


def test_a_stranded_pending_commit_is_warned_about_and_replaced(box: Box) -> None:
    """A pending commit with no unit is reported, then replaced by this release."""
    box.state.mkdir(parents=True)
    (box.state / "release-pending").write_text(OLD)

    result = box.run(NEW)

    assert f"::warning title=Deferred release stranded::{OLD}" in result.stdout
    assert box.calls("systemctl --user restart ge-dataset-orchestrator")
    assert box.pending is None


def test_the_unit_waits_on_each_open_run_then_releases_the_pending_commit(
    box: Box,
) -> None:
    """The unit blocks on every open run, then releases the newest pending commit."""
    box.running(["dataset-publish-1", "dataset-images/x"])
    box.run(NEW)

    result = _apply(box)

    assert result.returncode == 0, result.stderr
    waited = box.calls("temporal workflow result")
    assert len(waited) == 2
    assert any("--workflow-id dataset-publish-1" in line for line in waited)
    assert any("--workflow-id dataset-images/x" in line for line in waited)
    assert box.calls("systemctl --user restart ge-dataset-orchestrator")
    assert box.pending is None


def _env(box: Box) -> dict[str, str]:
    """What systemd-run gives the unit; the settle time is only a speed knob."""
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(box.home),
        "GE_RELEASE_SETTLE_SECONDS": "0",
        "XDG_RUNTIME_DIR": str(box.root),
    }


def _apply(box: Box) -> subprocess.CompletedProcess[str]:
    """Run the unit's copy of the script as `--apply`, as systemd would."""
    return subprocess.run(
        [_bash(), str(box.state / "release-apply.sh"), "--apply"],
        capture_output=True,
        text=True,
        check=False,
        env=_env(box),
    )


def test_a_run_that_opens_before_the_release_sends_the_unit_back_to_waiting(
    box: Box,
) -> None:
    """Exit 75 from the release returns the unit to waiting; it does not give up."""
    box.running(["dataset-publish-1"])
    box.run(NEW)  # list call 1 sees the run
    # Calls 2 (the unit's listing) and 3 (the release's check) differ: the run opens
    # in between, the release exits 75, the unit waits on it and tries again.
    (box.fake / "n").write_text("1")
    box.running([], call=2)
    box.running(["dataset-publish-2"], call=3)
    box.running(["dataset-publish-2"], call=4)
    box.running([], call=5)
    box.running([])
    (box.fake / "running").write_text("dataset-publish-2\n")

    result = _apply(box)

    assert result.returncode == 0, result.stderr
    assert len(box.calls("temporal workflow result")) == 1
    assert len(box.calls("systemctl --user restart ge-dataset-orchestrator")) == 1
    assert box.pending is None


def test_a_listing_failure_in_the_unit_exits_for_systemd_to_restart_it(
    box: Box,
) -> None:
    """A failed listing exits 1: systemd restarts the unit, the worker is left alone."""
    box.running(["dataset-publish-1"])
    box.run(NEW)
    (box.fake / "list-fails").write_text("")

    result = _apply(box)

    assert result.returncode not in (0, 2)
    assert not box.calls("systemctl --user restart")
    assert box.pending == NEW


def test_a_failed_release_in_the_unit_keeps_the_pending_commit_and_is_not_retried(
    box: Box,
) -> None:
    """A broken release exits 2, which systemd does not retry; pending stays."""
    box.running(["dataset-publish-1"])
    box.run(NEW)
    box.running([])
    (box.fake / "git-fails").write_text("")

    result = _apply(box)

    assert result.returncode == 2
    assert box.pending == NEW


def test_every_registered_workflow_is_classified_once() -> None:
    """A new workflow fails here until it is marked protected (waited on) or exempt."""
    tree = ast.parse(MAIN.read_text())
    registered: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "workflows":
            assert isinstance(node.value, ast.List)
            registered = {
                element.id
                for element in node.value.elts
                if isinstance(element, ast.Name)
            }
    assert registered
    assert PROTECTED.isdisjoint(EXEMPT)
    assert registered == PROTECTED | EXEMPT, (
        "classify the new workflow as protected (release.sh waits for it) or exempt"
    )
    listed = re.search(r"^protected='(.*)'$", SCRIPT.read_text(), re.MULTILINE)
    assert listed is not None
    assert set(re.findall(r'"(\w+)"', listed.group(1))) == PROTECTED


def test_a_listing_failure_inside_the_unit_release_is_retried_not_given_up(
    box: Box,
) -> None:
    """The release's own listing is call 2 of the unit's pass; failing it exits 1."""
    box.running(["dataset-publish-1"])
    box.run(NEW)
    box.running([])
    (box.fake / "n").write_text("1")
    (box.fake / "list-fails-at").write_text("3")

    result = _apply(box)

    assert result.returncode == 1
    assert not box.calls("systemctl --user restart")
    assert box.pending == NEW


def test_a_failed_wait_exits_for_systemd_to_back_off_and_restart(box: Box) -> None:
    """A `result` that fails at once must not spin against Temporal."""
    box.running(["dataset-publish-1"])
    box.run(NEW)
    (box.fake / "result-fails").write_text("")

    result = _apply(box)

    assert result.returncode == 1
    assert len(box.calls("temporal workflow result")) == 1
    assert not box.calls("systemctl --user restart")
    assert box.pending == NEW


def test_a_unit_held_for_its_restart_delay_counts_as_existing(box: Box) -> None:
    """`activating` is the state systemd reports during RestartSec; no second unit."""
    box.running(["dataset-publish-1"])
    box.run(OLD)
    (box.fake / "unit-active").write_text("activating")

    result = box.run(NEW)

    assert result.returncode == 0, result.stderr
    assert box.pending == NEW
    assert len(box.calls("systemd-run")) == 1
    assert not (box.state / "release-pending.new").exists()


def test_the_unit_skips_a_commit_a_newer_deploy_replaced(box: Box) -> None:
    """A child that chose OLD finds NEW pending under the lock and does nothing."""
    box.state.mkdir(parents=True)
    (box.state / "release-pending").write_text(NEW)

    result = box.run(OLD, GE_RELEASE_APPLYING="1")

    assert result.returncode == 0, result.stderr
    assert not box.calls("git")
    assert not box.calls("systemctl --user restart")
    assert box.pending == NEW


def test_a_failure_after_the_restart_keeps_the_pending_commit(box: Box) -> None:
    """The healer's units are the last step; their failure must not clear pending."""
    infra = box.home / "ge-release" / "infra" / "beast"
    infra.mkdir(parents=True)
    for suffix in ("service", "timer"):
        (infra / f"ge-release-healer.{suffix}").write_text("")
    (box.fake / "link-fails").write_text("")
    box.state.mkdir(parents=True)
    (box.state / "release-pending").write_text(NEW)

    result = box.run(NEW)

    assert result.returncode != 0
    assert box.pending == NEW


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_a_pending_write_that_fails_fails_the_deploy_with_no_notice(box: Box) -> None:
    """An unwritable state folder must not read as a deferral."""
    box.state.mkdir(parents=True)
    (box.state / "release.lock").write_text("")
    box.running(["dataset-publish-1"])
    box.state.chmod(0o500)
    try:
        result = box.run(NEW)
    finally:
        box.state.chmod(0o700)

    assert result.returncode != 0
    assert "Worker restart deferred" not in result.stdout
    assert box.pending is None


def test_a_unit_that_cannot_start_fails_the_deploy_with_no_notice(box: Box) -> None:
    """A deferral nothing will apply must not read as success."""
    box.running(["dataset-publish-1"])
    (box.fake / "systemd-run-fails").write_text("")

    result = box.run(NEW)

    assert result.returncode != 0
    assert "Worker restart deferred" not in result.stdout
    assert box.pending == NEW


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_a_failed_copy_of_the_apply_script_fails_the_deploy(box: Box) -> None:
    """The unit runs that copy, so a copy that did not happen must stop the deploy."""
    box.state.mkdir(parents=True)
    stale = box.state / "release-apply.sh.new"
    stale.write_text("")
    stale.chmod(0o400)
    box.running(["dataset-publish-1"])

    result = box.run(NEW)

    assert result.returncode != 0
    assert "Worker restart deferred" not in result.stdout
    assert not box.calls("systemd-run")


def test_a_missing_temporal_cli_is_named_and_fails_before_any_change(box: Box) -> None:
    """The runner's PATH must carry temporal (okf/runbooks/main-vm.md says how)."""
    (box.home / ".local" / "bin" / "temporal").unlink()

    result = box.run(NEW)

    assert result.returncode == 70
    assert result.stderr.count("temporal is not on PATH") == 1
    assert not box.calls("sleep")
    assert not box.calls("git")
    assert not box.calls("systemctl --user restart")


def test_the_runbook_installs_the_temporal_cli_version_the_repo_pins() -> None:
    """The runner's temporal is the release.toml pin, in the place release.sh looks."""
    pin = tomllib.loads((ROOT / "infra/temporal/release.toml").read_text())
    version = pin["temporal_cli"]["version"]
    runbook = (ROOT / "okf/runbooks/main-vm.md").read_text()

    assert f"temporal` {version} in `~/.local/bin`" in runbook


def test_an_env_without_the_optional_tls_settings_still_lists(box: Box) -> None:
    """The worker's Settings leave the TLS file and name settings optional."""
    env = box.home / ".config" / "ge" / "orchestrator.env"
    env.write_text("GE_TEMPORAL__ENDPOINT=x\nGE_TEMPORAL__NAMESPACE=x\n")

    result = box.run(NEW)

    assert result.returncode == 0, result.stderr
    (listing,) = box.calls("temporal workflow list")
    assert "--tls" not in listing


def test_a_run_visibility_still_lists_after_it_closed_does_not_spin_the_unit(
    box: Box,
) -> None:
    """A run already waited on is skipped when the next listing still shows it."""
    box.running(["dataset-publish-1"])
    box.run(NEW)
    (box.fake / "result-keeps").write_text("")

    result = _apply(box)

    assert result.returncode == 0, result.stderr
    assert len(box.calls("temporal workflow result")) == 1
    assert box.calls("systemctl --user restart ge-dataset-orchestrator")


def test_an_env_value_the_shell_would_misread_does_not_matter(box: Box) -> None:
    """The env file is a systemd file: `<` and `&` in a value are read, not run."""
    env = box.home / ".config" / "ge" / "orchestrator.env"
    env.write_text("GE_API_X=<a>&b;(c)\n" + env.read_text())

    result = box.run(NEW)

    assert result.returncode == 0, result.stderr
    assert box.calls("systemctl --user restart ge-dataset-orchestrator")


def test_a_missing_worker_env_fails_the_listing_not_the_default(box: Box) -> None:
    """No env file means no endpoint: the release stops (70) instead of guessing."""
    (box.home / ".config" / "ge" / "orchestrator.env").unlink()

    result = box.run(NEW)

    assert result.returncode == 70
    assert not box.calls("systemctl --user restart")


def test_a_workflow_id_with_spaces_reaches_the_wait_whole(box: Box) -> None:
    """Dataset names are copied into workflow ids, spaces included."""
    box.running(["dataset-images/plain/my dataset"])
    box.run(NEW)

    result = _apply(box)

    assert result.returncode == 0, result.stderr
    (waited,) = box.argv("workflow", "result")
    assert (
        waited[waited.index("--workflow-id") + 1] == "dataset-images/plain/my dataset"
    )
    assert box.calls("systemctl --user restart ge-dataset-orchestrator")


def test_every_configured_tls_setting_reaches_the_cli_with_its_value(box: Box) -> None:
    """The CA, client pair and server name are how beast reaches hosted Temporal."""
    env = box.home / ".config" / "ge" / "orchestrator.env"
    env.write_text(
        "GE_TEMPORAL__ENDPOINT=host:7233\nGE_TEMPORAL__NAMESPACE=ns\n"
        "GE_TEMPORAL__TLS_CA_FILE=/p/ca.pem\nGE_TEMPORAL__TLS_CERT_FILE='/p/c.pem'\n"
        'GE_TEMPORAL__TLS_KEY_FILE="/p/k.pem"\nGE_TEMPORAL__TLS_SERVER_NAME=srv\n'
    )

    box.run(NEW)

    (listing,) = box.calls("temporal workflow list")
    for flag in (
        "--address host:7233",
        "--namespace ns",
        "--tls-ca-path /p/ca.pem",
        "--tls-cert-path /p/c.pem",
        "--tls-key-path /p/k.pem",
        "--tls-server-name srv",
    ):
        assert flag in listing


@pytest.mark.parametrize(
    "status",
    ["COMPLETED", "FAILED", "CANCELED", "TERMINATED", "TIMED_OUT", "CONTINUED_AS_NEW"],
)
def test_a_run_that_ended_is_awaited_and_does_not_stop_the_unit(
    box: Box, status: str
) -> None:
    """`result` fails for a run that did not complete; describe says it is over."""
    box.running(["dataset-publish-1"])
    box.run(NEW)
    (box.fake / "result-fails").write_text("")
    (box.fake / "describe-status").write_text(status)

    result = _apply(box)

    assert result.returncode == 0, result.stderr
    assert len(box.calls("temporal workflow result")) == 1
    (described,) = box.argv("workflow", "describe")
    assert described[described.index("--workflow-id") + 1] == "dataset-publish-1"
    assert described[described.index("--run-id") + 1] == "dataset-publish-1-run"
    assert box.calls("systemctl --user restart ge-dataset-orchestrator")


def test_a_describe_that_fails_after_a_failed_wait_still_exits_for_a_restart(
    box: Box,
) -> None:
    """With no word on the run's status the unit must not guess: exit 1."""
    box.running(["dataset-publish-1"])
    box.run(NEW)
    (box.fake / "result-fails").write_text("")
    (box.fake / "describe-fails").write_text("")

    result = _apply(box)

    assert result.returncode == 1
    assert not box.calls("systemctl --user restart")
    assert box.pending == NEW
