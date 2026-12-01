"""scripts/release_healer.py on runs recorded from GitHub on 2026-10-19."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from test_deploy_workflow_script import _commit, _git, _repo

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = Path(__file__).parent / "fixtures" / "release_healer" / "runs-2026-10-19.json"
INCIDENT = "4d8daa516b51aadb28c4d3b271ca95b52cd3b0a8"
HEALTHY = "f4b6307086d3db1ec72ffa77590f8246ae26df2b"
BUILD = 39282403824


def _load():
    """The script as a module, with scripts/ importable for its deploy_decide import."""
    spec = importlib.util.spec_from_file_location(
        "release_healer", ROOT / "scripts" / "release_healer.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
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
    live: str = "",
    recorded: dict[str, Any] | None = None,
):
    """GitHub as it read at `moment`: runs created by then, with the fields that
    were different at that time overridden from the recorded final state."""
    runs: dict[str, list[dict[str, Any]]] = {
        workflow: [] for workflow in (*healer.CHAIN, healer.LANDING)
    }
    for entry in (recorded or RECORDED)["runs"]:
        run = dict(entry["run"])
        if run["created_at"] > moment or run["id"] in drop:
            continue
        run.update((overrides or {}).get(run["id"], {}))
        runs[entry["workflow"]].append(run)
    jobs = {int(key): value for key, value in (recorded or RECORDED)["jobs"].items()}
    return healer.Snapshot(tip=tip, paused=paused, runs=runs, jobs=jobs, live=live)


#: Deploy's run-name, which names the Migrate run a Deploy followed.
RUN_NAME = yaml.safe_load((ROOT / ".github" / "workflows" / "deploy.yml").read_text())[
    "run-name"
]
#: The title that run-name gives f4b630708's Deploy (recorded before it as "Deploy").
DEPLOYED = {
    39311005316: {
        "display_title": RUN_NAME.replace(
            "${{ github.event.workflow_run.display_title || inputs.release }}",
            f"Migrate database Build images {HEALTHY}",
        )
    }
}
#: At 16:10 GitHub still showed the Build run open, though both its jobs had ended.
STUCK_BUILD = {
    BUILD: {
        "status": "in_progress",
        "conclusion": None,
        "updated_at": "2026-10-19T16:05:19Z",
    }
}


def _never(since: str, head: str) -> bool:
    """A landing check that must not be reached."""
    raise AssertionError(f"landing compared {since}...{head}")


def test_the_incident_build_github_never_closed_dispatches_migrate() -> None:
    """2026-10-19: Build images for 4d8daa516 finished at 16:05 but read in_progress
    until 16:27, and Migrate never started; past the settle, at 16:12, it is sent."""
    snap = _snap(INCIDENT, "2026-10-19T16:12:00Z", overrides=STUCK_BUILD)

    decision = healer.chain_decision(snap, _at("2026-10-19T16:12:00Z"), _never)

    assert decision.dispatch == healer.MIGRATE
    assert decision.reason.startswith(f"Migrate never started for {INCIDENT}")


def test_a_run_with_an_unfinished_job_is_still_moving() -> None:
    """The same Build with its last job still running is a chain at work."""
    snap = _snap(INCIDENT, "2026-10-19T16:10:00Z", overrides=STUCK_BUILD)
    snap.jobs[BUILD] = [
        {**snap.jobs[BUILD][0]},
        {**snap.jobs[BUILD][1], "status": "in_progress"},
    ]

    decision = healer.chain_decision(snap, _at("2026-10-19T16:10:00Z"), _never)

    assert decision.dispatch is None
    assert decision.reason == f"run {BUILD} is still moving"


def test_a_ci_github_has_not_closed_dispatches_nothing() -> None:
    """At 15:50 the incident's CI still read in_progress, so Migrate's guard would
    refuse a dispatch; the healer waits for a green CI."""
    snap = _snap(
        INCIDENT,
        "2026-10-19T15:50:00Z",
        overrides={39279153673: {"status": "in_progress", "conclusion": None}},
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T15:50:00Z"), _never)

    assert decision == healer.Decision(None, f"CI for {INCIDENT} is in_progress/None")


def test_a_tip_that_is_live_is_left_alone() -> None:
    """f4b630708 was released at 19:29:56; the newest successful release is the tip."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=HEALTHY)

    decision = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"), _never)

    assert decision == healer.Decision(None, f"{HEALTHY} is live")


