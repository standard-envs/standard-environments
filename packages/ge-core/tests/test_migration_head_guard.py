import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/migrate-database.yml"
SCRIPT = "infra/main-vm/require-migration-head.sh"
REPO = "repos/davidbzyk/general-environments"
TESTED = "a" * 40
MAIN = "b" * 40
GUARDS = (
    "Require main's migrations and successful CI before setup",
    "Require main's migrations and successful CI before authentication",
)

# Serves `gh api <url> [--jq f]` from $FAKE_API/<url with every non-word run as _>.json.
FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
url="" jq_filter="."
while (($#)); do
  case "$1" in
    api) ;;
    --jq) jq_filter="$2"; shift ;;
    --method|-f) shift ;;
    *) url="$1" ;;
  esac
  shift
done
file="$FAKE_API/$(printf '%s' "$url" | sed -E 's/[^A-Za-z0-9]+/_/g').json"
[[ -f "$file" ]] || { echo "gh: HTTP 404 $url" >&2; exit 1; }
jq -r "$jq_filter" "$file"
"""


def _key(url: str) -> str:
    """The fake's file name for a URL, as FAKE_GH derives it."""
    return re.sub(r"[^A-Za-z0-9]+", "_", url)


def _github(
    tmp_path: Path,
    *,
    status: str = "ahead",
    migrations: tuple[str, str] = ("tree1", "tree1"),
    publication: tuple[str, str] = ("pub1", "pub1"),
    ci: str = "success",
    readable: bool = True,
) -> Path:
    """GitHub as a delayed run sees it: main at MAIN, the run's TESTED behind it."""
    api = tmp_path / "api"
    api.mkdir()
    bodies: dict[str, object] = {
        f"{REPO}/git/ref/heads/main": {"object": {"sha": MAIN}},
        f"{REPO}/compare/{TESTED}...{MAIN}": {"status": status},
        f"{REPO}/actions/workflows/ci.yml/runs": {
            "workflow_runs": [
                {
                    "run_started_at": "2026-10-19T15:35:00Z",
                    "head_sha": sha,
                    "head_branch": "main",
                    "event": "push",
                    "status": "completed",
                    "conclusion": ci,
                }
                for sha in (TESTED, MAIN)
            ]
        },
    }
    for sha, tree, pub in zip((TESTED, MAIN), migrations, publication, strict=True):
        if sha == MAIN and not readable:
            continue
        bodies[f"{REPO}/contents/services/api/migrations?ref={sha}"] = [
            {"name": "versions", "sha": tree}
        ]
        bodies[f"{REPO}/contents/services/zero?ref={sha}"] = [
            {"name": "publication.json", "sha": pub}
        ]
    for url, body in bodies.items():
        (api / f"{_key(url)}.json").write_text(json.dumps(body))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    return tmp_path


def _guard(
    github: Path, name: str, sha: str = TESTED
) -> subprocess.CompletedProcess[str]:
    """Run the named Migrate step's script as Actions would, from the checkout."""
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["migrate"][
        "steps"
    ]
    (step,) = [s for s in steps if s.get("name") == name]
    # A checkout of a commit that predates the script, with the guard beside it.
    workspace = github / "workspace"
    guard = workspace / ".migration-guard" / SCRIPT
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.symlink_to(ROOT / SCRIPT)
    helper = workspace / ".migration-guard" / "scripts" / "retry_network.sh"
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.symlink_to(ROOT / "scripts" / "retry_network.sh")
    return subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=workspace,
        env={
            **os.environ,
            "PATH": f"{github / 'bin'}:{os.environ['PATH']}",
            "FAKE_API": str(github / "api"),
            "GITHUB_REPOSITORY": "davidbzyk/general-environments",
            "GITHUB_WORKSPACE": str(workspace),
            "MIGRATION_SHA": sha,
        },
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("name", GUARDS)
def test_a_delayed_run_migrates_when_main_moved_without_a_migration(
    tmp_path: Path, name: str
) -> None:
    # 2026-10-19: GitHub queued Migrate 15-30 minutes while #1083-#1085 merged, so
    # every run for #1080's migration found main moved and refused.
    assert _guard(_github(tmp_path), name).returncode == 0


