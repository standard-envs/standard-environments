"""Check that infra/terraform-roots.toml names every Terraform root under infra/, and
list the roots Deploy's terraform job applies, in order."""

from __future__ import annotations

import argparse
import re
import tomllib
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY = "infra/terraform-roots.toml"
WORKFLOW = ".github/workflows/deploy.yml"
#: The deploy.yml job this script lists roots for.
TERRAFORM_JOB = "terraform"
MODULE_SOURCE = re.compile(r'^\s*source\s*=\s*"(\.\.?/[^"]+)"', re.MULTILINE)
SECRET_VERSION = re.compile(
    r'^resource\s+"google_secret_manager_secret_version"\s+"([^"]+)"\s*\{', re.MULTILINE
)
#: The one policy that leaves a replaced version mountable: DISABLE strands it too.
KEPT = re.compile(r'^\s*deletion_policy\s*=\s*"ABANDON"', re.MULTILINE)


def find_roots(repo: Path) -> set[str]:
    """Directories under infra/ with .tf files that no directory uses as a module."""
    dirs = {tf.parent for tf in (repo / "infra").rglob("*.tf")}
    modules = {
        (tf.parent / source).resolve()
        for tf in (repo / "infra").rglob("*.tf")
        for source in MODULE_SOURCE.findall(tf.read_text())
    }
    return {d.relative_to(repo).as_posix() for d in dirs if d.resolve() not in modules}


def _entries(repo: Path) -> list[dict[str, str]]:
    """The registry's [[roots]] entries, in file order."""
    return list(tomllib.loads((repo / REGISTRY).read_text()).get("roots", []))


def _block(text: str, start: int) -> str:
    """The brace-balanced block whose opening brace ends at *start*."""
    depth = 1
    for i in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[start:i]
    return text[start:]


def _destroyed_secret_versions(repo: Path, root: str) -> list[str]:
    """Each secret version in *root* that an apply replacing it would destroy."""
    found = []
    for tf in sorted((repo / root).glob("*.tf")):
        text = tf.read_text()
        for match in SECRET_VERSION.finditer(text):
            if not KEPT.search(_block(text, match.end())):
                where = tf.relative_to(repo).as_posix()
                name = f"google_secret_manager_secret_version.{match.group(1)}"
                found.append(
                    f"{where}: {name} strands a revision mounting it when replaced; "
                    'set deletion_policy = "ABANDON"'
                )
    return found


def problems(repo: Path = REPO_ROOT) -> list[str]:
    """Each way the registry and infra/ disagree, or a root strands a mounted secret."""
    roots = find_roots(repo)
    entries = _entries(repo)
    workflow = repo / WORKFLOW
    jobs = (
        set(yaml.safe_load(workflow.read_text())["jobs"]) if workflow.exists() else None
    )
    named = {entry.get("path", "") for entry in entries}
    found = [
        f"{root} is a Terraform root that {REGISTRY} does not name"
        for root in sorted(roots - named)
    ]
    for entry in entries:
        path = entry.get("path", "")
        job, exempt = entry.get("job"), str(entry.get("exempt", "")).strip()
        if path not in roots:
            found.append(f"{path} is in {REGISTRY} but is not a Terraform root")
        elif job and exempt:
            found.append(f"{path} names both a job and exempt")
        elif not job and not exempt:
            found.append(f"{path} names neither a job nor exempt with its reason")
        elif job and jobs is not None and job not in jobs:
            found.append(f"{path} names job {job}, which deploy.yml does not have")
    for root in sorted(roots):
        found += _destroyed_secret_versions(repo, root)
    return found


def deployed(repo: Path = REPO_ROOT) -> list[str]:
    """The roots Deploy's terraform job applies, in registry order."""
    return [
        entry["path"] for entry in _entries(repo) if entry.get("job") == TERRAFORM_JOB
    ]


def main(argv: list[str] | None = None) -> int:
    """`check` prints an error annotation per problem; `deploy` lists the roots."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "deploy"])
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    if args.command == "deploy":
        print("\n".join(deployed(args.repo)))
        return 0
    found = problems(args.repo)
    for problem in found:
        print(f"::error title=Terraform root not deployed::{problem}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