def test_a_tip_with_nothing_deployable_since_the_live_release_is_left_alone() -> None:
    """A docs-only tip is served by the release before it, as Deploy itself decides."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=INCIDENT)

    decision = healer.chain_decision(
        snap, _at("2026-10-19T20:00:00Z"), lambda since, head: False
    )

    assert decision == healer.Decision(
        None, f"nothing deployable changed since the live release {INCIDENT}"
    )


def test_a_migrate_no_deploy_followed_is_dispatched_again_after_the_stall() -> None:
    """Migrate finished at 19:26:26 and its Deploy event was lost."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", drop=(39311005316,))

    early = healer.chain_decision(snap, _at("2026-10-19T19:40:00Z"), _never)
    late = healer.chain_decision(snap, _at("2026-10-19T19:47:00Z"), _never)

    assert early.dispatch is None
    assert late.dispatch == healer.MIGRATE
    assert late.reason.startswith(f"Deploy never started for {HEALTHY}")


def test_a_migrate_waiting_on_approval_is_still_moving() -> None:
    """An approval can wait for hours; the healer never queues a second request."""
    snap = _snap(
        HEALTHY,
        "2026-10-19T20:00:00Z",
        drop=(39311005316,),
        overrides={39310945866: {"status": "waiting", "conclusion": None}},
    )

    decision = healer.chain_decision(snap, _at("2026-10-20T02:00:00Z"), _never)

    assert decision == healer.Decision(None, "run 39310945866 is still moving")


def test_a_failed_migrate_is_dispatched_once_after_the_stall() -> None:
    """The newest Migrate for 4d8daa516 failed at 16:46; the runbook's repair is a fresh
    dispatch, so the healer sends it 20 minutes later rather than leaving it."""
    snap = _snap(INCIDENT, "2026-10-19T17:10:00Z", drop=(39283875782, 39284629015))

    early = healer.chain_decision(snap, _at("2026-10-19T16:50:00Z"), _never)
    decision = healer.chain_decision(snap, _at("2026-10-19T17:10:00Z"), _never)

    assert early.dispatch is None
    assert decision == healer.Decision(
        healer.MIGRATE,
        f"Migrate run 39285579674 for {INCIDENT} ended failure; "
        f"dispatching {healer.MIGRATE}",
    )