@pytest.mark.parametrize("name", GUARDS)
def test_main_itself_migrates(tmp_path: Path, name: str) -> None:
    assert _guard(_github(tmp_path), name, sha=MAIN).returncode == 0


@pytest.mark.parametrize(
    "github",
    [
        {"migrations": ("tree1", "tree2")},
        {"publication": ("pub1", "pub2")},
        {"status": "diverged"},
        {"status": "behind"},
        {"ci": "failure"},
        {"readable": False},
    ],
    ids=[
        "newer-migration",
        "newer-publication",
        "not-on-main",
        "ahead-of-main",
        "ci-failed",
        "main-unreadable",
    ],
)
@pytest.mark.parametrize("name", GUARDS)
def test_a_run_is_refused_unless_it_holds_mains_migrations(
    tmp_path: Path, github: dict[str, object], name: str
) -> None:
    assert _guard(_github(tmp_path, **github), name).returncode != 0  # type: ignore[arg-type]


def test_paired_hosted_guard_checks_hosted_main_and_migrations_without_ci_query(
    tmp_path: Path,
) -> None:
    """Hosted parity checks behind-main and migrations/features without private CI."""
    hosted_repo = "repos/standard-envs/standard-environments-cloud"
    hosted_sha = "c" * 40
    hosted_main = "d" * 40
    github = _github(tmp_path)
    api = github / "api"

    def write_hosted(
        *,
        status: str = "ahead",
        versions: tuple[str, str] = ("hv1", "hv1"),
        features: tuple[str, str] = ("hf1", "hf1"),
        hosted_web: tuple[str, str] = ("hw1", "hw1"),
    ) -> None:
        """Write hosted repo API fixtures into the fake gh API directory."""
        bodies: dict[str, object] = {
            f"{hosted_repo}/git/ref/heads/main": {"object": {"sha": hosted_main}},
            f"{hosted_repo}/compare/{hosted_sha}...{hosted_main}": {"status": status},
        }
        for sha, ver, feat, web in zip(
            (hosted_sha, hosted_main), versions, features, hosted_web, strict=True
        ):
            bodies[f"{hosted_repo}/contents/migrations?ref={sha}"] = [
                {"name": "versions", "sha": ver}
            ]
            bodies[f"{hosted_repo}/contents/ge_hosted?ref={sha}"] = [
                {"name": "features.toml", "sha": feat}
            ]
            bodies[f"{hosted_repo}/contents?ref={sha}"] = [
                {"name": "hosted_web", "sha": web}
            ]
        for url, body in bodies.items():
            (api / f"{_key(url)}.json").write_text(json.dumps(body))

    def run_paired() -> subprocess.CompletedProcess[str]:
        """Run the guard with paired hosted env vars."""
        workspace = github / "workspace"
        guard = workspace / ".migration-guard" / SCRIPT
        guard.parent.mkdir(parents=True, exist_ok=True)
        if not guard.exists():
            guard.symlink_to(ROOT / SCRIPT)
        helper = workspace / ".migration-guard" / "scripts" / "retry_network.sh"
        helper.parent.mkdir(parents=True, exist_ok=True)
        if not helper.exists():
            helper.symlink_to(ROOT / "scripts" / "retry_network.sh")
        return subprocess.run(
            ["bash", str(guard)],
            cwd=workspace,
            env={
                **os.environ,
                "PATH": f"{github / 'bin'}:{os.environ['PATH']}",
                "FAKE_API": str(api),
                "GITHUB_REPOSITORY": "davidbzyk/general-environments",
                "GITHUB_WORKSPACE": str(workspace),
                "MIGRATION_SHA": TESTED,
                "HOSTED_MIGRATION_SHA": hosted_sha,
                "HOSTED_REPOSITORY": "standard-envs/standard-environments-cloud",
                "HOSTED_GH_TOKEN": "tok-hosted",
            },
            capture_output=True,
            text=True,
        )

    write_hosted()
    assert run_paired().returncode == 0
    write_hosted(versions=("hv1", "hv2"))
    assert run_paired().returncode != 0
    write_hosted(features=("hf1", "hf2"))
    assert run_paired().returncode != 0
    write_hosted(hosted_web=("hw1", "hw2"))
    assert run_paired().returncode != 0
    write_hosted(status="diverged")
    assert run_paired().returncode != 0
