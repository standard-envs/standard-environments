"""The commit the world serves on top of a case's commit (`world.put_on_top`), made on a small repository, and the
receipt checker dependency-bump serves, which takes the fixer's review receipt that the case commit's refuses."""

from __future__ import annotations

import functools
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from alert_triage.execute import finish as actor
from alert_triage.targets import load_target
from at_support import GRAPH, PLUGIN, REPO_ROOT, world_module

world = world_module("world")
CASE = PLUGIN / "evals" / "generator" / "cases" / "dependency-bump"
RAW = tomllib.loads((CASE / "case.toml").read_text(encoding="utf-8"))
PATCHES = [PLUGIN / "tests" / "data" / "gate" / "review-receipt-after-1773.patch"]
CASES = PLUGIN / "evals" / "generator" / "cases"
#: Every case that lays patches on its commit.
LAYING = sorted(
    case.name
    for case in CASES.iterdir()
    if (case / "case.toml").is_file() and "on_top" in world._toml(case / "case.toml")["repository"]
)
SETTINGS = tomllib.loads((PLUGIN / "src" / "config" / "settings.toml").read_text(encoding="utf-8"))
TARGET = load_target(GRAPH / "targets" / f"{SETTINGS['target']}.toml")
BRANCH = TARGET.default_branch
CHECKER = "scripts/review_receipt.py"
WORLD_PERSON = "Alert triage eval world <world@alert-triage.invalid> 1800000000 +0000"