def test_a_commit_is_dispatched_at_most_once() -> None:
    """A dispatched Migrate that succeeded with no Deploy after it is not sent again."""
    snap = _snap(
        INCIDENT,
        "2026-10-19T17:10:00Z",
        drop=(39285579674, 39284629015),
        overrides={39283875782: {"conclusion": "success"}},
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T17:10:00Z"), _never)

    assert decision == healer.Decision(
        None, f"Migrate was already dispatched for {INCIDENT}"
    )


def test_a_commit_another_actor_pushed_is_not_released() -> None:
    """The chain runs only for the owner's merges; the healer keeps that rule."""
    snap = _snap(
        HEALTHY,
        "2026-10-19T20:00:00Z",
        drop=(39311005316,),
        overrides={39310436887: {"actor": {"id": 49699333}}},
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"), _never)

    assert decision == healer.Decision(None, f"{HEALTHY} was not pushed by the owner")


def test_a_tip_with_no_push_ci_is_only_logged() -> None:
    """A dropped push event leaves nothing Migrate's guard would accept."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", drop=(39310436887,))

    decision = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"), _never)

    assert decision == healer.Decision(None, f"no push CI run for {HEALTHY}")


def test_a_pause_holds_both_decisions() -> None:
    """DEPLOY_PAUSED stops the healer before any landing check."""
    snap = _snap(INCIDENT, "2026-10-19T16:10:00Z", overrides=STUCK_BUILD, paused=True)

    decisions = list(healer.decide(snap, _at("2026-10-19T16:10:00Z"), _never, _never))

    assert decisions == [healer.Decision(None, "DEPLOY_PAUSED is true")]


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


def test_an_unchanged_landing_dispatches_nothing() -> None:
    """No landing/ path between the last landing deploy and the tip."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z")

    decision = healer.landing_decision(
        snap, _at("2026-10-19T20:00:00Z"), lambda since, head: False
    )

    assert decision == healer.Decision(
        None, "landing/ is unchanged since its last deploy"
    )


def test_a_dispatch_github_has_not_shown_yet_is_not_sent_again() -> None:
    """A dispatched run can appear late in an incident; the healer's own record of
    the dispatch keeps the next tick from sending a second one."""
    moment = "2026-10-19T16:12:00Z"
    snap = _snap(INCIDENT, moment, overrides=STUCK_BUILD)
    sent = healer.Snapshot(
        tip=snap.tip,
        paused=snap.paused,
        runs=snap.runs,
        jobs=snap.jobs,
        dispatched=frozenset({healer.MIGRATE}),
    )

    decision = healer.chain_decision(sent, _at(moment), _never)

    assert decision == healer.Decision(
        None, f"Migrate was already dispatched for {INCIDENT}"
    )


def test_the_chain_is_acted_on_before_landing_is_checked(tmp_path: Path) -> None:
    """A landing check that fails (a git fetch racing a release) never costs the
    tick its Migrate dispatch, and the dispatch is recorded."""
    moment = "2026-10-19T16:12:00Z"
    snap = _snap(INCIDENT, moment, overrides=STUCK_BUILD)
    sent: list[str] = []

    def failing(since: str, head: str) -> bool:
        """A landing check whose fetch failed."""
        raise RuntimeError("cannot lock ref")

    decisions = healer.decide(snap, _at(moment), failing, _never)
    first = next(decisions)

    def send(decision) -> bool:
        """Record the dispatch and report it sent."""
        sent.append(decision.dispatch)
        return True

    healer.act(first, tmp_path, snap.tip, send)

    assert sent == [healer.MIGRATE]
    assert healer.recorded(tmp_path, snap.tip) == frozenset({healer.MIGRATE})


def test_a_dispatch_main_moved_past_is_neither_sent_nor_recorded(
    tmp_path: Path,
) -> None:
    """Security review: the decision checked one tip, so a send that finds
    main moved sends nothing and records nothing; the next tick judges the new tip."""
    decision = healer.Decision(healer.MIGRATE, "Migrate never started")

    healer.act(decision, tmp_path, INCIDENT, lambda decision: False)

    assert healer.recorded(tmp_path, INCIDENT) == frozenset()


def test_a_build_that_failed_is_re_run_once_after_the_stall() -> None:
    """A failed Build stops Migrate on purpose (no images, no migration), so the healer
    re-runs the Build rather than dispatching Migrate or leaving it for the owner."""
    snap = _snap(
        HEALTHY,
        "2026-10-19T20:00:00Z",
        drop=(39310945866, 39311005316),
        overrides={39310459822: {"conclusion": "failure"}},
    )

    early = healer.chain_decision(snap, _at("2026-10-19T19:40:00Z"), _never)
    late = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"), _never)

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

    decision = healer.chain_decision(snap, _at("2026-10-19T16:08:00Z"), _never)

    assert decision == healer.Decision(None, f"run {BUILD} is still moving")


def test_a_lost_ci_to_build_event_re_runs_ci_once_after_the_stall() -> None:
    """With no Build run, Migrate would migrate before any image exists, so the
    healer re-runs the tip's CI, whose completion starts Build images again."""
    incident = (BUILD, 39283875782, 39284629015, 39285579674)
    snap = _snap(INCIDENT, "2026-10-19T16:30:00Z", drop=incident)

    early = healer.chain_decision(snap, _at("2026-10-19T16:10:00Z"), _never)
    late = healer.chain_decision(snap, _at("2026-10-19T16:23:00Z"), _never)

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

    decision = healer.chain_decision(snap, _at("2026-10-19T16:12:00Z"), _never)

    assert decision == healer.Decision(
        None,
        f"Build images run {BUILD} for {INCIDENT} is still open; "
        "waiting for GitHub to close it",
    )


def test_a_deploy_for_another_commit_does_not_count() -> None:
    """Review: a later Deploy that followed an older Migrate is not this tip's."""
    title = "Deploy Migrate database Build images 0a7aacc86"
    snap = _snap(
        HEALTHY,
        "2026-10-19T20:00:00Z",
        overrides={39311005316: {"display_title": title}},
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"), _never)

    assert decision.dispatch == healer.MIGRATE
    assert decision.reason.startswith(f"Deploy never started for {HEALTHY}")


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

    repo, migrate = healer.REPO, healer.MIGRATE
    paused = healer.dispatch(
        repo, INCIDENT, migrate, _gh_answers(INCIDENT, "true"), run
    )
    moved = healer.dispatch(repo, INCIDENT, migrate, _gh_answers(HEALTHY, "false"), run)
    sent = healer.dispatch(repo, INCIDENT, migrate, _gh_answers(INCIDENT, "false"), run)

    assert (paused, moved, sent) == (False, False, True)
    assert ran == [["gh", "workflow", "run", migrate, "--ref", "main", "-R", repo]]


def test_a_build_that_just_closed_waits_for_its_migrate() -> None:
    """Graphite review: Migrate starts seconds after Build closes, so a Build that
    closed under 5 minutes ago is not a stall even when CI started long before."""
    closed = {BUILD: {"updated_at": "2026-10-19T16:27:27Z"}}
    snap = _snap(
        INCIDENT,
        "2026-10-19T16:30:00Z",
        overrides=closed,
        drop=(39283875782, 39284629015, 39285579674),
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T16:30:00Z"), _never)

    assert decision.dispatch is None
    assert (
        decision.reason
        == f"Build images for {INCIDENT} closed under {healer.SETTLE} ago"
    )


def test_an_open_build_with_no_jobs_is_not_taken_as_built() -> None:
    """Review P1: a Build stuck before any job ran built no images; Migrate is not
    dispatched on the absence of a failure."""
    stuck = {BUILD: {"status": "queued", "conclusion": None}}
    snap = _snap(
        INCIDENT,
        "2026-10-19T16:40:00Z",
        overrides=stuck,
        drop=(39283875782, 39284629015, 39285579674),
    )
    del snap.jobs[BUILD]

    decision = healer.chain_decision(snap, _at("2026-10-19T16:40:00Z"), _never)

    assert decision == healer.Decision(
        None,
        f"Build images run {BUILD} for {INCIDENT} is still open; "
        "waiting for GitHub to close it",
    )


def test_an_unset_pause_variable_reads_as_unpaused() -> None:
    """Review: the workflows read an unset DEPLOY_PAUSED as not paused; a 404 for it
    must not stop every tick."""
    import subprocess

    def gh(path: str) -> dict[str, str]:
        """GitHub's answer for a variable that does not exist."""
        raise subprocess.CalledProcessError(
            1, ["gh", "api", path], stderr="gh: Not Found (HTTP 404)"
        )

    assert healer._paused(healer.REPO, gh) is False


def test_deploy_names_the_migrate_run_it_followed() -> None:
    """Review: the healer matches a Deploy by its title, so the title is pinned to
    Deploy's run-name, not written by hand in the fixture."""
    assert DEPLOYED[39311005316]["display_title"].endswith(HEALTHY)


def test_what_beast_runs_from_its_release_worktree_is_deployable() -> None:
    """Codex review P1: Deploy runs release.sh only for a deployable change, so a
    healer-only fix must count or it never reaches beast."""
    from scripts import deploy_decide

    beast = sorted(
        str(path.relative_to(ROOT)) for path in (ROOT / "infra" / "beast").iterdir()
    )
    runs = ["scripts/release_healer.py", *beast]

    assert deploy_decide.deployable(runs) == runs


#: 2026-10-22: #1150's Deploy skipped on a misread, then #1151's (older) released.
RECORDED_1150 = json.loads((FIXTURE.parent / "runs-2026-10-22.json").read_text())
TIP_1150 = "99628cff01df6ad8fa64ebaf18fdb4f98ec7ce19"
LIVE_1151 = "713478c89a84959a166146f89a849d423b4d90e7"


def test_a_tip_deploy_skipped_is_dispatched_once_it_is_not_live() -> None:
    """#1150's Deploy finished at 14:42 without releasing, and #1151 went live at 14:55;
    the healer used to stop at "reached Deploy", so #1150 waited for a hand dispatch."""
    snap = _snap(
        TIP_1150, "2026-10-22T15:03:00Z", live=LIVE_1151, recorded=RECORDED_1150
    )
    asked: list[tuple[str, str]] = []

    def owes(since: str, head: str) -> bool:
        """Record the range and say it carries a deployable change, as it did."""
        asked.append((since, head))
        return True

    early = healer.chain_decision(snap, _at("2026-10-22T15:00:00Z"), owes)
    late = healer.chain_decision(snap, _at("2026-10-22T15:03:00Z"), owes)

    assert early.dispatch is None
    assert late == healer.Decision(
        healer.MIGRATE,
        f"{TIP_1150} is not live after Deploy run 39797261346 (success); "
        f"dispatching {healer.MIGRATE}",
    )
    assert asked == [(LIVE_1151, TIP_1150)] * 2


def test_a_failed_deploy_is_dispatched_once_after_the_stall() -> None:
    """A failed release is retried by a fresh Migrate, whose Deploy re-releases."""
    snap = _snap(
        TIP_1150,
        "2026-10-22T15:03:00Z",
        live=LIVE_1151,
        recorded=RECORDED_1150,
        overrides={39797261346: {"conclusion": "failure"}},
    )

    decision = healer.chain_decision(
        snap, _at("2026-10-22T15:03:00Z"), lambda s, h: True
    )

    assert decision.dispatch == healer.MIGRATE
    assert decision.reason.startswith(
        f"{TIP_1150} is not live after Deploy run 39797261346 (failure)"
    )


def test_a_re_run_is_sent_as_a_run_re_run_and_recorded_once(tmp_path: Path) -> None:
    """A re-run goes through `gh run rerun` under the same tip and pause checks, and is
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


def test_a_failed_fetch_in_the_live_check_still_lets_the_chain_be_repaired(
    tmp_path: Path, capsys
) -> None:
    """Review: a fetch racing a release ('cannot lock ref') must not cost the tick its
    repair, as landing's check already guarantees; it counts as owing a release."""
    owes = healer.owes_release(tmp_path)

    assert owes(LIVE_1151, TIP_1150) is True
    assert "live check git failed" in capsys.readouterr().out


def test_a_failed_newest_release_attempt_leaves_nothing_live() -> None:
    """Codex P1 on PR 1167: a failed attempt (a rollback, say) may have moved the VM, so
    Deploy re-releases with --retry; nothing counts as live until one succeeds."""
    assert healer.served_release(LIVE_1151, "success") == LIVE_1151
    assert healer.served_release(LIVE_1151, "") == LIVE_1151
    assert healer.served_release(LIVE_1151, "failure") == ""
    assert healer.served_release(LIVE_1151, "in_progress") == ""
    assert healer.served_release("", "") == ""


def test_a_live_tip_the_gateway_has_not_applied_is_dispatched_after_the_stall() -> None:
    """An older merge's gateway job can replace a newer one
    waiting in `gateway-apply`, so a live tip may still owe the gateway its apply."""
    snap = dataclasses.replace(
        _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=HEALTHY),
        gateway_owed=True,
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"), _never)

    assert decision.dispatch == healer.MIGRATE
    assert decision.reason.startswith(f"the gateway has not applied {HEALTHY}")


def test_a_live_tip_terraform_has_not_attempted_is_dispatched_after_the_stall() -> None:
    """An older merge's terraform job can replace a newer one waiting in
    `terraform-apply`, so a live tip may still owe its roots an apply."""
    snap = dataclasses.replace(
        _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=HEALTHY),
        terraform_owed=True,
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"), _never)

    assert decision.dispatch == healer.MIGRATE
    assert decision.reason.startswith(f"Terraform has not applied {HEALTHY}")


@pytest.mark.parametrize(
    ("lane", "displaced", "retried", "dispatch"),
    [
        ("terraform", 39311005316, False, healer.MIGRATE),
        ("gateway", 39311005316, False, healer.MIGRATE),
        ("terraform", None, False, None),
        # A retry whose Migrate GitHub has yet to list is not sent again.
        ("terraform", 39311005316, True, None),
    ],
)
def test_a_dispatched_deploy_whose_apply_job_was_displaced_is_dispatched_again(
    lane: str, displaced: int | None, retried: bool, dispatch: str | None
) -> None:
    """Once Migrate was dispatched for a tip, an older merge displacing its terraform
    or gateway job left the tip unapplied with no retry."""
    marker = f"{healer.MIGRATE}@{displaced}"
    snap = dataclasses.replace(
        _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=HEALTHY),
        terraform_owed=lane == "terraform",
        gateway_owed=lane == "gateway",
        displaced=displaced,
        dispatched=frozenset({healer.MIGRATE, *([marker] if retried else [])}),
    )

    decision = healer.chain_decision(snap, _at("2026-10-19T20:00:00Z"), _never)

    assert decision.dispatch == dispatch
    if dispatch:
        owner = "Terraform" if lane == "terraform" else "the gateway"
        assert decision.reason.startswith(f"{owner} has not applied {HEALTHY}")
        assert decision.marker == marker


@pytest.mark.parametrize(
    ("job", "lanes", "conclusion", "steps", "displaced"),
    [
        ("terraform", {"terraform"}, "cancelled", [], True),
        ("gateway", {"gateway"}, "cancelled", [], True),
        # A cancelled job of a lane that owes nothing is not this tip's stall.
        ("gateway", {"terraform"}, "cancelled", [], False),
        # A job cancelled while running may have applied.
        (
            "terraform",
            {"terraform"},
            "cancelled",
            [{"name": "Set up job", "conclusion": "success"}],
            False,
        ),
        ("terraform", {"terraform"}, "failure", [], False),
        ("terraform", {"terraform"}, "success", [], False),
    ],
)
def test_an_apply_job_is_displaced_only_when_github_cancelled_it_unstarted(
    job: str,
    lanes: set[str],
    conclusion: str,
    steps: list[dict[str, str]],
    displaced: bool,
) -> None:
    """A pending job another merge's job replaced in `terraform-apply` or
    `gateway-apply` ends cancelled with no steps; a failed or started apply is not."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=HEALTHY)
    asked: list[tuple[str, ...]] = []

    def gh(path: str, *flags: str) -> Any:
        """The jobs of the tip's Deploy run, the lane's job on the second page."""
        asked.append((path, *flags))
        lane = {"name": job, "conclusion": conclusion, "steps": steps}
        return [
            {"jobs": [{"name": "apply", "conclusion": "cancelled"}]},
            {"jobs": [lane]},
        ]

    assert healer.displaced_deploy(healer.REPO, snap, lanes, gh) == (
        39311005316 if displaced else None
    )
    path = f"repos/{healer.REPO}/actions/runs/39311005316/jobs?per_page=100"
    assert asked == [(path, "--paginate", "--slurp")]


@pytest.mark.parametrize(
    ("lane", "sibling", "conclusion", "steps", "displaced"),
    [
        ("terraform", "gateway", "failure", [{"name": "Apply"}], False),
        ("gateway", "terraform", "failure", [{"name": "Apply"}], False),
        # Stopped mid-apply: it may have failed too.
        ("terraform", "gateway", "cancelled", [{"name": "Apply"}], False),
        ("terraform", "gateway", "success", [{"name": "Apply"}], True),
        ("terraform", "gateway", "skipped", [], True),
        ("terraform", "gateway", "cancelled", [], True),
    ],
)
def test_a_deploy_whose_other_apply_job_failed_is_not_displaced(
    lane: str,
    sibling: str,
    conclusion: str,
    steps: list[dict[str, str]],
    displaced: bool,
) -> None:
    """A Deploy whose other apply failed owes its one repair; a displaced retry would
    repeat that failed apply past the limit."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=HEALTHY)

    def gh(path: str, *flags: str) -> Any:
        """The displaced lane's job and its sibling apply job."""
        return [
            {
                "jobs": [
                    {"name": lane, "conclusion": "cancelled", "steps": []},
                    {"name": sibling, "conclusion": conclusion, "steps": steps},
                ]
            }
        ]

    assert healer.displaced_deploy(healer.REPO, snap, {lane}, gh) == (
        39311005316 if displaced else None
    )


def test_the_registry_names_the_apply_jobs_a_displaced_retry_checks(
    tmp_path: Path,
) -> None:
    """A job infra/terraform-roots.toml names applies too, so its failure keeps the
    Deploy to its one repair though no list in the healer names it."""
    registry = tmp_path / "infra" / "terraform-roots.toml"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        '[[roots]]\npath = "infra/a"\njob = "terraform"\n\n'
        '[[roots]]\npath = "infra/b"\njob = "network"\n\n'
        '[[roots]]\npath = "infra/c"\nexempt = "one-time"\n'
    )
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=HEALTHY)

    def gh(path: str, *flags: str) -> Any:
        """The displaced terraform job and a failed apply the registry names."""
        return [
            {
                "jobs": [
                    {"name": "terraform", "conclusion": "cancelled", "steps": []},
                    {"name": "network", "conclusion": "failure", "steps": [{}]},
                ]
            }
        ]

    assert healer.apply_jobs(tmp_path) == {"terraform", "network"}
    assert (
        healer.displaced_deploy(healer.REPO, snap, {"terraform"}, gh, tmp_path) is None
    )


