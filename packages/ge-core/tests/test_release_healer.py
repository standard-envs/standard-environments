"""scripts/release_healer.py on runs recorded from GitHub on 2026-10-19."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/beast/*",)
FIXTURE = Path(__file__).parent / "fixtures" / "release_healer" / "runs-2026-10-19.json"
INCIDENT = "4d8daa516b51aadb28c4d3b271ca95b52cd3b0a8"
HEALTHY = "f4b6307086d3db1ec72ffa77590f8246ae26df2b"
BUILD = 39282403824


def _load():
    """The script as a module, with scripts/ importable for its deploy_decide import."""
    spec = importlib.util.spec_from_file_location(
        "release_healer", ROOT / "scripts" / "release_healer.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
        spec.loader.exec_module(module)
    return module


healer = _load()
RECORDED = json.loads(FIXTURE.read_text())
#: The commit the last successful landing deploy before the tip shipped.
LANDED = next(
    entry["run"]["head_sha"]
    for entry in RECORDED["runs"]
    if entry["run"]["id"] == 39268906577
)


def _at(moment: str) -> datetime:
    """A UTC instant from an ISO string."""
    return datetime.fromisoformat(moment.replace("Z", "+00:00"))


def _snap(
    tip: str,
    moment: str,
    *,
    overrides: dict[int, dict[str, Any]] | None = None,
    drop: tuple[int, ...] = (),
    paused: bool = False,
):
    """GitHub as `fetch` read it at `moment`: the workflows it reads, runs created by
    then, with the fields that were different at that time overridden."""
    runs: dict[str, list[dict[str, Any]]] = {
        workflow: [] for workflow in (*healer.CHAIN, healer.LANDING)
    }
    for entry in RECORDED["runs"]:
        run = dict(entry["run"])
        if entry["workflow"] not in runs or run["created_at"] > moment:
            continue
        if run["id"] in drop:
            continue
        run.update((overrides or {}).get(run["id"], {}))
        runs[entry["workflow"]].append(run)
    jobs = {int(key): value for key, value in RECORDED["jobs"].items()}
    return healer.Snapshot(tip=tip, paused=paused, runs=runs, jobs=jobs)


#: At 16:10 GitHub still showed the Build run open, though both its jobs had ended.
STUCK_BUILD = {
    BUILD: {
        "status": "in_progress",
        "conclusion": None,
        "updated_at": "2026-10-19T16:05:19Z",
    }
}
#: The incident's runs after its Build: three Migrate runs.
INCIDENT_MIGRATES = (39283875782, 39284629015, 39285579674)


def _never(since: str, head: str) -> bool:
    """A landing check that must not be reached."""
    raise AssertionError(f"landing compared {since}...{head}")


@pytest.mark.parametrize(
    ("tip", "moment", "overrides"),
    [
        # 4d8daa516's Build ended 16:05 but read open until 16:27; no Migrate started.
        (INCIDENT, "2026-10-19T16:12:00Z", STUCK_BUILD),
        # f4b630708's Migrate and Deploy came later; past the stall it was not live.
        (HEALTHY, "2026-10-19T19:47:00Z", {}),
    ],
)
def test_a_built_tip_waits_for_a_release(
    tip: str, moment: str, overrides: dict[int, dict[str, Any]]
) -> None:
    """ADR-0028: a merge only builds, so a tip whose Build succeeded gets no Migrate
    dispatch however long it waits; the healer once sent one 20 minutes on."""
    snap = _snap(tip, moment, overrides=overrides)

    decision = healer.chain_decision(snap, _at(moment))

    assert decision == healer.Decision(
        None, f"Build images built {tip}; a release deploys it"
    )


def test_a_run_with_an_unfinished_job_is_still_moving() -> None:
    """The same Build with its last job still running is a chain at work."""
    snap = _snap(INCIDENT, "2026-10-19T16:10:00Z", overrides=STUCK_BUILD)
    snap.jobs[BUILD] = [
        {**snap.jobs[BUILD][0]},
        {**snap.jobs[BUILD][1], "status": "in_progress"},
    ]

    decision = healer.chain_decision(snap, _at("2026-10-19T16:10:00Z"))

    assert decision.dispatch is None
    assert decision.reason == f"run {BUILD} is still moving"


def test_a_ci_github_has_not_closed_dispatches_nothing() -> None:
    """At 15:50 the incident's CI still read in_progress, so Build had not started;
    the healer waits for a green CI."""
    snap = _snap(
        INCIDENT,
        "2026-10-19T15:50:00Z",
        overrides={39279153673: {"status": "in_progress", "conclusion": None}},
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T15:50:00Z"))

    assert decision == healer.Decision(None, f"CI for {INCIDENT} is in_progress/None")


def test_a_commit_another_actor_pushed_is_not_repaired() -> None:
    """The chain runs only for the owner's merges; the healer keeps that rule."""
    snap = _snap(
        HEALTHY,
        "2026-10-19T20:00:00Z",
        overrides={39310436887: {"actor": {"id": 49699333}}},
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"))

    assert decision == healer.Decision(None, f"{HEALTHY} was not pushed by the owner")


def test_a_tip_with_no_push_ci_is_only_logged() -> None:
    """A dropped push event leaves nothing Build would follow."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", drop=(39310436887,))

    decision = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"))

    assert decision == healer.Decision(None, f"no push CI run for {HEALTHY}")


def test_a_pause_holds_only_the_landing_deploy() -> None:
    """Review: CI and Build images never read DEPLOY_PAUSED, so a lost Build is still
    repaired while paused, and only the landing check waits."""
    moment = "2026-10-19T16:30:00Z"
    snap = _snap(INCIDENT, moment, drop=LOST_BUILD, paused=True)

    decisions = list(healer.decide(snap, _at(moment), _never))

    assert [decision.dispatch for decision in decisions] == [healer.CI, None]
    assert decisions[1].reason == "DEPLOY_PAUSED is true; the landing deploy waits"


def test_a_pause_set_before_the_send_stops_only_landing() -> None:
    """The send re-reads the pause for landing alone; a Build re-run still goes."""
    ran: list[list[str]] = []

    def run(command: list[str], check: bool) -> None:
        """Record the command instead of running it."""
        ran.append(command)

    gh = _gh_answers(INCIDENT, "true")
    landing = healer.dispatch(healer.REPO, INCIDENT, healer.LANDING, gh, run)
    build = healer.dispatch(healer.REPO, INCIDENT, healer.BUILD, gh, run, rerun=7)

    assert (landing, build) == (False, True)
    assert ran == [["gh", "run", "rerun", "7", "-R", healer.REPO]]


def test_a_landing_change_with_no_deploy_dispatches_landing() -> None:
    """The last landing deploy was 29655f58c; the tip changed landing/ since."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z")
    asked: list[tuple[str, str]] = []

    def changed(since: str, head: str) -> bool:
        """Record the range and say landing/ changed."""
        asked.append((since, head))
        return True

    decision = healer.landing_decision(snap, _at("2026-10-19T20:00:00Z"), changed)

    assert decision.dispatch == healer.LANDING
    assert asked == [(LANDED, HEALTHY)]


