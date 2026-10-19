"""A new case's two-commit repository, built from general-environments' own history.

A published case is rebuilt from its committed archive (generate.build_repo), so this runs only
for a case folder that has no task yet. Ported from code_review_private's targets/snapshot.py:
the same exclude globs, the same rules file and the same fixed git identity and date.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from review_core.aggregator.gates import export_commit

HERE = Path(__file__).resolve().parent
EXCLUDE = HERE / "exclude.txt"
RULES = HERE / "project-rules.md"
# The compliance skill's designated criteria file; CLAUDE.md or AGENTS.md would also be auto-loaded
# by one harness into every reviewer, so harnesses would see different context.
RULES_NAME = "CODING_STANDARDS.md"
FIXED_DATE = "2000-01-01T00:00:00+0000"
COMMIT_ID = re.compile(r"^[0-9a-f]{40}$")
# Applied to every git command here: no hooks, no helper programs, no line-ending rewriting.
GIT_OPTIONS = (
    "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
    "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false",
    "-c", "core.protectHFS=true", "-c", "core.protectNTFS=true",
)  # fmt: skip


def git_env() -> dict[str, str]:
    """The caller's environment without any GIT_ variable, and with no user or system config."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _git(cwd: Path, *args: str) -> bytes:
    """Run git in cwd with no user or system configuration, a fixed identity and fixed dates."""
    who = {"NAME": "Snapshot", "EMAIL": "snapshot@example.invalid", "DATE": FIXED_DATE}
    roles = ("AUTHOR", "COMMITTER")
    env = git_env() | {f"GIT_{role}_{k}": v for role in roles for k, v in who.items()}
    cmd = ["git", "-C", str(cwd), *GIT_OPTIONS, *args]
    return subprocess.run(cmd, env=env, check=True, capture_output=True).stdout


def glob_to_regex(glob: str) -> re.Pattern[str]:
    """Compile a path glob: `*` stays inside a directory, `**` crosses directories; a glob
    without a slash matches that name at any depth, as in a gitignore file."""
    parts, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            parts.append(".*")
            i += 2
        elif glob[i] in "*?":
            parts.append("[^/]*" if glob[i] == "*" else "[^/]")
            i += 1
        else:
            parts.append(re.escape(glob[i]))
            i += 1
    prefix = "(?:.*/)?" if "/" not in glob else ""
    return re.compile(f"^{prefix}{''.join(parts)}$")


def load_exclude(path: Path = EXCLUDE) -> list[re.Pattern[str]]:
    """exclude.txt: one glob per line, blank lines and `#` comments skipped."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [glob_to_regex(s) for s in (line.strip() for line in lines) if s and s[0] != "#"]


def _have(source: Path, commit: str) -> bool:
    """True when the clone holds the commit."""
    done = subprocess.run(["git", "-C", str(source), "cat-file", "-e", f"{commit}^{{commit}}"],
                          env=git_env(), capture_output=True)  # fmt: skip
    return done.returncode == 0


def build_case_repo(case: dict, dest: Path, source: Path) -> None:
    """Commit the case's base tree, then its head tree, into a new repository at dest; a head only
    on GitHub's `pull/<n>/head` ref (a squash-merged PR) is fetched from origin first."""
    for which in ("base", "head"):
        if not COMMIT_ID.match(case[which]):
            raise ValueError(f"{case['slug']}: {which} must be a full commit id")
    if not _have(source, case["head"]):
        _git(source, "fetch", "-q", "origin", f"pull/{case['pr']}/head")
    patterns = load_exclude()
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError(f"destination is not empty: {dest}")
    dest.mkdir(parents=True, exist_ok=True)
    _git(dest, "init", "-q", "--template=", "-b", "main")
    store = f"--git-dir={(dest / '.git').resolve()}"
    with tempfile.TemporaryDirectory(dir=dest.parent) as scratch:
        for which in ("base", "head"):
            tree = Path(scratch) / which
            export_commit(source, case[which], tree,
                          skip=lambda rel: any(p.match(rel) for p in patterns))  # fmt: skip
            shutil.copyfile(RULES, tree / RULES_NAME)
            _git(dest, store, f"--work-tree={tree.resolve()}", "add", "-A")
            _git(dest, store, "commit", "-q", "--allow-empty", "-m", which)
    _git(dest, "reset", "-q", "--hard", "HEAD")