def test_a_migrate_newer_than_the_displaced_deploy_is_not_retried_again() -> None:
    """A re-dispatched Migrate that failed left the old displaced Deploy newest, so
    the healer re-dispatched every STALL, without end."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=HEALTHY)
    newest = max(
        (r for r in snap.runs[healer.MIGRATE] if r["display_title"].endswith(HEALTHY)),
        key=lambda run: run["created_at"],
    )
    retried = {**newest, "id": 1, "created_at": "2026-10-19T21:00:00Z"}
    runs = {**snap.runs, healer.MIGRATE: [*snap.runs[healer.MIGRATE], retried]}
    snap = dataclasses.replace(snap, runs=runs)

    def gh(path: str, *flags: str) -> Any:
        """A displaced terraform job, which must not be read."""
        raise AssertionError(path)

    assert healer.displaced_deploy(healer.REPO, snap, {"terraform"}, gh) is None


@pytest.mark.parametrize(
    "error",
    [
        ValueError("empty body"),
        KeyError("jobs"),
        subprocess.CalledProcessError(1, ["gh", "api"]),
        OSError("no gh"),
    ],
    ids=["bad-json", "no-jobs", "gh-failed", "no-gh"],
)
def test_an_unreadable_job_list_counts_as_not_displaced(
    error: Exception, capsys
) -> None:
    """A failed `gh api` call, a bad JSON body or a missing `jobs` crashed the tick,
    though a failed read counts as not displaced."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED, live=HEALTHY)

    def gh(path: str, *flags: str) -> Any:
        """A read that fails the way `_gh` can."""
        raise error

    assert healer.displaced_deploy(healer.REPO, snap, {"terraform"}, gh) is None
    assert "not displaced" in capsys.readouterr().out


