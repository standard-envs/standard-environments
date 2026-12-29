"""Decide which commits Build and Deploy admit and which schema a release needs."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from time import sleep
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
# Reruns a gh call a network blip failed (STA-198); it sits beside this script.
RETRY_NETWORK = Path(__file__).with_name("retry_network.sh")
RETRY_NOTICE = "::warning title=Network retry::"
SANDBOX_SHELL_PIN = "sandbox_image/shell.digest"
SANDBOX_CA_INPUTS = (
    "infra/sandboxes/kms.tf",
    "infra/sandboxes/outputs.tf",
    "infra/control-plane/dev/main_vm.tf",
)
#: Paths whose change ships in the images or beast's worktree. infra/main-vm is
#: not here: the VM reads it at boot, so it rolls out through Terraform.
DEPLOYABLE = (
    "services/",
    "packages/",
    "web/",
    "images/",
    "uv.lock",
    "pyproject.toml",
    ".python-version",
    ".nvmrc",
    ".bun-version",
    "scripts/build_hosted_image.py",
    "scripts/zero_runtime_inputs.py",
    "scripts/hosted_image_apt.sh",
    "scripts/hosted_build_record.py",
    "scripts/temporal-dev.sh",
    "scripts/build_batch_runner_image.py",
    "scripts/build_egress_sidecar_image.py",
    # Beast's units, release.sh and the release healer run from its release worktree.
    "infra/main-vm/compose.yaml",
    "infra/main-vm/ge-release.sh",
    "infra/beast/",
    "scripts/release_healer.py",
    "okf/research/gateway-smokes.json",
    SANDBOX_SHELL_PIN,
)
#: Paths Deploy's gateway job applies with Terraform (infra/litellm/gcp mounts them).
GATEWAY_TREES = ("infra/litellm/",)
#: What starts the gateway job: those paths and the file call_records.tf reads.
GATEWAY = (*GATEWAY_TREES, "services/worker/src/ge_worker/call_record_retention.json")
MIGRATION_RUNBOOK = "okf/runbooks/approved-database-migrations.md"
BUILD_RUN_TITLE = re.compile(r"Build images ([0-9a-f]{40})")
BUILD_ACTIVE_STATES = ("queued", "pending", "in_progress")


def deployable(paths: list[str]) -> list[str]:
    return [path for path in paths if path.startswith(DEPLOYABLE)]


def changed_since(since: str, head: str, *, cwd: Path = REPO_ROOT) -> list[str]:
    # git, not the compare API: its file list stops at 300 paths.
    out = subprocess.run(
        ["git", "diff", "--name-only", f"{since}...{head}"],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return out.splitlines()


def pending_decision(
    since: str,
    head: str,
    *,
    cwd: Path = REPO_ROOT,
    retry: bool = False,
    candidate: dict[str, Any] | None = None,
    released: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Whether to release `head`, and the reason the Deploy log states for it."""
    if retry:
        return True, "the newest release attempt did not succeed"
    if not since:
        return True, "no successful production release on record"
    if candidate:
        previous = released or {}
        if not previous.get("pair"):
            return True, "first paired release"
        if candidate["pair"]["private"]["sha"] != previous["pair"]["private"]["sha"]:
            fields = (
                "web",
                "control_plane",
                "zero",
                "plugin_run",
                "runtime",
                "sidecar",
                "alembic_head",
            )
            if any(candidate[key] != previous.get(key) for key in fields):
                return True, "hosted inputs changed the release"
    paths = deployable(changed_since(since, head, cwd=cwd))
    if not paths:
        return False, f"nothing deployable changed in {since}...{head}"
    return True, f"{since}...{head} changes {', '.join(paths)}"


