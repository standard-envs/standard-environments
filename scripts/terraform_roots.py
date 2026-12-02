"""Check infra/terraform-roots.toml against infra/'s .tf directories, list a Deploy
job's roots or the roots with tests, and refuse a plan that loses a secret version."""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Run as a script the sibling is importable; as `scripts.terraform_roots` it is not.
try:
    from deploy_decide import GATEWAY
except ModuleNotFoundError:
    from scripts.deploy_decide import GATEWAY

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY = "infra/terraform-roots.toml"
#: The deploy.yml jobs that apply the roots the registry gives them.
JOBS = ("terraform", "gateway")
SECRET_VERSION = "google_secret_manager_secret_version"
#: The one policy that leaves a replaced version mountable: DISABLE strands it too.
KEPT = "ABANDON"
#: Terraform's functions that read a file or folder by path: templatefile and file*.
READ_CALL = re.compile(r"\b(?:file\w*|templatefile)\s*\(\s*")
#: The one path argument the selection resolves: a literal path from `${path.module}`.
LITERAL = re.compile(r'"\$\{path\.module\}/([^"$%\\]+)"\s*[,)]')


def _tf_dirs(repo: Path) -> set[str]:
    """Every directory under infra/ with .tf files, roots and modules alike."""
    return {
        tf.parent.relative_to(repo).as_posix() for tf in (repo / "infra").rglob("*.tf")
    }


def _registry(repo: Path) -> dict[str, Any]:
    """The registry's `[[roots]]` and `[[modules]]` tables, read from *repo*."""
    return tomllib.loads((repo / REGISTRY).read_text())


def _read_calls(folder: Path, repo: Path) -> Iterator[tuple[str, str | None]]:
    """Each file-reading call in *folder*'s own .tf files, as its `file:line` and the
    repo path it reads, or None when its argument is not a literal path."""
    base = folder.relative_to(repo).as_posix()
    for tf in sorted(folder.glob("*.tf")):
        text = tf.read_text()
        for call in READ_CALL.finditer(text):
            line = text.count("\n", 0, call.start()) + 1
            literal = LITERAL.match(text, call.end())
            read = posixpath.normpath(f"{base}/{literal[1]}") if literal else None
            yield f"{tf.relative_to(repo).as_posix()}:{line}", read


def _one_root(job: str, count: int) -> str:
    """Why *job*, which applies exactly one root, cannot take *count* of them."""
    return f"{REGISTRY} gives job {job} {count} roots; it applies exactly one"


def problems(repo: Path = REPO_ROOT) -> list[str]:
    """Each way the registry and the .tf directories under infra/ disagree."""
    # Review 2026-12-01 asked for the old ABANDON scan of .tf files: STA-164 reads no
    # HCL, and this check runs only in Deploy's terraform job, as check-plan does, so
    # the scan gave no earlier signal than check-plan's on the plan Deploy applies.
    registry = _registry(repo)
    roots, modules = registry.get("roots", []), registry.get("modules", [])
    dirs = _tf_dirs(repo)
    paths = [entry.get("path", "") for entry in roots + modules]
    found = [
        f"{path} has .tf files that {REGISTRY} names neither as a root nor a module"
        for path in sorted(dirs - set(paths))
    ]
    found += [
        f"{path} is in {REGISTRY} but has no .tf files"
        for path in paths
        if path not in dirs
    ]
    found += [
        f"{path} is in {REGISTRY} more than once"
        for path in sorted({path for path in paths if paths.count(path) > 1})
    ]
    for entry in roots:
        path = entry.get("path", "")
        job, exempt = entry.get("job"), str(entry.get("exempt", "")).strip()
        if job and exempt:
            found.append(f"{path} names both a job and exempt")
        elif not job and not exempt:
            found.append(f"{path} names neither a job nor exempt with its reason")
        elif job and job not in JOBS:
            found.append(
                f"{path} names job {job}, which takes no roots from {REGISTRY}"
            )
    gateway = [
        entry.get("path", "") for entry in roots if entry.get("job") == "gateway"
    ]
    if len(gateway) != 1:
        found.append(_one_root("gateway", len(gateway)))
    trigger = " or ".join(GATEWAY)
    found += [
        f"{path} names job gateway, which runs only on a change under {trigger}"
        for path in gateway
        if not f"{path}/".startswith(GATEWAY)
    ]
    for entry in roots:
        found += [
            f'{where} reads a path other than "${{path.module}}/<literal>", which the'
            " pre-push selection cannot follow"
            for where, read in _read_calls(repo / entry.get("path", ""), repo)
            if read is None
        ]
    for entry in modules:
        found += [
            f"{where} reads a file from a module, which the pre-push selection does not"
            " follow"
            for where, _ in _read_calls(repo / entry.get("path", ""), repo)
        ]
    return found