@pytest.mark.parametrize(
    ("path", "changed"),
    [
        ("landing/src/pages/privacy.astro", True),
        ("services/api/src/ge_api/docs_public.json", True),
        ("web/src/lib/public-docs.ts", True),
        ("web/src/lib/analytics-consent.ts", True),
        ("web/src/lib/tag-manager.ts", True),
        ("web/src/lib/analytics-settings.ts", False),
    ],
)
def test_landing_changed_selects_the_workflows_build_inputs(
    path: str, changed: bool
) -> None:
    """Recover a missed deploy when a landing build input is the only change."""
    workflow = (ROOT / ".github" / "workflows" / healer.LANDING).read_text()
    with (
        patch.object(
            healer.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, stdout=workflow),
        ),
        patch.object(healer, "changed_since", return_value=[path]),
    ):
        assert healer.landing_changed(ROOT)("previous", "head") is changed


def test_landing_recovery_uses_the_workflow_at_the_compared_tip(tmp_path: Path) -> None:
    """Use the tip's push paths when the healer runs from an older release."""
    path = "web/src/lib/new-landing-input.ts"

    def git(args, **kwargs):
        """Return the requested tip's workflow or acknowledge the fetch."""
        if args == ["git", "show", f"head:.github/workflows/{healer.LANDING}"]:
            assert kwargs["cwd"] == tmp_path
            return subprocess.CompletedProcess(
                args, 0, stdout=f"on:\n  push:\n    paths: [{path}]\n"
            )
        assert args[:4] == ["git", "-C", str(tmp_path), "fetch"]
        return subprocess.CompletedProcess(args, 0)

    with (
        patch.object(healer.subprocess, "run", git),
        patch.object(healer, "changed_since", return_value=[path]),
    ):
        assert healer.landing_changed(tmp_path)("previous", "head") is True