def gateway_decision(
    since: str, head: str, *, failed: str = "", cwd: Path = REPO_ROOT
) -> tuple[bool, str]:
    """Whether Deploy applies the gateway for `head`: after a failed newest attempt it
    contains, never when that attempt is newer, else when infra/litellm/ changed."""

    def contains(newer: str, older: str) -> bool:
        """Whether `newer` has `older` in its history (or is it)."""
        ancestry = ["git", "merge-base", "--is-ancestor", older, newer]
        done = subprocess.run(ancestry, cwd=cwd, check=False)
        # Exit 1 is "not an ancestor"; any other status (an unknown commit, a signal)
        # is an error.
        if done.returncode not in (0, 1):
            raise subprocess.CalledProcessError(done.returncode, ancestry)
        return done.returncode == 0

    # Main is linear, so a failed commit git cannot order against head is off main (a
    # rewrite, its object perhaps still here); retrying head is the one way out of it.
    known = ["git", "cat-file", "-e", f"{failed}^{{commit}}"]
    placed = bool(failed) and (
        subprocess.run(known, cwd=cwd, check=False).returncode == 0
        and (contains(head, failed) or contains(failed, head))
    )
    if failed and not placed:
        # A head older than the last success would still undo that success.
        if since and contains(since, head) and not contains(head, since):
            return False, f"the gateway apply at {since} already carries {head}"
        return True, f"the newest gateway apply attempt, at {failed}, did not succeed"
    if failed and contains(head, failed):
        return True, f"the newest gateway apply attempt, at {failed}, did not succeed"
    # A failed apply may leave a newer commit partly live; an older one would undo it.
    if failed and contains(failed, head):
        return (
            False,
            f"the newer gateway apply attempt at {failed} already carries {head}",
        )
    if not since:
        return True, "no successful gateway apply on record"
    paths = [p for p in changed_since(since, head, cwd=cwd) if p.startswith(GATEWAY)]
    if not paths:
        return False, f"nothing under infra/litellm/ changed in {since}...{head}"
    return True, f"{since}...{head} changes {', '.join(paths)}"


def older_build(candidate: dict[str, Any], previous: dict[str, Any]) -> bool:
    """Order builds of one public commit by workflow run number, then attempt."""
    if previous.get("commit") != candidate["commit"] or not previous.get("pair"):
        return False
    if not candidate.get("pair"):
        return True

    def order(payload: dict[str, Any]) -> tuple[int, int]:
        """A rerun of an earlier Build never overtakes a later one."""
        attempt = payload["pair"]["release_id"].split("-")[1]
        return payload["run_number"], int(attempt)

    return order(candidate) < order(previous)


def sandbox_base_inputs(
    candidate: dict[str, Any], infra: str, *, cwd: Path = REPO_ROOT
) -> dict[str, Any]:
    """Identify the released recipe, shell pin and Terraform CA inputs."""
    if not candidate.get("pair") or not candidate.get("sandbox_recipe_tree"):
        return {}
    refs = [
        f"{candidate['commit']}:{SANDBOX_SHELL_PIN}",
        *(f"{infra}:{path}" for path in SANDBOX_CA_INPUTS),
    ]
    shell, *ca = subprocess.check_output(
        ["git", "rev-parse", *refs], cwd=cwd, text=True
    ).splitlines()
    return {"recipe": candidate["sandbox_recipe_tree"], "shell": shell, "ca": ca}


def sandbox_base_pending(inputs: dict[str, Any], previous: dict[str, Any]) -> bool:
    """Arm the bake for a changed input or an unfinished attempt."""
    return bool(inputs) and (
        previous.get("outcome") != "ready" or inputs != previous.get("inputs")
    )


def sandbox_base_fresh(
    candidate: dict[str, Any],
    selections: list[dict[str, Any]],
    *,
    main_ref: str,
    cwd: Path = REPO_ROOT,
) -> bool:
    """Reject released descendants and newer Builds of the same public commit."""
    newer_commits = set(
        subprocess.check_output(
            ["git", "rev-list", f"{candidate['commit']}..{main_ref}"],
            cwd=cwd,
            text=True,
        ).splitlines()
    )
    return not any(
        selection["commit"] in newer_commits or older_build(candidate, selection)
        for selection in selections
    )