def deployed(repo: Path = REPO_ROOT, job: str = "terraform") -> list[str]:
    """The roots the registry gives Deploy's *job*, in registry order."""
    roots = _registry(repo).get("roots", [])
    return [entry["path"] for entry in roots if entry.get("job") == job]


def tested(repo: Path = REPO_ROOT) -> list[str]:
    """Each registry root, applied or exempt, that has a tests/ folder, in order."""
    # Review (Open Code Review), shown invalid: the registry is a reviewed file of the
    # same tree as the Makefile that runs this list, so a root outside infra/ runs only
    # that tree's own code, and Deploy's `check` refuses it as holding no .tf files.
    roots = _registry(repo).get("roots", [])
    return [
        entry["path"] for entry in roots if (repo / entry["path"] / "tests").is_dir()
    ]


def reads(repo: Path = REPO_ROOT) -> list[str]:
    """Each repo path a tested root's own .tf reads, so a change to it runs Terraform's
    tests; a tree with no registry reads none."""
    if not (repo / REGISTRY).is_file():
        return []
    return sorted(
        {
            read
            for root in tested(repo)
            for _, read in _read_calls(repo / root, repo)
            if read is not None
        }
    )


def lost_versions(plan: dict[str, Any]) -> list[str]:
    """Each managed secret version the plan destroys on a state policy but ABANDON, or
    leaves on such a policy for a later replace; names addresses, never values."""
    found = []
    for resource in plan.get("resource_changes") or []:
        if resource.get("mode") != "managed" or resource.get("type") != SECRET_VERSION:
            continue
        change = resource["change"]
        actions = "/".join(change["actions"])
        address = resource["address"] + (
            f" (deposed {resource['deposed']})" if resource.get("deposed") else ""
        )
        # Terraform destroys with the policy its state holds, not the config's.
        held = (change.get("before") or {}).get("deletion_policy") or "unset"
        after = change.get("after")
        planned = (after or {}).get("deletion_policy") or "unset"
        if (change.get("after_unknown") or {}).get("deletion_policy"):
            planned = "unknown"
        if "delete" in change["actions"] and held != KEPT:
            found.append(
                f"{address} ({actions}) is destroyed on deletion_policy {held}; "
                f'apply deletion_policy = "{KEPT}" to its state first'
            )
        elif after is not None and planned != KEPT:
            found.append(
                f"{address} ({actions}) is planned on deletion_policy {planned}; "
                f'set deletion_policy = "{KEPT}"'
            )
    return found


def _check_plan() -> int:
    """Read `terraform show -json <saved plan>` on stdin and print an error annotation
    for each lost version, or one pass line."""
    plan = json.load(sys.stdin)
    version = str(plan.get("format_version", ""))
    if not version.startswith("1."):
        print(
            "::error title=Terraform plan not read::the saved plan's JSON format is "
            f"{version or 'missing'}; this check reads format 1.x only"
        )
        return 1
    lost = lost_versions(plan)
    for problem in lost:
        print(f"::error title=Secret version not kept::{problem}")
    if not lost:
        print(
            "the plan destroys no secret version and leaves none on a policy "
            f"but {KEPT}"
        )
    return 1 if lost else 0


def main(argv: list[str] | None = None) -> int:
    """`check` prints an error per problem, `deploy` lists a job's roots, `tested` lists
    the roots with tests, and `check-plan` judges a saved plan's JSON on stdin."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "deploy", "tested", "check-plan"])
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("--job", choices=JOBS, default="terraform")
    parser.add_argument(
        "--one", action="store_true", help="exit red unless the job has one root"
    )
    args = parser.parse_args(argv)
    if args.command == "check-plan":
        return _check_plan()
    if args.command == "tested":
        roots = tested(args.repo)
        if not roots:
            print(
                f"::error title=No Terraform root tested::{REGISTRY} names no root"
                " with a tests/ folder",
                file=sys.stderr,
            )
            return 1
        print("\n".join(roots))
        return 0
    if args.command == "deploy":
        roots = deployed(args.repo, args.job)
        if args.one and len(roots) != 1:
            print(
                "::error title=Terraform root not deployed::"
                + _one_root(args.job, len(roots)),
                file=sys.stderr,
            )
            return 1
        print("\n".join(roots))
        return 0
    found = problems(args.repo)
    for problem in found:
        print(f"::error title=Terraform root not deployed::{problem}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
