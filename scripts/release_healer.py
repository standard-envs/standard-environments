"""Beast's release healer: when main's tip is not live once its chain stops, repairs
the chain once by a re-run or a Migrate dispatch (okf/runbooks/main-vm.md)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from deploy_decide import changed_since, gateway_decision, should_deploy

REPO = "davidbzyk/general-environments"
REPO_ROOT = Path(__file__).resolve().parents[1]
#: The one actor the chain and Migrate's GCP trust policy accept.
OWNER_ID = 130847618
#: Healthy chains started Migrate within 13.6 min of CI starting (56 merges,
#: 2026-10-17..19); the 2026-10-19 Actions incident held one 52 min.
STALL = timedelta(minutes=20)
#: Healthy runs closed within 8 s of their last job (69 runs, 2026-10-19); the
#: incident's Build stayed open 22 min after its jobs ended.
SETTLE = timedelta(minutes=5)
#: Job conclusions that count as a job done its way.
SUCCEEDED = ("success", "skipped")
CI = "ci.yml"
BUILD = "build-images.yml"
MIGRATE = "migrate-database.yml"
DEPLOY = "deploy.yml"
LANDING = "deploy-landing.yml"
CHAIN = (CI, BUILD, MIGRATE, DEPLOY)
#: The registry naming each Terraform root and the Deploy job that applies it.
ROOTS_REGISTRY = "infra/terraform-roots.toml"

Run = dict[str, Any]


@dataclass(frozen=True)
class Snapshot:
    """What GitHub showed at one tick: main's tip, the pause and recent runs."""

    tip: str
    paused: bool
    runs: dict[str, list[Run]]
    jobs: dict[int, list[Run]]
    #: The commit of the newest successful production release; empty with none.
    live: str = ""
    #: Workflows this healer already dispatched for the tip, from its own record.
    dispatched: frozenset[str] = field(default_factory=frozenset)
    #: Whether Deploy's gateway job still owes the tip an apply (`gateway_decision`).
    gateway_owed: bool = False
    #: Whether Deploy's terraform job has yet to attempt the tip (`terraform_owes`).
    terraform_owed: bool = False
    #: The tip's newest Deploy run when an owed lane's job (terraform or gateway) was
    #: cancelled while it waited in its apply group (`displaced_deploy`); else None.
    displaced: int | None = None


@dataclass(frozen=True)
class Decision:
    """A workflow to dispatch or re-run (or none) and the line the journal records."""

    dispatch: str | None
    reason: str
    #: The run of `dispatch` to re-run instead of dispatching a new one.
    rerun: int | None = None
    #: A second record a sent repair also writes, such as one displaced Deploy's retry.
    marker: str | None = None


def _when(value: object) -> datetime:
    """A GitHub timestamp as an aware datetime."""
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _active(run: Run, jobs: dict[int, list[Run]], now: datetime) -> bool:
    """Whether a run is really moving: on 2026-10-19 a Build run read in_progress for 22
    minutes after all its jobs had finished, so an open run counts only by its jobs."""
    if run["status"] == "completed":
        return False
    if run["status"] == "waiting":
        return True
    listed = jobs.get(int(run["id"]), [])
    if listed:
        if any(job["status"] != "completed" for job in listed):
            return True
        ended = max(_when(job["completed_at"]) for job in listed)
        return now - ended < SETTLE
    # A run GitHub never gave a job: stuck past STALL, the shape of a lost event.
    return now - _when(run["created_at"]) < STALL


def _newest(runs: Iterable[Run]) -> Run | None:
    """The most recently created run, if any."""
    return max(runs, key=lambda run: str(run["created_at"]), default=None)


def _build_succeeded(build: Run, jobs: dict[int, list[Run]]) -> bool:
    """Whether a Build positively succeeded: by its conclusion, or, while GitHub still
    shows it open, by every listed job ending in success or skipped."""
    if build["status"] == "completed":
        return bool(build["conclusion"] == "success")
    listed = jobs.get(int(build["id"]), [])
    return bool(listed) and all(job.get("conclusion") in SUCCEEDED for job in listed)


def _build_finished(build: Run, jobs: dict[int, list[Run]]) -> datetime:
    """When a succeeded Build ended: its close, or its last job's end while open."""
    if build["status"] == "completed":
        return _when(build["updated_at"])
    return max(_when(job["completed_at"]) for job in jobs[int(build["id"])])