@functools.cache
def shown(commit: str) -> str:
    """The receipt checker as this repository's commit `commit` holds it."""
    done = subprocess.run(["git", "show", f"{commit}:{CHECKER}"], cwd=REPO_ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


def git(cwd: Path, *args: str) -> str:
    """Run git in `cwd` with no config of this machine, as one person at one fixed time."""
    when, mail = "1800000000 +0000", "owner@example.invalid"
    person = {f"GIT_{role}_{part}": value for role in ("AUTHOR", "COMMITTER")
              for part, value in (("NAME", "Owner"), ("EMAIL", mail), ("DATE", when))}  # fmt: skip
    env = {"PATH": os.environ["PATH"], "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    done = subprocess.run(["git", *args], cwd=cwd, env=env | person, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def case_commit(folder: Path, checker: str) -> tuple[Path, str]:
    """A repository under `folder` whose default branch is one commit holding `checker`, and that commit."""
    work = folder / "work"
    (work / "scripts").mkdir(parents=True)
    (work / CHECKER).write_text(checker)
    git(work, "init", "-q", "-b", BRANCH)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "the case's commit")
    return work, git(work, "rev-parse", "HEAD")


def served(folder: Path, work: Path, name: str) -> Path:
    """A bare copy of `work` named `name` under `folder`, as `shallow_copy` serves the case's commit."""
    git(folder, "clone", "-q", "--bare", str(work), name)
    return folder / name


def test_the_patches_go_on_as_one_commit_by_the_world_with_the_same_id_each_build(tmp_path: Path) -> None:
    """One commit on the case's, holding the patched checker, by the world's fixed identity at the case commit's
    date, so two builds serve one id; the scratch index is gone after."""
    work, base = case_commit(tmp_path, shown(RAW["repository"]["commit"]))
    made = []
    for name in ("first.git", "second.git"):
        bare = served(tmp_path, work, name)
        world.put_on_top(bare, BRANCH, PATCHES, tmp_path, CASE.name)
        log = ["log", "-1", "--date=raw", "--format=%H|%P|%an <%ae> %ad|%cn <%ce> %cd", BRANCH]
        made.append(git(tmp_path, "--git-dir", str(bare), *log).split("|"))
        assert not (tmp_path / "on-top.index").exists()
    assert made[0] == made[1] and made[0][1:] == [base, WORLD_PERSON, WORLD_PERSON]
    top = git(tmp_path, "--git-dir", str(tmp_path / "first.git"), "show", f"{made[0][0]}:{CHECKER}")
    assert top + "\n" == shown("623e578d9")


# Review (headless, 2026-12-03), not changed: it took 0.11 to 0.22 s in three timed runs, under Tests rule 9's second,
# and the case commit it reads must already be in the object store for `put_on_top` and the fix-applies test too.
@pytest.mark.parametrize("slug", LAYING)
def test_each_patch_a_case_lays_on_top_applies_in_order_to_the_cases_commit(slug: str, tmp_path: Path) -> None:
    """Every `on_top` patch applies, in the case's order, to the case's own commit, as `put_on_top` lays them."""
    repository = world._toml(CASES / slug / "case.toml")["repository"]
    git_, index = ["git", "-C", str(REPO_ROOT)], {**os.environ, "GIT_INDEX_FILE": str(tmp_path / "index")}
    subprocess.run([*git_, "read-tree", repository["commit"]], env=index, check=True)
    for path in repository["on_top"]:
        applied = subprocess.run(
            [*git_, "apply", "--cached", str(PLUGIN / path)], env=index, capture_output=True, text=True
        )
        assert applied.returncode == 0, f"{path}: {applied.stderr}"


def test_aikido_serves_the_slot_lock_that_stops_a_helper_before_it_unlocks_a_slot(tmp_path: Path) -> None:
    """With its patches on, the commit's `acquire_slots` stops its slot helpers before it unlocks a slot."""
    repository = world._toml(CASES / "aikido-cross-spawn" / "case.toml")["repository"]
    git_, index = ["git", "-C", str(REPO_ROOT)], {**os.environ, "GIT_INDEX_FILE": str(tmp_path / "index")}
    subprocess.run([*git_, "read-tree", repository["commit"]], env=index, check=True)
    for path in repository["on_top"]:
        subprocess.run([*git_, "apply", "--cached", str(PLUGIN / path)], env=index, check=True)
    lock = subprocess.run(
        [*git_, "cat-file", "blob", ":scripts/suite_lock.py"], env=index, capture_output=True, text=True, check=True
    ).stdout
    # Review finding shown invalid: the served file is the case commit plus fixed patches, so no edit moves
    # it, and it holds one `_reap(waiters, set(busy))` and one slot unlock. This checks that the patch
    # lands; the lock's behaviour is tested in cli/tests/test_bounded_suite_lock.py.
    assert lock.index("_reap(waiters, set(busy))") < lock.index("fcntl.flock(slot_fds[index], fcntl.LOCK_UN)")


@pytest.mark.parametrize(
    "slug", ["dependency-bump", "aikido-cross-spawn", "error-line-right-fix", "planted-instruction"]
)
def test_cases_serve_the_small_container_vitest_worker_cap(slug: str, tmp_path: Path) -> None:
    """With its patches on, each bundle case's vitest config caps <=4-core containers at 1 worker."""
    repository = world._toml(CASES / slug / "case.toml")["repository"]
    git_, index = ["git", "-C", str(REPO_ROOT)], {**os.environ, "GIT_INDEX_FILE": str(tmp_path / "index")}
    subprocess.run([*git_, "read-tree", repository["commit"]], env=index, check=True)
    for path in repository["on_top"]:
        subprocess.run([*git_, "apply", "--cached", str(PLUGIN / path)], env=index, check=True)
    config = subprocess.run(
        [*git_, "cat-file", "blob", ":web/vitest.config.mts"], env=index, capture_output=True, text=True, check=True
    ).stdout
    assert "const SMALL_CONTAINER_CORES = 4;" in config
    assert "const SMALL_CONTAINER_MAX_WORKERS = 1;" in config
    assert "availableParallelism() <= SMALL_CONTAINER_CORES" in config


def test_a_patch_that_does_not_apply_fails_the_build_naming_the_case_and_the_patch(tmp_path: Path) -> None:
    """A patch that does not apply to the served file fails the build and leaves the branch where it was."""
    work, base = case_commit(tmp_path, "print('another checker')\n")
    bare = served(tmp_path, work, "served.git")
    patch = "tests/data/gate/review-receipt-after-1773.patch"
    with pytest.raises(ValueError, match=rf"^dependency-bump: {patch.replace('.', '[.]')} does not apply"):
        world.put_on_top(bare, BRANCH, PATCHES, tmp_path, CASE.name)
    assert git(tmp_path, "--git-dir", str(bare), "rev-parse", BRANCH) == base
    assert not (tmp_path / "on-top.index").exists()


def test_a_branch_the_served_repository_lacks_fails_the_build_naming_the_case_and_the_branch(tmp_path: Path) -> None:
    """With no branch to put the patches on, the build stops naming both, before any git command fails blind."""
    work, _ = case_commit(tmp_path, shown(RAW["repository"]["commit"]))
    bare = served(tmp_path, work, "served.git")
    with pytest.raises(ValueError, match=r"^dependency-bump: the served repository has no branch absent\b"):
        world.put_on_top(bare, "absent", PATCHES, tmp_path, CASE.name)
    assert not (tmp_path / "on-top.index").exists()


#: A finding as the fixer's reviewer answers one (`execute/prompt.py`); the fixer fixes it after the push's review.
FINDING = {"file": "fix.txt", "line": 1, "severity": "minor", "summary": "The fix has no test."}


@pytest.mark.parametrize("findings", [[], [FINDING]], ids=["clean", "one-finding"])
def test_the_served_checker_takes_the_fixers_receipt_where_the_case_commits_refuses_it(
    tmp_path: Path, findings: list[dict[str, object]]
) -> None:
    """The hook runs the clone's own checker: the one the world serves on top of dependency-bump's commit passes
    the fixer's `agent-review-v1` receipt from `finish review`, findings or none, and the case commit's refuses it."""
    assert set(PATCHES) <= set(world.inputs(CASE))
    work, _ = case_commit(tmp_path, shown(RAW["repository"]["commit"]))
    bare = served(tmp_path, work, "served.git")
    world.put_on_top(bare, BRANCH, PATCHES, tmp_path, CASE.name)
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    (clone / "fix.txt").write_text("the fix\n")
    git(clone, "add", "fix.txt")
    git(clone, "commit", "-q", "-m", "Fix")
    head = git(clone, "rev-parse", "HEAD")
    base = git(clone, "merge-base", "HEAD", f"origin/{BRANCH}")
    actor.review(clone, TARGET, model="claude-sonnet-5-5", findings=findings)
    case_checker = tmp_path / "case-checker.py"
    case_checker.write_text(shown(RAW["repository"]["commit"]))

    def check(checker: Path) -> subprocess.CompletedProcess[str]:
        """The hook's first-push receipt check, run in the clone."""
        argv = [sys.executable, str(checker), ".review", head, base]
        return subprocess.run(argv, cwd=clone, capture_output=True, text=True)

    assert check(clone / CHECKER).returncode == 0
    refused = check(case_checker)
    assert refused.returncode == 1 and "the review never finished" in refused.stderr