def test_terraform_owes_a_tip_its_newest_attempt_is_not_for(
    tmp_path: Path, capsys
) -> None:
    """Every merge's terraform job records an attempt, so a tip without the newest
    one is owed; a failed read counts as not owing, as for the gateway."""
    script = tmp_path / "infra" / "main-vm" / "last-release.sh"
    script.parent.mkdir(parents=True)
    script.write_text(
        f'#!/usr/bin/env bash\n[ "$1" = terraform-sha ] && echo {LIVE_1151}\n'
    )
    script.chmod(0o755)

    assert healer.terraform_owes(healer.REPO, tmp_path, HEALTHY) is True
    assert healer.terraform_owes(healer.REPO, tmp_path, LIVE_1151) is False

    script.write_text("#!/usr/bin/env bash\nexit 1\n")
    assert healer.terraform_owes(healer.REPO, tmp_path, HEALTHY) is False
    assert "terraform check failed" in capsys.readouterr().out


def test_a_failed_gateway_read_does_not_count_as_owing(tmp_path: Path, capsys) -> None:
    """Counted as owing, one failed read re-released a live
    tip once its Deploy was older than the stall, and used up that tip's one repair."""
    script = tmp_path / "infra" / "main-vm" / "last-release.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env bash\nexit 1\n")
    script.chmod(0o755)

    assert healer.gateway_owes(healer.REPO, tmp_path, HEALTHY) is False
    assert "gateway check failed" in capsys.readouterr().out