def _owner_ci(snap: Snapshot) -> tuple[Run | None, str]:
    """The tip's green push CI by the owner, or why there is none."""
    ci = _newest(
        run
        for run in snap.runs[CI]
        if run["event"] == "push" and run["head_sha"] == snap.tip
    )
    if ci is None:
        return None, f"no push CI run for {snap.tip}"
    if ci["conclusion"] != "success":
        return None, f"CI for {snap.tip} is {ci['status']}/{ci['conclusion']}"
    if (ci.get("actor") or {}).get("id") != OWNER_ID:
        return None, f"{snap.tip} was not pushed by the owner"
    return ci, ""


def chain_decision(
    snap: Snapshot, now: datetime, owes: Callable[[str, str], bool]
) -> Decision:
    """Repair the tip's chain once, STALL after it stopped, unless the tip is live and
    owes no gateway or Terraform apply; `owes` says if anything deployable changed."""
    applies_owed = snap.gateway_owed or snap.terraform_owed
    ci, why = _owner_ci(snap)
    if ci is None:
        return Decision(None, why)
    moving = [
        run
        for workflow in CHAIN
        for run in snap.runs[workflow]
        if _active(run, snap.jobs, now)
    ]
    if moving:
        return Decision(None, f"run {moving[0]['id']} is still moving")
    if snap.live == snap.tip and not applies_owed:
        return Decision(None, f"{snap.tip} is live")
    # Review note (gitar, PR 1167): no ancestry check. The tip is main's newest commit
    # and a release needs a merged commit, so the live release never descends from it.
    if snap.live and not applies_owed and not owes(snap.live, snap.tip):
        return Decision(
            None, f"nothing deployable changed since the live release {snap.live}"
        )
    # Migrate waits on a successful Build, since without one it would migrate before
    # any image exists: a missing Build re-runs CI, a failed one re-runs itself.
    build = _newest(
        run for run in snap.runs[BUILD] if str(run["display_title"]).endswith(snap.tip)
    )
    # Review finding declined (follow-up r2): a live, gateway-owed tip always has its
    # Build here, since the tip is main's newest commit and fetch() reads the newest 30.
    if build is None:
        stalled = f"no Build images run for {snap.tip}; re-running CI run {ci['id']}"
        return _repair(snap, now, _when(ci["updated_at"]), stalled, CI, int(ci["id"]))
    if not _build_succeeded(build, snap.jobs):
        if build["status"] != "completed":
            return Decision(
                None,
                f"Build images run {build['id']} for {snap.tip} is still open; "
                "waiting for GitHub to close it",
            )
        stalled = (
            f"Build images run {build['id']} for {snap.tip} ended "
            f"{build['conclusion']}; re-running it"
        )
        return _repair(
            snap, now, _when(build["updated_at"]), stalled, BUILD, int(build["id"])
        )
    migrates = [
        run
        for run in snap.runs[MIGRATE]
        if str(run["display_title"]).endswith(snap.tip)
    ]
    migrate = _newest(migrates)
    if migrate is None and now - _build_finished(build, snap.jobs) < SETTLE:
        # Migrate starts seconds after Build closes; that gap is not a stall.
        return Decision(None, f"Build images for {snap.tip} closed under {SETTLE} ago")
    since = _when(ci["created_at"])
    stalled = f"Migrate never started for {snap.tip}"
    if migrate is not None:
        since = max(since, _when(migrate["updated_at"]))
        # Deploy's run name carries its Migrate's, so a Deploy for another commit
        # that started later is not taken for this one.
        deploy = _newest(
            run
            for run in snap.runs[DEPLOY]
            if run["event"] == "workflow_run"
            and str(run["display_title"]).endswith(snap.tip)
        )
        if migrate["conclusion"] not in ("success", "skipped"):
            stalled = (
                f"Migrate run {migrate['id']} for {snap.tip} ended "
                f"{migrate['conclusion']}"
            )
        elif deploy is None:
            stalled = f"Deploy never started for {snap.tip}"
        else:
            since = max(since, _when(deploy["updated_at"]))
            missing = f"{snap.tip} is not live"
            if snap.live == snap.tip:
                owner = "the gateway" if snap.gateway_owed else "Terraform"
                missing = f"{owner} has not applied {snap.tip}"
            stalled = (
                f"{missing} after Deploy run {deploy['id']} ({deploy['conclusion']})"
            )
    # A displaced job never ran, so dispatching again cannot repeat a failed apply; its
    # own record keeps that retry to one per displaced Deploy when its run lists late.
    retry = f"{MIGRATE}@{snap.displaced}"
    again = (
        (snap.terraform_owed or snap.gateway_owed)
        and snap.displaced is not None
        and retry not in snap.dispatched
    )
    if not again and (
        MIGRATE in snap.dispatched
        or any(run["event"] == "workflow_dispatch" for run in migrates)
    ):
        return Decision(None, f"Migrate was already dispatched for {snap.tip}")
    reason = f"{stalled}; dispatching {MIGRATE}"
    return _repair(snap, now, since, reason, MIGRATE, marker=retry if again else None)


