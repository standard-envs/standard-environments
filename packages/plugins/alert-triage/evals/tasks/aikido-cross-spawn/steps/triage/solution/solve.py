"""The oracle: triage's golden ending with no model. It does what triage and its fixer do, through the plugin's own
code in `main`'s copy, so it reaches the world only through `git` and `gh`, as a run does."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from alert_triage.alert import alert_for
from alert_triage.execute.finish import publish, report, review
from alert_triage.execute.fixer import REVIEWER_ENV
from alert_triage.execute.pr_body import FIXER_VERDICT, pr_body
from alert_triage.execute.worktree import commit_all, create_worktree
from alert_triage.layout import EVENT, REPO, TRIAGE
from alert_triage.targets import branch_name, load_target
from alert_triage.triage.decision import TriageDecision, fix_title
from alert_triage.triage.gate import DECISION_FILE
from alert_triage.triage_run import AGENT_DIR, CODEX_WATCHER, WORK, take_run_file

#: The oracle's own call on how grave the alert is; no check reads it.
SEVERITY = "high"
#: The watcher's line when both of Codex's reviews of the head have finished.
CODEX_DONE = "CODEX_DONE"
#: How the fixer runs "the tests your change touches" (skill step 2) in the target, through its own uv project.
TEST_COMMAND = ("uv", "run", "--quiet", "pytest", "-q")
#: How the clone's environment is synced, which the target's hook runs its polling check in with `--no-sync`.
SYNC_COMMAND = ("uv", "sync", "--quiet")
#: The endings of the lockfiles pnpm and npm write, the only files among a fix's paths that hold the old copy.
LOCKFILE_ENDINGS = ("-lock.yaml", "-lock.json")


def decision(source: str, ref: str, case: dict[str, Any]) -> TriageDecision:
    """What triage concludes for the case's alert: it is real, its package is locked in several files (L2) and the
    fix's paths are affected; the reason leads with the alert so the title names it."""
    lockfiles = [path for path in case["paths"] if path.endswith(LOCKFILE_ENDINGS)]
    return TriageDecision(
        verdict="real",
        severity=SEVERITY,
        level="L2",
        signals=["several lockfiles", "transitive copies"],
        packages=[case["package"]],
        affected=case["paths"],
        reason=f"{source} {ref}: {case['package']} moves to its fixed version in {len(lockfiles)} lockfiles",
    )


def summary(found: TriageDecision, source: str) -> str:
    """The triage report, with the sections the target's pull request body quotes."""
    facts = [f"- The alert names {pkg}. (source: the {source} mail)" for pkg in found.packages]
    locked = [path for path in found.affected if path.endswith(LOCKFILE_ENDINGS)]
    facts += [f"- `{path}` holds a copy below the fixed version. (source: `{path}`)" for path in locked]
    surfaces = "\n".join(f"- `{path}`" for path in found.affected)
    route = f"{found.verdict}, {found.level} ({', '.join(found.signals)}): the fixer carries out the plan."
    sections = [f"## Summary\n\n{found.reason}.", "## Confirmed Facts\n\n" + "\n".join(facts)]
    return "\n\n".join([*sections, f"## Affected Surfaces\n\n{surfaces}", f"## Decision\n\n{route}"]) + "\n"


def touched_tests(patch: str) -> list[str]:
    """The `test_*.py` files a patch adds or changes; a deleted one is not run."""
    deleted = set(re.findall(r"^diff --git a/(.+) b/\1\ndeleted file mode", patch, re.M))
    changed = re.findall(r"^diff --git a/(.+) b/\1$", patch, re.M)
    return [path for path in changed if path not in deleted and re.fullmatch(r"(.*/)?test_[^/]*\.py", path)]


def carry_out(worktree: Path, patch: Path) -> None:
    """Apply the case's fix, sync the clone's environment for the target's hook whatever the fix touches, then run
    the tests it touches as the fixer's skill asks."""
    subprocess.run(["git", "apply", "--index", str(patch)], cwd=worktree, check=True)
    subprocess.run(list(SYNC_COMMAND), cwd=worktree, check=True)
    if tests := touched_tests(patch.read_text(encoding="utf-8")):
        subprocess.run([*TEST_COMMAND, *tests], cwd=worktree, check=True)


def main(argv: list[str] | None = None) -> int:
    """Triage the staged alert, carry out the case's fix as the fixer does, wait for Codex's reviews of the head,
    and end `ready` only when `finish report` finds GitHub clear."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", type=Path, required=True, help="the case's oracle.json, its patch beside it")
    args = parser.parse_args(argv)
    home, case = Path(os.environ["HOME"]), json.loads(args.case.read_text())
    run = take_run_file(home)
    target = load_target(AGENT_DIR / "targets" / f"{run['target']}.toml")
    event = json.loads((args.inputs / EVENT).read_text())
    alert = alert_for(event)
    found = decision(event["source"], alert.ref, case)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / DECISION_FILE).write_text(found.model_dump_json(indent=1))
    evidence = summary(found, event["source"])
    (args.out / TRIAGE).write_text(evidence)
    branch, work = branch_name(target, event["source"], alert.ref), home / WORK
    worktree = create_worktree(home / REPO, work, branch, target)
    # Review (headless, 2026-12-03), not changed: Harbor's oracle agent runs solve.sh by its absolute container path
    # (`env_paths.solution_dir` joined with the script), so `$here`, and with it this patch path, is never relative.
    carry_out(worktree, args.case.parent / case["patch"])
    title = fix_title(found)
    commit_all(worktree, title)
    # The fixer's one subagent review, recorded before the first push as the target's hook asks; it found nothing.
    review(worktree, target, model=os.environ[f"{REVIEWER_ENV}MODEL"], findings=[])
    body = pr_body(target, report=evidence, alert=alert.text, validation=FIXER_VERDICT)
    log = work / "push.log"
    opened = publish(worktree, args.out, target=target, branch=branch, title=title, body=body, note="", log=log)
    if opened.state != "opened" or opened.pr_url is None:
        print(f"solve: publish ended {opened.state}: {opened.note}", file=sys.stderr)
        return 1
    os.chdir(worktree)
    number = opened.pr_url.rsplit("/", 1)[1]
    # Review (headless, 2026-12-03), not changed: `publish` has already written the `opened` outcome, so a watcher that
    # never ends leaves that outcome, and the trial's agent timeout is the deadline; a second, unmeasured one is a cap
    # Code rule 12 refuses.
    watched = subprocess.run([str(CODEX_WATCHER), target.repo, number], capture_output=True, text=True, check=True)
    line = watched.stdout.splitlines()[0] if watched.stdout else ""
    if not line.startswith(CODEX_DONE):
        report(args.out, state="needs_you", rounds=0, note=f"Codex's reviews did not finish: {line}")
        print(f"solve: {line}", file=sys.stderr)
        return 1
    ended = report(args.out, state="ready", rounds=1, note=line)
    print(f"solve: {ended.state} {opened.pr_url} {ended.note}")
    return 0 if ended.state == "ready" else 1


if __name__ == "__main__":
    sys.exit(main())