def superseded(
    commit: str,
    last: str,
    *,
    cwd: Path = REPO_ROOT,
    paused: bool = False,
    built: str = "",
    released: str = "",
    tick: bool = False,
    failed: str = "",
) -> bool:
    """Whether the last release already contains this commit, or a pause (perhaps over a
    rollback) holds it back and it carries no migration that must ship with it. A tick
    that re-names a successful Terraform apply skips it, so an unchanged tip opens no
    Deployment; a failed attempt (`failed`) still runs."""
    # No path test skips a newer tip: a root's plan moves with no file change (gcpbatch
    # looks its boot image up by family) and DEPLOYABLE lists neither terraform root, so
    # only the whole-root plan can tell. Main plans every newer commit already; this
    # skip adds only the exact tip that last applied.
    if tick and commit and commit == last and not failed:
        return True
    if paused and built and built == released:
        return True
    if not last or commit == last:
        return False
    ancestry = ["git", "merge-base", "--is-ancestor", commit, last]
    return subprocess.run(ancestry, cwd=cwd, check=False).returncode == 0


def _build_notice(message: str, summary: Path) -> None:
    """Record a supersession or a run left running in the job log and run summary."""
    print(message, file=sys.stderr)
    with summary.open("a", encoding="utf-8") as output:
        print(f"- {message}", file=output)


