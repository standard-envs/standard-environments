"""The Deploy workflow's two decisions (KTD9): whether anything deployable changed,
and whether a release needs a database head other than the current one."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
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
    "scripts/build_hosted_image.py",
    "scripts/temporal-dev.sh",
    "scripts/build_batch_runner_image.py",
    # Beast's units, release.sh and the release healer run from its release worktree.
    "infra/beast/",
    "scripts/release_healer.py",
    "okf/research/gateway-smokes.json",
)
MIGRATION_RUNBOOK = "okf/runbooks/approved-database-migrations.md"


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


def should_deploy(since: str, head: str, *, cwd: Path = REPO_ROOT) -> bool:
    """With no successful production deployment on record, everything is new."""
    return not since or bool(deployable(changed_since(since, head, cwd=cwd)))


def superseded(
    commit: str,
    last: str,
    *,
    cwd: Path = REPO_ROOT,
    paused: bool = False,
    built: str = "",
    released: str = "",
) -> bool:
    """Whether the last release already contains this commit, or a pause (perhaps over a
    rollback) holds it back and it carries no migration that must ship with it."""
    if paused and built and built == released:
        return True
    if not last or commit == last:
        return False
    ancestry = ["git", "merge-base", "--is-ancestor", commit, last]
    return subprocess.run(ancestry, cwd=cwd, check=False).returncode == 0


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


def migration_admitted(jobs: dict[str, object]) -> bool:
    """Whether a Migrate run's `pending` job decided (it skips when paused): once it
    has, its migration may have committed, so Deploy must follow."""
    listed = jobs.get("jobs")
    return isinstance(listed, list) and any(
        isinstance(job, dict)
        and job.get("name") == "pending"
        and job.get("conclusion") == "success"
        for job in listed
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pending = commands.add_parser("pending", help="print deploy=true|false")
    pending.add_argument("--since", default="")
    pending.add_argument("--head", required=True)
    pending.add_argument(
        "--retry", action="store_true", help="the last release attempt did not succeed"
    )
    admitted = commands.add_parser("admitted", help="print admitted=true|false")
    admitted.add_argument("--jobs", type=Path, required=True)
    stale = commands.add_parser("superseded", help="print SUPERSEDED=true|false")
    stale.add_argument("--commit", required=True)
    stale.add_argument("--last", action="append", default=[])
    stale.add_argument("--paused", action="store_true")
    stale.add_argument("--built-head", default="")
    stale.add_argument("--released-head", default="")
    check_head = commands.add_parser(
        "check-head", help="exit 1 when the release needs another database head"
    )
    check_head.add_argument("--target", type=Path, required=True)
    check_head.add_argument("--current", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "pending":
        decision = args.retry or should_deploy(args.since, args.head)
        print(f"deploy={'true' if decision else 'false'}")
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
            )
            for last in args.last or [""]
        )
        print(f"SUPERSEDED={'true' if skip else 'false'}")
        return 0
    if args.command == "admitted":
        decided = migration_admitted(json.loads(args.jobs.read_text()))
        print(f"admitted={'true' if decided else 'false'}")
        return 0
    refusal = release_refusal(
        json.loads(args.target.read_text()), json.loads(args.current.read_text())
    )
    if refusal:
        print(refusal, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
