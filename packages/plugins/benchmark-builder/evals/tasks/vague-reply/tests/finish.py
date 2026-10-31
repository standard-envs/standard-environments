"""Grade one trial of a benchmark-builder eval: run the checks and judges, write the reward.

    python3 finish.py --artifacts DIR --tests DIR --out DIR --work DIR

The reward is the mean of every dimension, from 0 to 1. The deterministic checks read the
sidecar's log (checks.py); Reward Kit's judges read the conversation and the final list against
the hidden brief. A trial that never showed a list scores 0.0 throughout with no judge call. A
simulated user or judge failure writes no reward, so the attempt comes back void, not as a zero.
Standard library only: it runs in the grader image beside Reward Kit.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from checks import CHECKS, built_list

CALLS = "calls.jsonl"
STATE = "state.json"
CASE = "case.json"
BRIEF = "hidden-brief.md"


def dimensions(rubric: Path) -> list[str]:
    """The judged dimensions: one folder each, named as reward.toml weighs them."""
    return sorted(p.name for p in rubric.iterdir() if (p / "judge.toml").is_file())


def conversation(opening: str, calls: list[dict]) -> str:
    """What the user opened with, then what each side said, with each tool call in its place."""
    lines = [f"**User:** {opening}", ""]
    for entry in calls:
        if entry["kind"] == "ask_user":
            lines += [f"**Agent:** {entry['message']}", "", f"**User:** {entry['reply']}", ""]
        else:
            lines += [f"`{entry['operation']}` {json.dumps(entry['arguments'])}", ""]
    return "\n".join(lines)


def final_list(state: dict) -> str:
    """The list that was built, or the last one shown: each pick with its reason, the
    catalog's summary and how it ended, then what stays."""
    if not state["lists"]:
        return "No list was shown.\n"
    listing = built_list(state) or state["lists"][-1]
    statuses = listing["result"].get("picks", {})
    lines = [f"# {listing['fields']['name']} ({listing['status']})", "",
             listing["fields"]["description"], ""]  # fmt: skip
    for pick in listing["changes"]:
        status = statuses.get(pick["task_id"], {}).get("status", "not built")
        summary = state["summaries"].get(pick["task_id"])
        lines.append(f"- {pick['name']} ({pick['title']}, {pick['benchmark']}), {status}: "
                     f"{pick['reason']}" + (f" Catalog says: {summary}" if summary else ""))  # fmt: skip
    lines += [f"- {item['name']}, stays in the benchmark" for item in listing["keep"]]
    return "\n".join(lines) + "\n"


def workspace_for(calls: list[dict], state: dict, case: dict, tests: Path, work: Path) -> Path:
    """A fresh judge workspace: the conversation, the final list and the hidden brief."""
    workspace = work / "workspace"
    shutil.rmtree(workspace, ignore_errors=True)
    workspace.mkdir(parents=True)
    (workspace / "conversation.md").write_text(conversation(case["opening"], calls), encoding="utf-8")
    (workspace / "list.md").write_text(final_list(state), encoding="utf-8")
    shutil.copyfile(tests / "key" / BRIEF, workspace / BRIEF)
    return workspace


def run_rewardkit(rubric: Path, workspace: Path, output: Path) -> None:
    """Run Reward Kit on the rubric folder. --yolo: the judges only read a throwaway copy."""
    # Review (PR 1337): `isolated = true` needs an overlay mount the grader cannot make, and
    # the run-analysis evals run the same way. A judge steered by this text can already
    # inflate its own score, which a private copy of the workspace would not stop.
    command = ["rewardkit", str(rubric), "--workspace", str(workspace), "--output", str(output),
               "--yolo"]  # fmt: skip
    subprocess.run(command, check=True)


def judge_errors(details: dict) -> list[str]:
    """Every criterion the judges failed to score, as `name: error`."""
    found: list[str] = []

    def walk(node: object) -> None:
        """Collect the errored criteria of *node* and everything nested in it."""
        if isinstance(node, dict):
            criteria = node.get("criteria")
            for c in criteria if isinstance(criteria, list) else []:
                if isinstance(c, dict) and c.get("error"):
                    found.append(f"{c.get('name')}: {c['error']}")
            for value in node.values():
                walk(value)

    walk(details)
    return found


def _write(out: Path, reward: dict, details: dict) -> None:
    """Write the reward and its details where Harbor reads them."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "reward-details.json").write_text(json.dumps(details, indent=2) + "\n")
    (out / "reward.json").write_text(json.dumps(reward) + "\n")


def finish(artifacts: Path, tests: Path, out: Path, work: Path,
           judge: Callable[[Path, Path, Path], None] = run_rewardkit) -> int:  # fmt: skip
    """Grade the trial and write the reward; returns the process exit code."""
    judged = dimensions(tests / "rubric")
    names = [*CHECKS, *judged]
    if not (artifacts / CALLS).is_file() or not (artifacts / STATE).is_file():
        print("finish: the sidecar's log was not collected", file=sys.stderr)
        return 1
    text = (artifacts / CALLS).read_text(encoding="utf-8")
    calls = [json.loads(line) for line in text.splitlines() if line.strip()]
    state = json.loads((artifacts / STATE).read_text(encoding="utf-8"))
    if any(entry.get("failed") for entry in calls):
        print("finish: the simulated user did not answer; this attempt is void", file=sys.stderr)
        return 1
    if not state["lists"]:
        _write(out, {"reward": 0.0} | dict.fromkeys(names, 0.0), {"note": "no list was shown"})
        return 0
    case = json.loads((tests / CASE).read_text(encoding="utf-8"))
    checked = {name: check(calls, state, case) for name, check in CHECKS.items()}
    workspace = workspace_for(calls, state, case, tests, work)
    output = work / "reward.json"
    try:
        judge(tests / "rubric", workspace, output)
        scores = json.loads(output.read_text())
        details = json.loads(output.with_name("reward-details.json").read_text())
    except (subprocess.CalledProcessError, OSError, json.JSONDecodeError) as exc:
        print(f"finish: the judges did not run: {exc}", file=sys.stderr)
        return 1
    if errors := judge_errors(details):
        print("finish: a judge failed on " + "; ".join(errors), file=sys.stderr)
        return 1
    missing = [name for name in judged if name not in scores]
    if missing:
        print(f"finish: Reward Kit wrote no {missing} score: {scores}", file=sys.stderr)
        return 1
    reward = {name: score for name, (score, _) in checked.items()}
    reward |= {name: float(scores[name]) for name in judged}
    details["checks"] = {name: why for name, (_, why) in checked.items()}
    _write(out, {"reward": sum(reward.values()) / len(reward), **reward}, details)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the arguments and grade; the exit code is finish()'s."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("--artifacts", "--tests", "--out", "--work"):
        p.add_argument(name, type=Path, required=True)
    args = p.parse_args(argv)
    return finish(args.artifacts, args.tests, args.out, args.work)


if __name__ == "__main__":
    sys.exit(main())