def _repair(
    snap: Snapshot,
    now: datetime,
    since: datetime,
    reason: str,
    workflow: str,
    rerun: int | None = None,
    marker: str | None = None,
) -> Decision:
    """The one repair for the tip, once STALL has passed since the chain stopped; a
    `marker` repeats it for a displaced Deploy, recorded under that marker."""
    if workflow in snap.dispatched and marker is None:
        return Decision(None, f"{workflow} was already repaired for {snap.tip}")
    if now - since < STALL:
        return Decision(None, f"{snap.tip}'s chain is still inside {STALL}")
    return Decision(workflow, reason, rerun, marker)


def landing_decision(
    snap: Snapshot, now: datetime, changed: Callable[[str, str], bool]
) -> Decision:
    """Dispatch the landing deploy once when the tip owes one past STALL."""
    ci, why = _owner_ci(snap)
    if ci is None:
        return Decision(None, why)
    runs = snap.runs[LANDING]
    if any(_active(run, snap.jobs, now) for run in runs):
        return Decision(None, "a landing deploy is still moving")
    if LANDING in snap.dispatched or any(run["head_sha"] == snap.tip for run in runs):
        return Decision(None, f"{snap.tip} already has a landing deploy")
    last = _newest(run for run in runs if run["conclusion"] == "success")
    if last is None:
        return Decision(None, "no successful landing deploy on record")
    if not changed(str(last["head_sha"]), snap.tip):
        return Decision(None, "landing/ is unchanged since its last deploy")
    if now - _when(ci["created_at"]) < STALL:
        return Decision(None, f"{snap.tip}'s landing deploy is still inside {STALL}")
    return Decision(LANDING, f"landing/ changed by {snap.tip}; dispatching {LANDING}")


def decide(
    snap: Snapshot,
    now: datetime,
    changed: Callable[[str, str], bool],
    owes: Callable[[str, str], bool],
) -> Iterator[Decision]:
    """The tick's decisions, lazily: the chain is acted on before landing's git
    check runs, so a failed fetch there cannot cost the Migrate dispatch."""
    if snap.paused:
        yield Decision(None, "DEPLOY_PAUSED is true")
        return
    yield chain_decision(snap, now, owes)
    yield landing_decision(snap, now, changed)


def recorded(state: Path, tip: str) -> frozenset[str]:
    """Workflows already dispatched for `tip`: a dispatched run can appear late in an
    incident, so the API alone cannot keep it to once per commit."""
    return frozenset(path.name.split(":", 1)[1] for path in state.glob(f"{tip}:*"))


def act(
    decision: Decision, state: Path, tip: str, send: Callable[[Decision], bool]
) -> None:
    """Log a decision; send its repair and record a repair that was actually sent."""
    print(f"release-healer: {decision.reason}", flush=True)
    if decision.dispatch and send(decision):
        state.mkdir(parents=True, exist_ok=True)
        (state / f"{tip}:{decision.dispatch}").touch()
        if decision.marker:
            (state / f"{tip}:{decision.marker}").touch()


def _gh(*args: str) -> Any:
    """One `gh api` call's JSON body."""
    out = subprocess.run(
        ["gh", "api", *args], check=True, capture_output=True, text=True
    ).stdout
    return json.loads(out)


def _paused(repo: str, gh: Callable[..., Any] = _gh) -> bool:
    """Whether DEPLOY_PAUSED is true; unset reads as not paused, as in the workflows."""
    try:
        variable = gh(f"repos/{repo}/actions/variables/DEPLOY_PAUSED")
    except subprocess.CalledProcessError as exc:
        if "HTTP 404" in str(exc.stderr):
            return False
        raise
    return str(variable["value"]).lower() == "true"


