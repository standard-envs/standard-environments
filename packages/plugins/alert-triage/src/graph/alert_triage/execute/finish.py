"""The end of an actor's work: publish its change as a pull request, then report how its review rounds
ended. Run as `python -m alert_triage.execute.finish publish|report` by the executor; the fixer calls both."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from ..evidence import Printer, emit, run_streamed
from ..layout import OUTCOME, PASSED_TO_CHILD
from ..redact import redact
from ..targets import Target, load_target
from ..triage.gate import ERROR_GROUPS_FILE
from .worktree import commit_all, git, start_branch

TAIL_LINES = 20
#: What a run without the card's GitHub sign-in reports when it has a change to push.
NO_SIGN_IN = "there is no GitHub sign-in: press Sign in to GitHub on the Alert triage card"


class Outcome(BaseModel):
    """How an actor's work ended: its branch and pull request, the review rounds it ran, the final state."""

    state: Literal["opened", "ready", "needs_you", "no_change"]
    branch: str = ""
    pr_url: str | None = None
    rounds: int = 0
    note: str = ""
    #: The branch and PR went up; only the marker update failed, so `report` refuses ready.
    marker_failed: bool = False
    #: A ready claim was rewritten because GitHub was not clear; a later ready rechecks it.
    ready_blocked: bool = False


def _child_env() -> dict[str, str]:
    """The short list of variables git and `gh` get: HOME carries the `gh` login and git identity."""
    return {name: os.environ[name] for name in PASSED_TO_CHILD if name in os.environ}


def _write(out: Path, outcome: Outcome) -> Outcome:
    """Write `outcome` into the report folder `out` and return it; one naming no pull request keeps the one an
    earlier publish opened, so a failed review-round republish still links it."""
    out.mkdir(parents=True, exist_ok=True)
    path = out / OUTCOME
    if outcome.pr_url is None and path.exists():
        outcome = outcome.model_copy(update={"pr_url": Outcome.model_validate_json(path.read_text()).pr_url})
    path.write_text(outcome.model_dump_json(indent=1))
    return outcome


def _tail(log: Path, what: str) -> str:
    """`what`, then the log's last lines, masked: what the actor reads to fix it and publish again."""
    tail = "\n".join(log.read_text(errors="replace").splitlines()[-TAIL_LINES:])
    return redact(f"{what}:\n{tail}")


