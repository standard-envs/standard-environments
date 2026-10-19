"""Beast's release healer: restarts a release chain a dropped GitHub event stalled, by
dispatching Migrate database once for main's tip (okf/runbooks/main-vm.md)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from deploy_decide import changed_since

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

Run = dict[str, Any]


@dataclass(frozen=True)
class Snapshot:
    """What GitHub showed at one tick: main's tip, the pause and recent runs."""

    tip: str
    paused: bool
    runs: dict[str, list[Run]]
    jobs: dict[int, list[Run]]
    #: Workflows this healer already dispatched for the tip, from its own record.
    dispatched: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class Decision:
    """A workflow to dispatch (or none) and the line the journal records."""

    dispatch: str | None
    reason: str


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


def chain_decision(snap: Snapshot, now: datetime) -> Decision:
    """Dispatch Migrate once when the tip's chain stopped short of Deploy past STALL."""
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
    # Migrate waits on a successful Build; a failed or missing one is not a lost event,
    # and Migrate without one would migrate before any image exists.
    build = _newest(
        run for run in snap.runs[BUILD] if str(run["display_title"]).endswith(snap.tip)
    )
    if build is None:
        return Decision(None, f"no Build images run for {snap.tip}; left for the owner")
    if not _build_succeeded(build, snap.jobs):
        return Decision(
            None,
            f"Build images run {build['id']} for {snap.tip} did not succeed; "
            "left for the owner",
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
    if migrate is not None:
        finished = _when(migrate["updated_at"])
        # Deploy's run name carries its Migrate's, so a Deploy for another commit
        # that started later is not taken for this one.
        if any(
            run["event"] == "workflow_run"
            and str(run["display_title"]).endswith(snap.tip)
            for run in snap.runs[DEPLOY]
        ):
            return Decision(None, f"{snap.tip} reached Deploy")
        if migrate["conclusion"] not in ("success", "skipped"):
            return Decision(
                None,
                f"Migrate run {migrate['id']} for {snap.tip} ended "
                f"{migrate['conclusion']}; left for the owner",
            )
        since = max(since, finished)
    if MIGRATE in snap.dispatched or any(
        run["event"] == "workflow_dispatch" for run in migrates
    ):
        return Decision(None, f"Migrate was already dispatched for {snap.tip}")
    if now - since < STALL:
        return Decision(None, f"{snap.tip}'s chain is still inside {STALL}")
    stalled = "Migrate never started" if migrate is None else "Deploy never started"
    return Decision(MIGRATE, f"{stalled} for {snap.tip}; dispatching {MIGRATE}")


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
    snap: Snapshot, now: datetime, changed: Callable[[str, str], bool]
) -> Iterator[Decision]:
    """The tick's decisions, lazily: the chain is acted on before landing's git
    check runs, so a failed fetch there cannot cost the Migrate dispatch."""
    if snap.paused:
        yield Decision(None, "DEPLOY_PAUSED is true")
        return
    yield chain_decision(snap, now)
    yield landing_decision(snap, now, changed)


def recorded(state: Path, tip: str) -> frozenset[str]:
    """Workflows already dispatched for `tip`: a dispatched run can appear late in an
    incident, so the API alone cannot keep it to once per commit."""
    return frozenset(path.name.split(":", 1)[1] for path in state.glob(f"{tip}:*"))


def act(decision: Decision, state: Path, tip: str, send: Callable[[str], bool]) -> None:
    """Log a decision; dispatch it and record a dispatch that was actually sent."""
    print(f"release-healer: {decision.reason}", flush=True)
    if decision.dispatch and send(decision.dispatch):
        state.mkdir(parents=True, exist_ok=True)
        (state / f"{tip}:{decision.dispatch}").touch()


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
) -> bool:
    """Dispatch `workflow` on main as the owner's gh login, unless main moved past the
    tip the decision checked or a pause was set since; the next tick judges again."""
    if str(gh(f"repos/{repo}/commits/main")["sha"]) != tip:
        print(f"release-healer: main moved past {tip}; not dispatched", flush=True)
        return False
    if _paused(repo, gh):
        print("release-healer: DEPLOY_PAUSED was set; not dispatched", flush=True)
        return False
    run(["gh", "workflow", "run", workflow, "--ref", "main", "-R", repo], check=True)
    return True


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
        snap.tip, snap.paused, snap.runs, snap.jobs, recorded(state, snap.tip)
    )

    def send(workflow: str) -> bool:
        """Dispatch for this tick's tip."""
        return dispatch(args.repo, snap.tip, workflow)

    for decision in decide(snap, datetime.now(UTC), landing_changed(args.checkout)):
        if args.dry_run:
            print(f"release-healer: {decision.reason} (dry run)")
        else:
            act(decision, state, snap.tip, send)
    return 0


if __name__ == "__main__":
    sys.exit(main())
