#!/usr/bin/env python3
"""Test a PR on the branch it merges into, once, just before the merge.
Exit 0 passed, 1 failed or conflicted, 2 a command failed, 3 the base moved since."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import tempfile
import tomllib
from pathlib import Path

# Run as a script the sibling is importable; as `scripts.merge_check` it is not.
try:
    import run_touched_tests as gate
except ModuleNotFoundError:
    from scripts import run_touched_tests as gate

#: How every check below starts Python in the merged tree.
PYTHON: tuple[str, ...] = ("uv", "run", "python")
#: The control-plane image build imports its entry points; that import line is the list.
DOCKERFILE = "images/control-plane/Dockerfile"
IMPORT_SMOKE = re.compile(r'python -c "import ([\w., ]+);')
#: The author of the throwaway merge commit, which never leaves this checkout.
AUTHOR = ("-c", "user.name=merge-check", "-c", "user.email=merge-check@localhost")
#: The hook's refusal of new polling, run from this checkout as the hook runs its own.
POLLING_POLICY = Path(__file__).with_name("polling_policy.py")
GATE_RUNNER = """\
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

scripts = (Path.cwd() / "scripts").resolve()
sys.path.insert(0, str(scripts))
request = json.loads(Path(sys.argv[1]).read_text())
launcher = Path(request["launcher_scripts"])
os.environ["TMPDIR"] = request["gate_tmpdir"]
tempfile.tempdir = request["gate_tmpdir"]
spec = importlib.util.spec_from_file_location(
    "run_touched_tests", scripts / "run_touched_tests.py"
)
if spec is None or spec.loader is None:
    raise ImportError("merged gate is unavailable")
gate = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = gate
spec.loader.exec_module(gate)

def check_sources():
    '''Refuse modules loaded from the launching checkout's scripts directory.'''
    for name, module in tuple(sys.modules.items()):
        source = getattr(module, "__file__", None)
        if source and Path(source).resolve().is_relative_to(launcher):
            raise ImportError(f"gate dependency {name} came from the launcher")

try:
    check_sources()
    changes = tuple(c for c in gate._diff_changes(request["base"], request["head"])
                    if c[0].startswith("R"))
except subprocess.CalledProcessError as error:
    print(f"merge-check: {shlex.join(error.cmd)} exited {error.returncode}")
    print(error.stderr or "", flush=True)
    raise SystemExit(2)
except OSError as error:
    print(f"merge-check: {error}", flush=True)
    raise SystemExit(2)
try:
    # Review finding shown invalid: the merger reviews gate changes in the diff;
    # the merged gate tests those changes as they will run after the merge.
    gate.execute_gate(request["paths"], changes=changes, base=request["base"])
    check_sources()
except ValueError as error:
    print(f"merge-check: {error}", flush=True)
    raise SystemExit(1)
except subprocess.CalledProcessError:
    raise SystemExit(1)
except OSError as error:
    print(f"merge-check: {error}", flush=True)
    raise SystemExit(2)
"""


def _git(*args: str) -> str:
    """Run git in the current checkout and return its stripped output."""
    done = subprocess.run(["git", *args], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _fetch_ref(remote: str, ref: str) -> str:
    """Resolve and fetch one exact ref without sharing a fetch-result file."""
    command = ["git", "ls-remote", "--exit-code", remote, ref]
    lines = _git(*command[1:]).splitlines()
    fields = lines[0].split("\t") if len(lines) == 1 else []
    if (
        len(fields) != 2
        or fields[1] != ref
        or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", fields[0])
    ):
        raise subprocess.CalledProcessError(
            1, command, stderr=f"invalid remote ref response for {ref}"
        )
    sha = fields[0]
    _git("fetch", "-q", "--no-tags", "--no-write-fetch-head", remote, sha)
    return sha


def _tip(remote: str, branch: str) -> str:
    """Fetch *remote*'s exact branch and return the advertised commit."""
    return _fetch_ref(remote, f"refs/heads/{branch}")


def _base_branch(pr: int) -> str:
    """Ask GitHub which branch PR *pr* merges into, refusing a PR from a fork, whose
    code no collaborator pushed here."""
    view = ["gh", "pr", "view", str(pr), "--json", "baseRefName,isCrossRepository"]
    found = json.loads(
        subprocess.run(view, check=True, capture_output=True, text=True).stdout
    )
    if found["isCrossRepository"]:
        raise SystemExit(f"merge-check: PR {pr} is from a fork; its code is not run")
    return str(found["baseRefName"])


def _report(stage: str, done: subprocess.CompletedProcess[str]) -> int:
    """Print a failed stage's output under its name and return the failure code."""
    print(f"merge-check: {stage} failed", flush=True)
    print(done.stdout + done.stderr, flush=True)
    return 1