def _gh(repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run one `gh` command in `repo` with the role's login."""
    return subprocess.run(["gh", *args], cwd=repo, env=_child_env(), input=stdin, capture_output=True, text=True)


def error_group_marker(out: Path) -> str | None:
    """The deploy's one `Error-Group:` line, read from the code-written evidence; None for no or many groups.
    The triage agent cannot write that file, so the marker names a group this run actually read."""
    path = out / ERROR_GROUPS_FILE
    if not path.is_file():
        return None
    try:
        kept = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(kept, dict):
        return None
    shape = re.compile(GROUP_NAME)
    names = [name for name in kept if shape.fullmatch(name)]
    return f"Error-Group: {names[0]}" if len(names) == 1 else None


class OpenPullRequestRefused(RuntimeError):
    """An open pull request could not be updated; it keeps its URL for the outcome."""

    def __init__(self, message: str, url: str) -> None:
        """Carry the found URL beside the failure."""
        super().__init__(message)
        self.url = url


#: The group-name shape deploy reads; the marker patterns below share it.
GROUP_NAME = r"projects/[^/\s]+/(?:locations/[^/\s]+/)?groups/[^/\s]+"
#: Deploy's trailing-marker shape (`TRAILING` in scripts/resolve_error_groups.py).
TRAILING_MARKER = re.compile(rf"\n\nError-Group:\s*({GROUP_NAME})\s*$")
#: The same shape when the marker is the whole body, which the rewrite still clears.
LONE_MARKER = re.compile(rf"(?:^|\n\n)Error-Group:\s*({GROUP_NAME})\s*$")


def _open_pull_request(repo: Path, target: Target, branch: str, title: str, body: str) -> str:
    """The branch's pull request URL, opened when it has none; an open one gets its marker
    rewritten, and a failed read or edit raises `OpenPullRequestRefused` with that URL."""
    found = _gh(
        repo, "pr", "view", branch, "--repo", target.repo, "--json", "url,state", "-q", 'select(.state=="OPEN").url'
    )
    if found.returncode == 0 and found.stdout.strip():
        marker = re.search(r"(?m)^Error-Group:.*$", body)
        current = _gh(repo, "pr", "view", branch, "--repo", target.repo, "--json", "body")
        if current.returncode != 0:
            raise OpenPullRequestRefused(f"gh pr view body failed: {current.stderr.strip()}", found.stdout.strip())
        existing = json.loads(current.stdout).get("body") or ""
        # Only deploy's own trailing marker is ours; prose keeps its text.
        trailing = LONE_MARKER.search(existing.rstrip())
        cleaned = (existing[: trailing.start()] if trailing else existing).rstrip()
        wanted = f"{cleaned}\n\n{marker.group(0)}\n" if marker else f"{cleaned}\n"
        if wanted.rstrip("\n") != existing.rstrip("\n"):
            edited = _gh(
                repo, "pr", "edit", branch, "--repo", target.repo, "--body-file", "-",
                stdin=wanted,
            )  # fmt: skip
            if edited.returncode != 0:
                raise OpenPullRequestRefused(f"gh pr edit failed: {edited.stderr.strip()}", found.stdout.strip())
        return found.stdout.strip()
    made = _gh(
        repo, "pr", "create", "--repo", target.repo, "--base", target.default_branch, "--head", branch,
        "--title", title, "--body-file", "-", stdin=body,
    )  # fmt: skip
    if made.returncode != 0:
        raise RuntimeError(f"gh pr create failed: {made.stderr.strip()}")
    return made.stdout.strip().splitlines()[-1]


def publish(
    repo: Path, out: Path, *, target: Target, branch: str, title: str, body: str, note: str, log: Path
) -> Outcome:
    """Commit what changed in `repo` as the signed-in account, push it through the target's pre-push hook, and
    open its pull request. Every later push in the review rounds runs the same hook."""
    # The body quotes the alert email, so both are masked as every outcome text is.
    title, body = redact(title), redact(body)
    lines = body.splitlines(keepends=True)
    kept = [line for line in lines if not re.fullmatch(r"[ \t]*Error-Group:[^\n]*\n?", line)]
    body = "".join(kept)
    if len(kept) != len(lines):
        body = re.sub(r"\n{3,}", "\n\n", body)
    if marker := error_group_marker(out):
        body = f"{body.rstrip()}\n\n{marker}\n"
    git(repo, "checkout", "-q", "-B", branch)
    # A session may commit its own change (its headless review needs a clean tree), so "no change"
    # means nothing uncommitted and nothing beyond the default branch.
    ahead = git(repo, "rev-list", "--count", f"origin/{target.default_branch}..HEAD") != "0"
    if not ahead and not git(repo, "status", "--porcelain"):
        return _write(out, Outcome(state="no_change", branch=branch, note=redact(note)))
    # Before the commit: without a sign-in HOME has no git identity, so committing would fail first.
    if _gh(repo, "auth", "status").returncode != 0:
        return _write(out, Outcome(state="needs_you", branch=branch, note=NO_SIGN_IN))
    commit_all(repo, title)
    log.parent.mkdir(parents=True, exist_ok=True)
    # Reviewed 2026-11-11: no path guard. The principal removed protected_paths; GitHub refuses a workflow edit
    # without the token's `workflow` scope, nobody but the principal merges, and the setup reruns safely on each
    # publish (start-test-postgres is idempotent, and each run rewrites push.log). Review finding shown invalid
    # (PR 3185, STA-241): the role's shell already reads HOME's `gh` login, so the branch's hook adds no reach.
    if target.pre_push_hook:
        git(repo, "config", "core.hooksPath", str(Path(target.pre_push_hook).parent))
        for command in target.gate_setup:
            if run_streamed(["sh", "-c", command], cwd=repo, env=_child_env(), out_log=log, out=Printer("setup")) != 0:
                return _write(out, Outcome(state="needs_you", branch=branch, note=_tail(log, "the gate setup failed")))
    push = (
        ["git", "push", "-u", "origin", branch]
        if target.pre_push_hook
        else ["git", "push", "--no-verify", "-u", "origin", branch]
    )
    if run_streamed(push, cwd=repo, env=_child_env(), out_log=log, out=Printer("push")) != 0:
        return _write(out, Outcome(state="needs_you", branch=branch, note=_tail(log, "the push failed")))
    try:
        url = _open_pull_request(repo, target, branch, title, body)
    except OpenPullRequestRefused as error:
        # The branch is pushed and the PR exists; only the marker update failed.
        return _write(
            out,
            Outcome(
                state="needs_you",
                branch=branch,
                pr_url=error.url,
                note=redact(str(error)),
                marker_failed=True,
            ),
        )
    except RuntimeError as error:
        # The branch is pushed, so Run again continues it and opens the pull request then.
        return _write(out, Outcome(state="needs_you", branch=branch, note=redact(str(error))))
    return _write(out, Outcome(state="opened", branch=branch, pr_url=url, note=redact(note)))


#: `first` is GraphQL's own page size. A further page is read in the same report, with no wait.
GATE_QUERY = """query($owner:String!,$name:String!,$number:Int!,$threadAfter:String,$checkAfter:String){
  repository(owner:$owner,name:$name){
    pullRequest(number:$number){
      state
      isDraft
      mergeStateStatus
      reviewThreads(first:100, after:$threadAfter){pageInfo{hasNextPage endCursor} nodes{isResolved}}
      commits(last:1){nodes{commit{oid statusCheckRollup{
        contexts(first:100, after:$checkAfter){pageInfo{hasNextPage endCursor} nodes{
        __typename
        ... on CheckRun {name status conclusion}
        ... on StatusContext {context state}
      }}}}}}
    }
  }
}"""
_PASSED = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_FAILED = frozenset({"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"})


def _gate_page(
    owner: str, name: str, number: str, thread_after: str | None, check_after: str | None
) -> tuple[dict[str, Any] | None, str]:
    """One page of the review-state query. `(None, why)` when that page cannot be read."""
    args = [
        "api",
        "graphql",
        "-f",
        f"query={GATE_QUERY}",
        "-f",
        f"owner={owner}",
        "-f",
        f"name={name}",
        "-F",
        f"number={number}",
    ]
    if thread_after:
        args.extend(["-f", f"threadAfter={thread_after}"])
    if check_after:
        args.extend(["-f", f"checkAfter={check_after}"])
    result = _gh(Path.cwd(), *args)
    if result.returncode != 0:
        return None, f"the pull request's review state could not be read: {result.stderr.strip()}"
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return None, "the pull request's review state could not be read: the answer was not JSON"
    if payload.get("errors"):
        return None, "the pull request's review state could not be read"
    pull = ((payload.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(pull, dict) or any(key not in pull for key in ("state", "isDraft", "mergeStateStatus")):
        return None, "the pull request's review state could not be read"
    return pull, ""


def _connection(node: Any) -> tuple[list[Any], bool, str | None] | None:
    """Nodes, whether another page follows, and its cursor. None when the page is not that shape."""
    if not isinstance(node, dict) or not isinstance(node.get("nodes"), list):
        return None
    info = node.get("pageInfo") if isinstance(node.get("pageInfo"), dict) else {}
    cursor = info.get("endCursor")
    return node["nodes"], bool(info.get("hasNextPage")), cursor if isinstance(cursor, str) and cursor else None


def _check_page(pull: dict[str, Any]) -> tuple[str, list[Any], bool, str | None] | None:
    """The head commit's id and check page, or None when that commit cannot be read."""
    commits = pull.get("commits")
    nodes = commits.get("nodes") if isinstance(commits, dict) else None
    if not isinstance(nodes, list) or not nodes or not isinstance(nodes[0], dict):
        return None
    commit = nodes[0].get("commit")
    oid = commit.get("oid") if isinstance(commit, dict) else None
    if not isinstance(oid, str) or not oid:
        return None
    rollup = commit.get("statusCheckRollup") if isinstance(commit, dict) else None
    if rollup is None:
        return oid, [], False, None
    contexts = rollup.get("contexts") if isinstance(rollup, dict) else None
    page = _connection(contexts)
    if page is None:
        return None
    nodes, more, cursor = page
    return oid, nodes, more, cursor


def _review_state(url: str) -> tuple[dict[str, Any] | None, str]:
    """Draft, merge state, every thread and every check. `(None, why)` when a page cannot be read."""
    found = re.search(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)", url)
    if found is None:
        return None, "the pull request url is not a GitHub pull request"
    owner, name, number = found.groups()
    threads: list[Any] = []
    checks: list[Any] = []
    thread_after: str | None = None
    check_after: str | None = None
    threads_done = checks_done = False
    head: dict[str, Any] | None = None
    while not (threads_done and checks_done):
        pull, failed = _gate_page(
            owner, name, number, None if threads_done else thread_after, None if checks_done else check_after
        )
        if failed or pull is None:
            return None, failed
        if head is None:
            head = {
                "state": pull["state"],
                "isDraft": pull["isDraft"],
                "mergeStateStatus": pull["mergeStateStatus"],
                "oid": None,
            }
        elif any(pull[key] != head[key] for key in ("state", "isDraft", "mergeStateStatus")):
            return None, "the pull request's state changed during the read"
        if not threads_done:
            page = _connection(pull.get("reviewThreads"))
            if page is None:
                return None, "the pull request's review threads could not be read"
            nodes, more, cursor = page
            threads.extend(nodes)
            if not more:
                threads_done = True
            elif cursor is None or cursor == thread_after:
                return None, "the pull request's review state could not be read"
            else:
                thread_after = cursor
        page = _check_page(pull)
        if page is None:
            return None, "the pull request's checks could not be read"
        oid, nodes, more, cursor = page
        if head["oid"] is None:
            head["oid"] = oid
        elif oid != head["oid"]:
            return None, "the pull request's head moved during the read"
        if not checks_done:
            checks.extend(nodes)
            if not more:
                checks_done = True
            elif cursor is None or cursor == check_after:
                return None, "the pull request's review state could not be read"
            else:
                check_after = cursor
    assert head is not None
    return {**head, "threads": threads, "checks": checks}, ""


def _check_blocker(node: Any) -> str | None:
    """The blocker for one check, or None when that check has finished without failing."""
    if not isinstance(node, dict):
        return "a check could not be read"
    if node.get("__typename") == "StatusContext":
        name = node.get("context") or "a status"
        state = node.get("state")
        if state in {"FAILURE", "ERROR"}:
            return f"check {name} failed"
        if state != "SUCCESS":
            return f"check {name} is pending"
        return None
    name = node.get("name") or "a check"
    if node.get("status") != "COMPLETED":
        return f"check {name} is pending"
    conclusion = node.get("conclusion")
    if conclusion in _FAILED:
        return f"check {name} failed"
    if conclusion in _PASSED:
        return None
    return f"check {name} is {conclusion or 'unfinished'}"


def _check_blockers(checks: list[Any]) -> list[str]:
    """Pending or failed checks on the head."""
    return [note for node in checks if (note := _check_blocker(node))]


def _ready_blockers(pull: dict[str, Any]) -> list[str]:
    """Why this head is not ready: closed, a draft, the merge state, an open thread, or a check."""
    blockers: list[str] = []
    if pull.get("state") != "OPEN":
        blockers.append(f"the pull request is {pull.get('state')}")
    draft = pull.get("isDraft") is True
    if draft:
        blockers.append("the pull request is a draft")
    # CLEAN, not mergeable: on 2026-12-01 closed bot PRs 2791, 2842, 2764 and 2826
    # were CLEAN with an empty reviewDecision, and main requires 0 approving reviews.
    # A CHANGES_REQUESTED review with no thread stays CLEAN for that reason (PR 3188);
    # this gate follows the issue's conditions and does not read reviewDecision.
    status = pull.get("mergeStateStatus")
    if status != "CLEAN" and not (draft and status == "DRAFT"):
        blockers.append(f"the pull request's merge state is {status}")
    threads = pull.get("threads")
    if not isinstance(threads, list):
        blockers.append("the pull request's review threads could not be read")
    else:
        open_threads = sum(1 for node in threads if not (isinstance(node, dict) and node.get("isResolved") is True))
        if open_threads == 1:
            blockers.append("1 review thread is still open")
        elif open_threads:
            blockers.append(f"{open_threads} review threads are still open")
    blockers.extend(_check_blockers(pull.get("checks") if isinstance(pull.get("checks"), list) else []))
    return blockers


def report(out: Path, *, state: Literal["ready", "needs_you"], rounds: int, note: str) -> Outcome:
    """Record how the review rounds ended; `ready` is kept only when GitHub shows this head is clear."""
    # The gate stays in this command (PR 3188): it is the one both actors call,
    # and the ending step trusts the outcome it wrote. A file written by hand
    # was already the outcome before this check, so the decision is not moved.
    path = out / OUTCOME
    last = Outcome.model_validate_json(path.read_text()) if path.exists() else Outcome(state="needs_you")
    if state == "ready":
        url = last.pr_url
        if url is None:
            raise ValueError("ready needs a published pull request: run `finish publish` first")
        if last.state == "needs_you" and not last.ready_blocked:
            if last.marker_failed:
                raise ValueError("the last publish's Error-Group marker was not updated: republish to record it")
            raise ValueError("the last publish failed, so its fix never went up: fix it and publish again")
        if (marker := error_group_marker(out)) is not None:
            # Do not trust `outcome.json` alone: the PR must carry deploy's trailing marker.
            current = _gh(Path.cwd(), "pr", "view", url, "--json", "body")
            if current.returncode != 0:
                raise ValueError(f"gh pr view body failed: {redact(current.stderr.strip())}")
            found = TRAILING_MARKER.search(json.loads(current.stdout).get("body") or "")
            expected = marker.removeprefix("Error-Group:").strip()
            if found is None or found[1] != expected:
                raise ValueError("the pull request does not carry this run's Error-Group marker: republish")
        pull, failed = _review_state(url)
        if failed or pull is None:
            return _write(
                out,
                last.model_copy(
                    update={
                        "state": "needs_you",
                        "rounds": rounds,
                        "note": redact(failed),
                        "marker_failed": False,
                        "ready_blocked": True,
                    }
                ),
            )
        if blockers := _ready_blockers(pull):
            return _write(
                out,
                last.model_copy(
                    update={
                        "state": "needs_you",
                        "rounds": rounds,
                        "note": redact("; ".join(blockers)),
                        "marker_failed": False,
                        "ready_blocked": True,
                    }
                ),
            )
    return _write(
        out,
        last.model_copy(
            update={
                "state": state,
                "rounds": rounds,
                "note": redact(note),
                "marker_failed": False,
                "ready_blocked": False,
            }
        ),
    )


#: The receipt format a target's pre-push hook reads for an actor's subagent review.
REVIEW_FORMAT = "agent-review-v1"


def review(repo: Path, target: Target, *, model: str, findings: list[Any]) -> Path:
    """Record the actor's one subagent review of HEAD against the default branch as the
    receipt the target's hook reads before a first push; its valid findings are fixed next."""
    head = git(repo, "rev-parse", "HEAD")
    base = git(repo, "merge-base", "HEAD", f"origin/{target.default_branch}")
    receipt = {
        "format": REVIEW_FORMAT, "model": model, "head_sha": head, "base_sha": base,
        "status": "complete", "findings": findings,
    }  # fmt: skip
    path = repo / ".review" / f"{head}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(receipt, indent=1))
    return path


def _target(name: str) -> Target:
    """The target row `name` under the graph's targets/ folder."""
    return load_target(Path(__file__).resolve().parents[2] / "targets" / f"{name}.toml")


def main(argv: list[str] | None = None) -> int:
    """The executor's commands: `start` its branch, `publish` its change, `report` how the rounds ended."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    begin = commands.add_parser("start", help="put the clone on the bot branch before editing")
    begin.add_argument("--repo", type=Path, required=True)
    begin.add_argument("--target", required=True, help="the target row's name under targets/")
    begin.add_argument("--branch", required=True)
    pub = commands.add_parser("publish", help="commit, push through the gate, open the pull request")
    pub.add_argument("--repo", type=Path, required=True)
    pub.add_argument("--target", required=True, help="the target row's name under targets/")
    pub.add_argument("--branch", required=True)
    pub.add_argument("--title", required=True)
    pub.add_argument("--body-file", type=Path, required=True)
    pub.add_argument("--note", default="")
    look = commands.add_parser("review", help="record the subagent review before the first push")
    look.add_argument("--repo", type=Path, required=True)
    look.add_argument("--target", required=True, help="the target row's name under targets/")
    look.add_argument("--model", required=True, help="the model the review subagent ran on")
    look.add_argument("--findings-file", type=Path, required=True, help="its findings, a JSON array")
    end = commands.add_parser("report", help="record how the review rounds ended")
    end.add_argument("--state", choices=("ready", "needs-you"), required=True)
    end.add_argument("--rounds", type=int, default=0)
    end.add_argument("--note", default="")
    for sub in (pub, end):
        sub.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "start":
        start_branch(args.repo, args.branch, _target(args.target))
        return 0
    if args.command == "review":
        findings = json.loads(args.findings_file.read_text())
        if not isinstance(findings, list):
            print("the findings file must hold a JSON array", file=sys.stderr)
            return 2
        print(review(args.repo, _target(args.target), model=args.model, findings=findings))
        return 0
    if args.command == "report":
        try:
            outcome = report(args.out, state=args.state.replace("-", "_"), rounds=args.rounds, note=args.note)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
    else:
        log = args.out.parent / ".alert-triage" / "push.log"
        outcome = publish(
            args.repo, args.out, target=_target(args.target), branch=args.branch, title=args.title,
            body=args.body_file.read_text(), note=args.note, log=log,
        )  # fmt: skip
    emit("finish", outcome.model_dump_json())
    return 0


if __name__ == "__main__":
    sys.exit(main())