def test_the_gateway_owes_a_fetched_tip_that_changes_it(tmp_path: Path) -> None:
    """The successful read: a tip fetched from origin that changes infra/litellm/ since
    the last gateway apply is owed, and one that changes only other code is not."""
    origin = tmp_path / "origin"
    origin.mkdir()
    since = _git(_repo(origin), "rev-parse", "HEAD")
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", str(origin), str(checkout))
    script = checkout / "infra" / "main-vm" / "last-release.sh"
    script.parent.mkdir(parents=True)
    script.write_text(
        f'#!/usr/bin/env bash\n[ "$1" = gateway-sha ] && echo {since}\nexit 0\n'
    )
    script.chmod(0o755)
    api = _commit(origin, "services/api/src/ge_api/main.py")
    gateway = _commit(origin, "infra/litellm/config.yaml")

    assert healer.gateway_owes(healer.REPO, checkout, gateway) is True
    assert healer.gateway_owes(healer.REPO, checkout, api) is False


def test_a_missing_release_script_does_not_end_the_tick(tmp_path: Path, capsys) -> None:
    """A missing last-release.sh raised OSError past the
    handler, killing the tick before its chain repair was decided."""
    assert healer.gateway_owes(healer.REPO, tmp_path, HEALTHY) is False
    assert "gateway check failed" in capsys.readouterr().out