def test_an_unchanged_landing_dispatches_nothing() -> None:
    """No landing/ path between the last landing deploy and the tip."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z")

    decision = healer.landing_decision(
        snap, _at("2026-10-19T20:00:00Z"), lambda since, head: False
    )

    assert decision == healer.Decision(None, "landing inputs match the last deploy")


#: The incident with its Build event lost: CI green at 16:03, no Build run.
LOST_BUILD = (BUILD, *INCIDENT_MIGRATES)


def test_a_repair_github_has_not_shown_yet_is_not_sent_again() -> None:
    """A re-run can appear late in an incident; the healer's own record of the repair
    keeps the next tick from sending a second one."""
    moment = "2026-10-19T16:30:00Z"
    snap = _snap(INCIDENT, moment, drop=LOST_BUILD)
    sent = healer.Snapshot(
        tip=snap.tip,
        paused=snap.paused,
        runs=snap.runs,
        jobs=snap.jobs,
        dispatched=frozenset({healer.CI}),
    )

    decision = healer.chain_decision(sent, _at(moment))

    assert decision == healer.Decision(
        None, f"{healer.CI} was already repaired for {INCIDENT}"
    )


def test_the_chain_is_acted_on_before_landing_is_checked(tmp_path: Path) -> None:
    """A landing check that fails (a git fetch racing a release) never costs the
    tick its Build repair, and the repair is recorded."""
    moment = "2026-10-19T16:30:00Z"
    snap = _snap(INCIDENT, moment, drop=LOST_BUILD)
    sent: list[str] = []

    def failing(since: str, head: str) -> bool:
        """A landing check whose fetch failed."""
        raise RuntimeError("cannot lock ref")

    decisions = healer.decide(snap, _at(moment), failing)
    first = next(decisions)

    def send(decision) -> bool:
        """Record the repair and report it sent."""
        sent.append(decision.dispatch)
        return True

    healer.act(first, tmp_path, snap.tip, send)

    assert sent == [healer.CI]
    assert healer.recorded(tmp_path, snap.tip) == frozenset({healer.CI})


def test_a_repair_main_moved_past_is_neither_sent_nor_recorded(
    tmp_path: Path,
) -> None:
    """Security review: the decision checked one tip, so a send that finds
    main moved sends nothing and records nothing; the next tick judges the new tip."""
    decision = healer.Decision(healer.CI, "no Build images run", rerun=39279153673)

    healer.act(decision, tmp_path, INCIDENT, lambda decision: False)

    assert healer.recorded(tmp_path, INCIDENT) == frozenset()


def test_a_build_that_failed_is_re_run_once_after_the_stall() -> None:
    """A release can only name a commit Build images built, so the healer re-runs a
    failed Build rather than leaving it for the owner."""
    snap = _snap(
        HEALTHY,
        "2026-10-19T20:00:00Z",
        overrides={39310459822: {"conclusion": "failure"}},
    )

    early = healer.chain_decision(snap, _at("2026-10-19T19:40:00Z"))
    late = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"))

    assert early.dispatch is None
    assert late == healer.Decision(
        healer.BUILD,
        f"Build images run 39310459822 for {HEALTHY} ended failure; re-running it",
        rerun=39310459822,
    )


def test_a_build_inside_the_settle_window_is_still_moving() -> None:
    """Codex review: a run closes about a second after its last job; at 16:08 the
    incident's Build had ended under 5 minutes before, so it is not yet stuck."""
    snap = _snap(INCIDENT, "2026-10-19T16:08:00Z", overrides=STUCK_BUILD)

    decision = healer.chain_decision(snap, _at("2026-10-19T16:08:00Z"))

    assert decision == healer.Decision(None, f"run {BUILD} is still moving")