def _gh(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run `gh` through the retry helper; on failure, print its stderr too."""
    done = subprocess.run(
        [str(RETRY_NETWORK), "gh", *args], check=False, capture_output=True, text=True
    )
    for line in done.stderr.splitlines():
        if line.startswith(RETRY_NOTICE) or (check and done.returncode):
            print(line, file=sys.stderr)
    if check:
        done.check_returncode()
    return done


def _build_job_waiting(run_endpoint: str) -> bool | None:
    """Whether the latest attempt's Beast job is queued or absent; None when its jobs
    could not be read, leaving that run uncancelled rather than failing admission."""
    try:
        done = _gh("api", f"{run_endpoint}/jobs?filter=latest", "--paginate", "--slurp")
        pages = json.loads(done.stdout)
        return all(
            job["name"] != "build" or job["status"] == "queued"
            for page in pages
            for job in page["jobs"]
        )
    except subprocess.CalledProcessError:
        # _gh printed the command's stderr; the caller's notice names the skipped run.
        return None
    except (ValueError, TypeError, KeyError):
        print(
            f"Could not read the jobs of {run_endpoint}; leaving it running.",
            file=sys.stderr,
        )
        return None


def _request_build_cancel(run_endpoint: str) -> subprocess.CompletedProcess[str]:
    """Request ordinary GitHub workflow cancellation; a repeat's 409 is not an error."""
    return _gh("api", "--method", "POST", f"{run_endpoint}/cancel", check=False)


def _cancel_older_builds(
    head: str, repository: str, summary: Path, *, cwd: Path
) -> None:
    """Cancel ancestor runs whose Beast job is still waiting."""
    # Review note: a dispatched Build is left out on purpose: a stale one fails its own
    # admission or finishes unused (Migrate matches Build by commit), so only runner
    # time is lost, never a wrong release (ADR-0028 decision 9).
    seen: set[int] = set()
    for status in BUILD_ACTIVE_STATES:
        endpoint = (
            f"repos/{repository}/actions/workflows/build-images.yml/runs"
            f"?branch=main&event=workflow_run&status={status}&per_page=100"
        )
        try:
            pages = json.loads(_gh("api", endpoint, "--paginate", "--slurp").stdout)
            runs = [run for page in pages for run in page["workflow_runs"]]
        except (subprocess.CalledProcessError, ValueError, TypeError, KeyError):
            print(
                f"Could not list active Build runs ({status}); leaving older builds "
                "running.",
                file=sys.stderr,
            )
            continue
        for run in runs:
            if not isinstance(run, dict):
                continue
            run_id = run.get("id")
            display_title = run.get("display_title")
            title = (
                BUILD_RUN_TITLE.fullmatch(display_title)
                if isinstance(display_title, str)
                else None
            )
            if (
                not isinstance(run_id, int)
                or run_id < 1
                or run_id in seen
                or run.get("head_branch") != "main"
                or run.get("event") != "workflow_run"
                or run.get("status") not in BUILD_ACTIVE_STATES
                or not title
                or not superseded(title[1], head, cwd=cwd)
            ):
                continue
            seen.add(run_id)
            run_endpoint = f"repos/{repository}/actions/runs/{run_id}"
            waiting = _build_job_waiting(run_endpoint)
            if waiting is None:
                _build_notice(
                    f"Could not read the jobs of Build images {title[1]} "
                    f"https://github.com/{repository}/actions/runs/{run_id}; "
                    "left running; Deploy still refuses a commit a newer release "
                    "contains.",
                    summary,
                )
                continue
            if not waiting:
                continue
            result = _request_build_cancel(run_endpoint)
            if result.returncode and "(HTTP 409)" not in result.stderr:
                detail = (
                    result.stderr.strip().splitlines() or [f"exit {result.returncode}"]
                )[-1]
                _build_notice(
                    f"Could not cancel Build images {title[1]} "
                    f"https://github.com/{repository}/actions/runs/{run_id}; "
                    f"left running: {detail}",
                    summary,
                )
                continue
            outcome = (
                "cancellation requested"
                if result.returncode == 0
                else "cancellation conflicted"
            )
            _build_notice(
                f"Superseded by {head}: Build images {title[1]} "
                f"https://github.com/{repository}/actions/runs/{run_id} "
                f"({outcome}).",
                summary,
            )


def build_admission(
    head: str,
    repository: str,
    *,
    summary: Path,
    cwd: Path = REPO_ROOT,
    cancel_older: bool = False,
) -> bool:
    """Admit the commit currently on main and optionally supersede older builds."""
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError(f"Build names no full commit SHA: {head!r}")
    tip = _gh(
        "api", f"repos/{repository}/git/ref/heads/main", "--jq", ".object.sha"
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tip):
        raise ValueError(f"main has no full commit SHA: {tip!r}")
    if head != tip:
        _build_notice(f"Build images {head} superseded by main {tip}.", summary)
        return False
    if cancel_older:
        _cancel_older_builds(head, repository, summary, cwd=cwd)
    return True


def release_refusal(
    target: dict[str, object], current: dict[str, object]
) -> str | None:
    """A release built for another database head would be refused by the worker's
    schema gate, so it is refused here with the way forward."""
    if target.get("alembic_head") == current.get("alembic_head"):
        return None
    return (
        f"release {target.get('commit')} expects database head "
        f"{target.get('alembic_head')}, but the database is at "
        f"{current.get('alembic_head')}; see {MIGRATION_RUNBOOK} before releasing it"
    )


def main(argv: list[str] | None = None) -> int:
    """Print workflow decisions or refuse a release on an incompatible schema."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pending = commands.add_parser("pending", help="print deploy=true|false")
    pending.add_argument("--since", default="")
    pending.add_argument("--head", required=True)
    pending.add_argument("--candidate", type=json.loads)
    pending.add_argument("--released", type=json.loads)
    pending.add_argument(
        "--retry", action="store_true", help="the last release attempt did not succeed"
    )
    gateway = commands.add_parser("gateway", help="print gateway=true|false")
    gateway.add_argument("--since", default="")
    gateway.add_argument("--head", required=True)
    gateway.add_argument("--failed", default="")
    stale = commands.add_parser("superseded", help="print SUPERSEDED=true|false")
    stale.add_argument("--commit", required=True)
    stale.add_argument("--last", action="append", default=[])
    stale.add_argument("--paused", action="store_true")
    stale.add_argument("--candidate", type=json.loads)
    stale.add_argument("--previous", action="append", default=[], type=json.loads)
    stale.add_argument("--built-head", default="")
    stale.add_argument("--released-head", default="")
    stale.add_argument(
        "--tick", action="store_true", help="an hourly tick may skip a commit"
    )
    stale.add_argument("--failed", default="", help="the newest attempt that failed")
    bake = commands.add_parser("sandbox-base", help="decide the sandbox host release")
    bake.add_argument("--candidate", type=json.loads, required=True)
    bake.add_argument("--infra", required=True)
    bake.add_argument("--previous", type=json.loads, required=True)
    bake_fresh = commands.add_parser(
        "sandbox-base-fresh", help="compare bake selections"
    )
    bake_fresh.add_argument("--candidate", type=json.loads, required=True)
    bake_fresh.add_argument("--main-ref", required=True)
    build = commands.add_parser("build-admission", help="admit main or stop this run")
    build.add_argument("--head", required=True)
    build.add_argument("--repository", required=True)
    build.add_argument("--summary", required=True, type=Path)
    build.add_argument("--cancel-older", action="store_true")
    check_head = commands.add_parser(
        "check-head", help="exit 3 when the release needs another database head"
    )
    check_head.add_argument("--target", type=Path, required=True)
    check_head.add_argument("--current", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "build-admission":
        accepted = build_admission(
            args.head,
            args.repository,
            summary=args.summary,
            cancel_older=args.cancel_older,
        )
        if not accepted:
            run_id = int(os.environ["GITHUB_RUN_ID"])
            result = _request_build_cancel(
                f"repos/{args.repository}/actions/runs/{run_id}"
            )
            if result.returncode:
                print(
                    f"Build cancellation request failed: {result.stderr.strip()}",
                    file=sys.stderr,
                )
            # One deadline for GitHub to stop this job. Success would admit Migrate.
            sleep(60)
            print(
                "GitHub did not stop the superseded Build within the deadline.",
                file=sys.stderr,
            )
            return 1
        print("current=true")
        return 0
    if args.command == "pending":
        decision, reason = pending_decision(
            args.since,
            args.head,
            retry=args.retry,
            candidate=args.candidate,
            released=args.released,
        )
        print(f"deploy: {reason}", file=sys.stderr)
        print(f"deploy={'true' if decision else 'false'}")
        return 0
    if args.command == "gateway":
        decision, reason = gateway_decision(args.since, args.head, failed=args.failed)
        print(f"gateway: {reason}", file=sys.stderr)
        print(f"gateway={'true' if decision else 'false'}")
        return 0
    if args.command == "sandbox-base":
        inputs = sandbox_base_inputs(args.candidate, args.infra)
        pending_bake = sandbox_base_pending(inputs, args.previous)
        print(json.dumps({"inputs": inputs, "pending": pending_bake}))
        return 0
    if args.command == "sandbox-base-fresh":
        selections = [json.loads(line) for line in sys.stdin if line.strip()]
        fresh = sandbox_base_fresh(args.candidate, selections, main_ref=args.main_ref)
        print("true" if fresh else "false")
        return 0
    if args.command == "superseded":
        # The newest success and the newest attempt: a failed one may have moved the VM.
        skip = any(
            superseded(
                args.commit,
                last,
                cwd=REPO_ROOT,
                paused=args.paused,
                built=args.built_head,
                released=args.released_head,
                tick=args.tick,
                failed=args.failed,
            )
            for last in args.last or [""]
        ) or any(older_build(args.candidate, previous) for previous in args.previous)
        print(f"SUPERSEDED={'true' if skip else 'false'}")
        return 0
    refusal = release_refusal(
        json.loads(args.target.read_text()), json.loads(args.current.read_text())
    )
    if refusal:
        print(refusal, file=sys.stderr)
        # Not 1, which a crash also returns: Deploy skips an older release on this.
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