@pytest.mark.parametrize("owing", ["gateway_owes", "terraform_owes"])
def test_a_tick_dispatches_migrate_for_a_live_tip_an_apply_still_owes(
    tmp_path: Path, owing: str
) -> None:
    """main() puts the gateway and Terraform reads into the snapshot: with either apply
    owed, a live tip past the stall gets the Migrate a dropped read would never send."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED)
    read: list[str] = []
    sent: list[str | None] = []

    def owed(repo: str, checkout: Path, tip: str) -> bool:
        """This apply's last attempt is older than the tip."""
        read.append(tip)
        return True

    other = "terraform_owes" if owing == "gateway_owes" else "gateway_owes"

    def send(repo: str, tip: str, workflow: str, *, rerun: int | None = None) -> bool:
        """Record the dispatch and report it sent."""
        sent.append(workflow)
        return True

    with (
        patch.object(healer, "fetch", lambda repo: snap),
        patch.object(healer, "live_release", lambda repo, checkout: HEALTHY),
        patch.object(healer, owing, owed),
        patch.object(healer, other, lambda repo, checkout, tip: False),
        patch.object(healer, "displaced_deploy", lambda *args: None),
        patch.object(healer, "dispatch", send),
        patch.object(healer, "landing_changed", lambda checkout: lambda s, h: False),
    ):
        assert healer.main(["--checkout", str(tmp_path)]) == 0

    assert read == [HEALTHY]
    assert sent == [healer.MIGRATE]