def test_a_lost_ci_to_build_event_re_runs_ci_once_after_the_stall() -> None:
    """With no Build run the tip has no images to release, so the healer re-runs the
    tip's CI, whose completion starts Build images again."""
    snap = _snap(INCIDENT, "2026-10-19T16:30:00Z", drop=LOST_BUILD)

    early = healer.chain_decision(snap, _at("2026-10-19T16:10:00Z"))
    late = healer.chain_decision(snap, _at("2026-10-19T16:23:00Z"))

    assert early.dispatch is None
    assert late == healer.Decision(
        healer.CI,
        f"no Build images run for {INCIDENT}; re-running CI run 39279153673",
        rerun=39279153673,
    )


def test_an_open_build_with_a_failed_job_waits_for_github_to_close_it() -> None:
    """A run GitHub still shows open cannot be re-run; a later tick judges it."""
    snap = _snap(INCIDENT, "2026-10-19T16:12:00Z", overrides=STUCK_BUILD)
    failed = {**snap.jobs[BUILD][1], "conclusion": "failure"}
    snap.jobs[BUILD] = [snap.jobs[BUILD][0], failed]

    decision = healer.chain_decision(snap, _at("2026-10-19T16:12:00Z"))

    assert decision == healer.Decision(
        None,
        f"Build images run {BUILD} for {INCIDENT} is still open; "
        "waiting for GitHub to close it",
    )


def test_an_open_build_with_no_jobs_is_not_taken_as_built() -> None:
    """Review P1: a Build stuck before any job ran built no images, so it is not
    taken as built on the absence of a failure."""
    stuck = {BUILD: {"status": "queued", "conclusion": None}}
    snap = _snap(
        INCIDENT, "2026-10-19T16:40:00Z", overrides=stuck, drop=INCIDENT_MIGRATES
    )
    del snap.jobs[BUILD]

    decision = healer.chain_decision(snap, _at("2026-10-19T16:40:00Z"))

    assert decision == healer.Decision(
        None,
        f"Build images run {BUILD} for {INCIDENT} is still open; "
        "waiting for GitHub to close it",
    )


def _gh_answers(tip: str, paused: str):
    """A gh stand-in answering main's tip and the pause variable."""

    def gh(path: str) -> dict[str, str]:
        """The recorded body shape for each path the dispatch re-reads."""
        if path.endswith("/commits/main"):
            return {"sha": tip}
        return {"name": "DEPLOY_PAUSED", "value": paused}

    return gh


def test_dispatch_sends_only_while_the_tip_and_pause_still_hold() -> None:
    """Review: a pause set, or main moved, after the tick read GitHub stops the send;
    otherwise the owner's gh dispatches the workflow on main."""
    ran: list[list[str]] = []

    def run(command: list[str], check: bool) -> None:
        """Record the command instead of running it."""
        ran.append(command)

    repo, landing = healer.REPO, healer.LANDING
    paused = healer.dispatch(
        repo, INCIDENT, landing, _gh_answers(INCIDENT, "true"), run
    )
    moved = healer.dispatch(repo, INCIDENT, landing, _gh_answers(HEALTHY, "false"), run)
    sent = healer.dispatch(repo, INCIDENT, landing, _gh_answers(INCIDENT, "false"), run)

    assert (paused, moved, sent) == (False, False, True)
    assert ran == [["gh", "workflow", "run", landing, "--ref", "main", "-R", repo]]