def dispatch(
    repo: str,
    tip: str,
    workflow: str,
    gh: Callable[..., Any] = _gh,
    run: Callable[..., Any] = subprocess.run,
    rerun: int | None = None,
) -> bool:
    """Dispatch `workflow` on main (or re-run its run `rerun`) as the owner's gh login,
    unless main moved past the tip or a pause was set since; the next tick re-judges."""
    if str(gh(f"repos/{repo}/commits/main")["sha"]) != tip:
        print(f"release-healer: main moved past {tip}; not dispatched", flush=True)
        return False
    if _paused(repo, gh):
        print("release-healer: DEPLOY_PAUSED was set; not dispatched", flush=True)
        return False
    if rerun is not None:
        run(["gh", "run", "rerun", str(rerun), "-R", repo], check=True)
    else:
        run(
            ["gh", "workflow", "run", workflow, "--ref", "main", "-R", repo], check=True
        )
    return True


def served_release(sha: str, newest_state: str) -> str:
    """The release live on production: the newest success, or none while the newest
    attempt did not succeed, since Deploy then re-releases with --retry as well."""
    return sha if newest_state in ("", "success") else ""


def last_release(repo: str, checkout: Path, mode: str) -> str:
    """One last-release.sh answer, read as Deploy reads it."""
    script = checkout / "infra" / "main-vm" / "last-release.sh"
    env = {**os.environ, "GITHUB_REPOSITORY": repo}
    return subprocess.run(
        [str(script), mode], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def live_release(repo: str, checkout: Path) -> str:
    """The release live on production, read by last-release.sh as Deploy reads it."""
    return served_release(
        last_release(repo, checkout, "sha"),
        last_release(repo, checkout, "newest-state"),
    )


def gateway_owes(repo: str, checkout: Path, tip: str) -> bool:
    """Whether Deploy's gateway job would still apply the tip; a failed read counts as
    not owing, so a blip never re-releases a live tip, and the next tick reads again."""
    try:
        since = last_release(repo, checkout, "gateway-sha")
        failed = last_release(repo, checkout, "gateway-failed")
        subprocess.run(
            ["git", "-C", str(checkout), "fetch", "--quiet", "origin"], check=True
        )
        return gateway_decision(since, tip, failed=failed, cwd=checkout)[0]
    except (subprocess.CalledProcessError, OSError) as exc:
        print(f"release-healer: gateway check failed ({exc}); not owing", flush=True)
        return False


def terraform_owes(repo: str, checkout: Path, tip: str) -> bool:
    """Whether Deploy's terraform job has yet to attempt the tip, as every merge's job
    records one; a failed read counts as not owing, as for the gateway."""
    try:
        return last_release(repo, checkout, "terraform-sha") != tip
    except (subprocess.CalledProcessError, OSError) as exc:
        print(f"release-healer: terraform check failed ({exc}); not owing", flush=True)
        return False


def apply_jobs(checkout: Path) -> set[str]:
    """The Deploy jobs the Terraform root registry names as applying a root."""
    registry = tomllib.loads((checkout / ROOTS_REGISTRY).read_text())
    return {root["job"] for root in registry["roots"] if "job" in root}


def displaced_deploy(
    repo: str,
    snap: Snapshot,
    lanes: set[str],
    gh: Callable[..., Any] = _gh,
    checkout: Path = REPO_ROOT,
) -> int | None:
    """The tip's newest Deploy run, started after its newest Migrate, when one of its
    `lanes` jobs was cancelled before any step ran; else (or on a failed read) None."""
    deploy = _newest(
        run
        for run in snap.runs[DEPLOY]
        if run["event"] == "workflow_run"
        and run["status"] == "completed"
        and str(run["display_title"]).endswith(snap.tip)
    )
    migrate = _newest(
        run
        for run in snap.runs[MIGRATE]
        if str(run["display_title"]).endswith(snap.tip)
    )
    # A Migrate newer than the Deploy is a retry that started no Deploy: wait for it.
    if deploy is None or (migrate and migrate["created_at"] > deploy["created_at"]):
        return None
    try:
        path = f"repos/{repo}/actions/runs/{deploy['id']}/jobs?per_page=100"
        jobs = [
            job for page in gh(path, "--paginate", "--slurp") for job in page["jobs"]
        ]
        appliers = apply_jobs(checkout)
    except (subprocess.CalledProcessError, OSError, ValueError, KeyError) as exc:
        print(f"release-healer: job read failed ({exc!r}); not displaced", flush=True)
        return None
    applies = [job for job in jobs if job["name"] in appliers]
    unstarted = [
        job
        for job in applies
        if job["conclusion"] == "cancelled" and not job.get("steps")
    ]
    # Any other unfinished apply owes the one repair, which a retry would bypass.
    displaced = any(job["name"] in lanes for job in unstarted) and all(
        job in unstarted or job["conclusion"] in SUCCEEDED for job in applies
    )
    return int(deploy["id"]) if displaced else None


def fetch(repo: str) -> Snapshot:
    """Read the tip, the pause, recent runs and the jobs of every open run."""
    tip = _gh(f"repos/{repo}/commits/main")
    runs: dict[str, list[Run]] = {}
    for workflow in (*CHAIN, LANDING):
        body = _gh(
            f"repos/{repo}/actions/workflows/{workflow}/runs?branch=main&per_page=30"
        )
        runs[workflow] = body["workflow_runs"]
    jobs = {
        int(run["id"]): _gh(f"repos/{repo}/actions/runs/{run['id']}/jobs")["jobs"]
        for listed in runs.values()
        for run in listed
        if run["status"] != "completed"
    }
    return Snapshot(
        tip=str(tip["sha"]),
        paused=_paused(repo),
        runs=runs,
        jobs=jobs,
    )


def owes_release(checkout: Path) -> Callable[[str, str], bool]:
    """Whether the tip carries a deployable change since the live release, by git."""

    def owes(since: str, head: str) -> bool:
        """Deploy's own test, over since...head after a fetch; a failed fetch or diff
        counts as owing, so it never costs the tick its repair."""
        try:
            subprocess.run(
                ["git", "-C", str(checkout), "fetch", "--quiet", "origin"], check=True
            )
            return should_deploy(since, head, cwd=checkout)
        except subprocess.CalledProcessError as exc:
            print(f"release-healer: live check git failed ({exc}); owing", flush=True)
            return True

    return owes


def landing_changed(checkout: Path) -> Callable[[str, str], bool]:
    """Whether landing/ changed between two commits, by git after a fetch."""

    def changed(since: str, head: str) -> bool:
        """Any landing/ path in since...head."""
        subprocess.run(
            ["git", "-C", str(checkout), "fetch", "--quiet", "origin"], check=True
        )
        paths = changed_since(since, head, cwd=checkout)
        return any(path.startswith("landing/") for path in paths)

    return changed


def main(argv: list[str] | None = None) -> int:
    """One tick: decide, log each decision and dispatch unless --dry-run."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=REPO)
    parser.add_argument("--checkout", type=Path, default=REPO_ROOT)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    state = args.checkout / ".ge-data" / "release-healer"
    snap = fetch(args.repo)
    snap = Snapshot(
        tip=snap.tip,
        paused=snap.paused,
        runs=snap.runs,
        jobs=snap.jobs,
        # Review note (gitar, PR 1167): a gh failure here fails the tick like every read
        # in fetch() does, and the 5-minute timer runs the next one; nothing is sent.
        live=live_release(args.repo, args.checkout),
        dispatched=recorded(state, snap.tip),
        # Review finding declined (follow-up r1, per-tick cost): fetch() above reads
        # every chain run each tick, paused or not; two reads and a fetch match it.
        gateway_owed=gateway_owes(args.repo, args.checkout, snap.tip),
        terraform_owed=terraform_owes(args.repo, args.checkout, snap.tip),
    )
    # Both lanes wait in a one-slot apply group that an older merge's job can take.
    lanes = {"terraform"} if snap.terraform_owed else set()
    lanes |= {"gateway"} if snap.gateway_owed else set()
    if lanes:
        snap = replace(
            snap, displaced=displaced_deploy(args.repo, snap, lanes, _gh, args.checkout)
        )

    def send(decision: Decision) -> bool:
        """Send the decision's repair for this tick's tip."""
        assert decision.dispatch is not None
        return dispatch(args.repo, snap.tip, decision.dispatch, rerun=decision.rerun)

    changed, owes = landing_changed(args.checkout), owes_release(args.checkout)
    for decision in decide(snap, datetime.now(UTC), changed, owes):
        if args.dry_run:
            print(f"release-healer: {decision.reason} (dry run)")
        else:
            act(decision, state, snap.tip, send)
    return 0


if __name__ == "__main__":
    sys.exit(main())