@pytest.mark.parametrize("lane", ["terraform", "gateway"])
@pytest.mark.parametrize(("conclusion", "sent"), [("cancelled", 1), ("failure", 0)])
def test_a_tick_dispatches_migrate_again_only_for_a_displaced_apply_job(
    tmp_path: Path, lane: str, conclusion: str, sent: int
) -> None:
    """With a lane owed, main() reads the tip's Deploy jobs and re-dispatches Migrate
    only for that lane's displaced job, once while GitHub has yet to list it."""
    snap = _snap(HEALTHY, "2026-10-19T20:00:00Z", overrides=DEPLOYED)
    state = tmp_path / ".ge-data" / "release-healer"
    state.mkdir(parents=True)
    (state / f"{HEALTHY}:{healer.MIGRATE}").touch()
    registry = tmp_path / healer.ROOTS_REGISTRY
    registry.parent.mkdir()
    shutil.copy(healer.REPO_ROOT / healer.ROOTS_REGISTRY, registry)
    sends: list[str] = []

    def send(repo: str, tip: str, workflow: str, *, rerun: int | None = None) -> bool:
        """Record the dispatch and report it sent."""
        sends.append(workflow)
        return True

    def gh(path: str, *flags: str) -> Any:
        """The Deploy run's jobs, the owed lane's job ending as the case says."""
        return [{"jobs": [{"name": lane, "conclusion": conclusion, "steps": []}]}]

    terraform, gateway = lane == "terraform", lane == "gateway"
    with (
        patch.object(healer, "fetch", lambda repo: snap),
        patch.object(healer, "_gh", gh),
        patch.object(healer, "live_release", lambda repo, checkout: HEALTHY),
        patch.object(healer, "terraform_owes", lambda repo, checkout, tip: terraform),
        patch.object(healer, "gateway_owes", lambda repo, checkout, tip: gateway),
        patch.object(healer, "dispatch", send),
        patch.object(healer, "landing_changed", lambda checkout: lambda s, h: False),
    ):
        # Two ticks over the same runs: the retried Migrate has not been listed yet.
        assert healer.main(["--checkout", str(tmp_path)]) == 0
        assert healer.main(["--checkout", str(tmp_path)]) == 0

    assert sends == [healer.MIGRATE] * sent