def _tier_one() -> int:
    """Import the image's entry points, then collect each test suite on its own."""
    # Review finding shown invalid: this runs PR code unsandboxed, but a fork PR
    # is refused (`_base_branch`), so only a branch a collaborator pushed here runs, as
    # when checking it out to run its tests; the merge this guards deploys that code to
    # production, so a PR not trusted to run here is not one to merge.
    # Review finding shown invalid: this imports from source, not the image's
    # wheels, but each wheel packs its whole `src/<package>` (ge-core adds one catalog
    # file), so the same modules load; packaging is built and checked by Build images.
    found = IMPORT_SMOKE.search(Path(DOCKERFILE).read_text())
    if found is None:
        raise SystemExit(f"merge-check: no import line in {DOCKERFILE}")
    done = subprocess.run(
        [*PYTHON, "-c", f"import {found.group(1)}"], capture_output=True, text=True
    )
    if done.returncode:
        return _report("import", done)
    # Review finding: collection needs no database or `GE_` setting; replaying the
    # original case without `GE_` variables or `.env` collected every suite.
    pytest = tomllib.loads(Path("pyproject.toml").read_text())["tool"]["pytest"]
    # One run per suite: api and worker both hold `test_human_reviews.py`, and one run
    # collecting both fails.
    for suite in pytest["ini_options"]["testpaths"]:
        if not Path(suite).is_dir():
            print(f"merge-check: configured testpath {suite!r} is not a directory")
            return 1
        done = subprocess.run(
            [*PYTHON, "-m", "pytest", "-c", "pyproject.toml", "--collect-only", "-q"]
            + ["-p", "no:cacheprovider", suite],
            capture_output=True,
            text=True,
        )
        # 5 is pytest's "collected nothing", which is not a broken import.
        if done.returncode not in (0, 5):
            return _report("collect", done)
    return 0


def check(pr: int, remote: str) -> int:
    """Build PR *pr*'s squash result on the *remote* branch it merges into and run both
    tiers on it."""
    # The subprocess gets the caller's environment bound to the merge tree's `.venv`;
    # its runner then sets TMPDIR to the gate scratch before running merged code.
    caller_env = os.environ.copy()
    launcher_scripts = Path(__file__).resolve().parent
    branch = _base_branch(pr)
    head = _fetch_ref(remote, f"refs/pull/{pr}/head")
    tip = _tip(remote, branch)
    merge = f"gh pr merge {pr} --squash --match-head-commit {head}"
    # A head holding the tip already is checked too: `--no-verify` pushes skip the gate.
    merged = subprocess.run(
        ["git", "merge-tree", "--write-tree", tip, head], capture_output=True, text=True
    )
    if merged.returncode == 1:
        print(f"merge-check: PR {pr} has a conflict with {branch} {tip}; rebase it")
        print(merged.stdout, flush=True)
        return 1
    merged.check_returncode()
    tree = merged.stdout.split()[0]
    commit = _git(*AUTHOR, "commit-tree", tree, "-p", tip, "-m", f"check of {pr}")
    # What the merge changes on the branch, renamed edits and deletions included, read
    # NUL-separated since git quotes a non-ASCII name otherwise.
    names = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--no-renames", tip, commit],
        check=True,
        capture_output=True,
    ).stdout
    paths = [os.fsdecode(path) for path in names.split(b"\0") if path]
    done = subprocess.run(
        [*PYTHON, str(POLLING_POLICY), "--check-diff", tip, commit],
        capture_output=True,
        text=True,
    )
    if done.returncode:
        return _report("polling policy", done)
    # Review finding shown invalid: these helpers are private, but the scripts ship
    # together; test_merge_check exercises the merged gate's _diff_changes and the
    # launcher worktree helpers for real when run_touched_tests.py changes.
    # Recorded before entering the pushed tree: deriving it later names that tree.
    gate_tmpdir = gate.make_gate_temp_dir()
    with (
        gate._pushed_tree(commit) as worktree,
        gate._working_directory(worktree),
        gate.project_environment(worktree) as bound,
    ):
        if code := _tier_one():
            return code
        # The gate runner records this child and its group, so a stopped check leaves
        # the tree it is testing until the merged gate and its recipes end.
        request = Path(
            tempfile.mkstemp(prefix="merge-check-request-", dir=gate_tmpdir)[1]
        )
        request.write_text(
            json.dumps(
                {
                    "paths": paths,
                    "base": tip,
                    "head": commit,
                    "launcher_scripts": str(launcher_scripts),
                    "gate_tmpdir": gate_tmpdir,
                }
            )
        )
        try:
            gate.run(
                [*PYTHON, "-c", GATE_RUNNER, str(request)],
                # The merged gate keeps its folders under the root this check recorded,
                # so a later gate's cleanup finds them.
                env={**caller_env, **bound, gate.GATE_ROOT_ENV: gate_tmpdir},
            )
        except subprocess.CalledProcessError as failed:
            if failed.returncode == 2:
                return 2
            print("merge-check: the gate failed on the merge result", flush=True)
            return 1
        finally:
            request.unlink(missing_ok=True)
    # `--match-head-commit` pins the head only, so a retarget meanwhile also exits 3.
    if (target := _base_branch(pr)) != branch:
        print(f"merge-check: PR {pr} now merges into {target}, not {branch}; rerun")
        return 3
    # Read the branch once more, never in a loop: a merge that landed meanwhile exits 3.
    if (now := _tip(remote, branch)) != tip:
        print(
            f"merge-check: {branch} moved from {tip} to {now} during the check; rerun"
        )
        return 3
    print(f"merge-check: PR {pr} head {head} passes on {branch} {tip}; run: {merge}")
    return 0


def main() -> int:
    """`merge_check.py PR [--remote NAME]`, run from a checkout of this repository."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int)
    parser.add_argument("--remote", default="origin")
    args = parser.parse_args()
    try:
        return check(args.pr, args.remote)
    except subprocess.CalledProcessError as error:
        print(f"merge-check: {shlex.join(error.cmd)} exited {error.returncode}")
        print(error.stderr or "", flush=True)
        return 2
    except OSError as error:  # a command that could not start, such as a missing gh
        print(f"merge-check: {error}", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
