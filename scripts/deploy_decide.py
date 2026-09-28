"""The Deploy workflow's two decisions (KTD9), kept here so they are tested.

deploy_decide.py pending --since <sha or ""> --head <sha>
    prints deploy=true|false for $GITHUB_OUTPUT
deploy_decide.py rollback --target <payload.json> --current <payload.json>
    exits 1 when the target release needs a different database head
"""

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
    "scripts/build_hosted_image.py",
    "scripts/build_batch_runner_image.py",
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


def rollback_refusal(
    target: dict[str, object], current: dict[str, object]
) -> str | None:
    """A release built for another database head would be refused by the worker's
    schema gate, so the rollback is refused here with the way forward."""
    if target.get("alembic_head") == current.get("alembic_head"):
        return None
    return (
        f"release {target.get('commit')} expects database head "
        f"{target.get('alembic_head')}, but production is at "
        f"{current.get('alembic_head')}; see {MIGRATION_RUNBOOK} before rolling back"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pending = commands.add_parser("pending")
    pending.add_argument("--since", default="")
    pending.add_argument("--head", required=True)
    rollback = commands.add_parser("rollback")
    rollback.add_argument("--target", type=Path, required=True)
    rollback.add_argument("--current", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "pending":
        decision = should_deploy(args.since, args.head)
        print(f"deploy={'true' if decision else 'false'}")
        return 0
    refusal = rollback_refusal(
        json.loads(args.target.read_text()), json.loads(args.current.read_text())
    )
    if refusal:
        print(refusal, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