def test_a_re_run_is_sent_as_a_run_re_run_and_recorded_once(tmp_path: Path) -> None:
    """A re-run goes through `gh run rerun` under the same tip check, and is
    recorded under its workflow so the tip gets one."""
    ran: list[list[str]] = []

    def run(command: list[str], check: bool) -> None:
        """Record the command instead of running it."""
        ran.append(command)

    gh = _gh_answers(INCIDENT, "false")
    sent = healer.dispatch(
        healer.REPO, INCIDENT, healer.BUILD, gh, run, rerun=39310459822
    )
    decision = healer.Decision(healer.BUILD, "Build failed", rerun=39310459822)
    healer.act(decision, tmp_path, INCIDENT, lambda decision: True)

    assert sent is True
    assert ran == [["gh", "run", "rerun", "39310459822", "-R", healer.REPO]]
    assert healer.recorded(tmp_path, INCIDENT) == frozenset({healer.BUILD})


def test_an_unset_pause_variable_reads_as_unpaused() -> None:
    """Review: the workflows read an unset DEPLOY_PAUSED as not paused; a 404 for it
    must not stop every tick."""

    def gh(path: str) -> dict[str, str]:
        """GitHub's answer for a variable that does not exist."""
        raise subprocess.CalledProcessError(
            1, ["gh", "api", path], stderr="gh: Not Found (HTTP 404)"
        )

    assert healer._paused(healer.REPO, gh) is False


def test_a_tick_re_runs_a_failed_build_and_nothing_else(tmp_path: Path) -> None:
    """main() reads the snapshot and the record, and sends only the Build re-run."""
    snap = _snap(
        HEALTHY,
        "2026-10-19T20:00:00Z",
        overrides={39310459822: {"conclusion": "failure"}},
    )
    sent: list[tuple[str, int | None]] = []

    def send(repo: str, tip: str, workflow: str, *, rerun: int | None = None) -> bool:
        """Record the repair and report it sent."""
        sent.append((workflow, rerun))
        return True

    with (
        patch.object(healer, "fetch", lambda repo: snap),
        patch.object(healer, "dispatch", send),
        patch.object(healer, "landing_changed", lambda checkout: lambda s, h: False),
    ):
        assert healer.main(["--checkout", str(tmp_path)]) == 0
        assert healer.main(["--checkout", str(tmp_path)]) == 0

    assert sent == [(healer.BUILD, 39310459822)]


def test_workflow_read_failure_keeps_the_build_repair(tmp_path: Path) -> None:
    """A missing landing workflow cannot prevent a due Build repair."""
    snap = _snap(
        HEALTHY,
        "2026-10-19T20:00:00Z",
        overrides={39310459822: {"conclusion": "failure"}},
    )
    sent: list[str] = []

    def dispatch(
        repo: str, tip: str, workflow: str, *, rerun: int | None = None
    ) -> bool:
        """Record the repair that main dispatched."""
        sent.append(workflow)
        return True

    def git(args, **kwargs):
        """Simulate a fetched tip whose workflow cannot be read."""
        if args[1] == "show":
            raise subprocess.CalledProcessError(128, args)
        return subprocess.CompletedProcess(args, 0)

    with (
        patch.object(healer, "REPO_ROOT", tmp_path),
        patch.object(healer, "fetch", return_value=snap),
        patch.object(healer, "dispatch", dispatch),
        patch.object(healer.subprocess, "run", git),
        pytest.raises((FileNotFoundError, subprocess.CalledProcessError)),
    ):
        healer.main(["--checkout", str(tmp_path)])

    assert sent == [healer.BUILD]
    assert healer.recorded(tmp_path / ".ge-data" / "release-healer", HEALTHY) == {
        healer.BUILD
    }


def test_what_beast_runs_from_its_release_worktree_is_deployable() -> None:
    """Codex review P1: Deploy runs release.sh only for a deployable change, so a
    healer-only fix must count or it never reaches beast."""
    from scripts import deploy_decide

    beast = [
        str(path.relative_to(ROOT))
        for path in scanned_files(ROOT, SCANS, untracked=True)
    ]
    runs = ["scripts/release_healer.py", *beast]

    assert deploy_decide.deployable(runs) == runs
