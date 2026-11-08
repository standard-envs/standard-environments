"""The end of an actor's work: commit its change on the bot's branch, run the target's gate, leave a patch.
Run as `python -m alert_triage.execute.finish` by the executor, and called by the fixer's run."""

import argparse
import os
import sys
from pathlib import Path

from pydantic import BaseModel

from ..evidence import Printer, emit, run_streamed
from ..layout import OUTCOME, PASSED_TO_CHILD, PATCH
from ..redact import redact
from ..targets import Target, load_target
from .worktree import commit_all, git, git_bytes

#: The branch's remote head before its first push, as git's pre-push hook reads it.
NEW_BRANCH = "0" * 40
TAIL_LINES = 20


class Outcome(BaseModel):
    """What an actor left: whether it changed anything, and how the target's gate answered."""

    changed: bool
    branch: str
    head: str | None = None
    note: str = ""
    gate_ran: bool = False
    gate_passed: bool | None = None
    gate_tail: str = ""


def run_gate(worktree: Path, head: str, branch: str, target: Target, log: Path) -> bool:
    """Run the target's pre-push hook on `head` as a new branch, with no credential in reach."""
    ref = f"refs/heads/{branch}"
    env = {name: os.environ[name] for name in PASSED_TO_CHILD if name in os.environ}
    code = run_streamed(
        ["sh", target.pre_push_hook, "origin"],
        cwd=worktree,
        env=env,
        input=f"{ref} {head} {ref} {NEW_BRANCH}\n",
        out_log=log,
        out=Printer("gate"),
    )
    return code == 0


def finish(repo: Path, out: Path, *, target: Target, branch: str, title: str, note: str, log: Path) -> Outcome:
    """Commit what changed in `repo`, write the patch and the outcome into `out`, and return the outcome."""
    base = git(repo, "merge-base", "HEAD", f"origin/{target.default_branch}")
    git(repo, "checkout", "-q", "-B", branch)
    head = commit_all(repo, title, target)
    out.mkdir(parents=True, exist_ok=True)
    if head is None:
        outcome = Outcome(changed=False, branch=branch, note=redact(note))
    else:
        (out / PATCH).write_bytes(git_bytes(repo, "diff", "--binary", base, head))
        outcome = Outcome(changed=True, branch=branch, head=head, note=redact(note))
        if target.pre_push_hook:
            log.parent.mkdir(parents=True, exist_ok=True)
            passed = run_gate(repo, head, branch, target, log)
            tail = "\n".join(log.read_text(errors="replace").splitlines()[-TAIL_LINES:])
            outcome = outcome.model_copy(update={"gate_ran": True, "gate_passed": passed, "gate_tail": tail})
    (out / OUTCOME).write_text(outcome.model_dump_json(indent=1))
    return outcome


def main(argv: list[str] | None = None) -> int:
    """The executor's command: finish its work in `--repo` and report into `--out`."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--target", required=True, help="the target row's name under targets/")
    parser.add_argument("--branch", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--note", default="")
    args = parser.parse_args(argv)
    row = Path(__file__).resolve().parents[2] / "targets" / f"{args.target}.toml"
    log = args.out.parent / ".alert-triage" / "gate.log"
    outcome = finish(
        args.repo, args.out, target=load_target(row), branch=args.branch, title=args.title, note=args.note, log=log
    )
    emit("finish", outcome.model_dump_json())
    return 0


if __name__ == "__main__":
    sys.exit(main())
