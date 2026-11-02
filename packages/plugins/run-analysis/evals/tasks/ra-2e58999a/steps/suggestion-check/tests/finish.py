"""Grade one trial of a run-analysis eval: guard the report, run the judges, write the reward.

    python3 finish.py --artifacts DIR --tests DIR --out DIR --work DIR

A report that failed the plugin's own check (`check.json` from the collect hook) scores 0.0 on
every dimension with no judge call. Otherwise the judges read one workspace holding the report,
the trusted run files it cites and, on a keyed case, the hidden criteria; Reward Kit's weighted
sum over the rubric's dimensions (one folder each) is the reward. A judge error writes no
reward, so Harbor runs the attempt again. Standard library only: it runs in the grader image
beside Reward Kit.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

#: The report files and folders copied for the judges, as the collect hook laid them out.
REPORT_FILES = ("SUMMARY.md", "results.csv", "run.json", "recommendations.json")
EVIDENCE_DIRS = ("raw", "facts", "sections")
HIDDEN = "hidden-criteria.md"


def report_markdown(report: Path) -> str:
    """The whole report as one markdown file: the summary, then each section file by path."""
    parts = []
    if (report / "SUMMARY.md").is_file():
        parts.append(f"<!-- file: SUMMARY.md -->\n{(report / 'SUMMARY.md').read_text()}")
    for path in sorted((report / "sections").rglob("*.md")) if (report / "sections").is_dir() else []:
        rel = path.relative_to(report)
        parts.append(f"<!-- file: {rel} -->\n{path.read_text(encoding='utf-8', errors='replace')}")
    return "\n\n".join(parts) + "\n"


def workspace_for(artifacts: Path, tests: Path, work: Path) -> Path:
    """A fresh judge workspace built from the collected report and the case's key."""
    report = artifacts / "report"
    workspace = work / "workspace"
    shutil.rmtree(workspace, ignore_errors=True)
    workspace.mkdir(parents=True)
    (workspace / "report.md").write_text(report_markdown(report), encoding="utf-8")
    for name in REPORT_FILES:
        if (report / name).is_file():
            shutil.copyfile(report / name, workspace / name)
    for name in EVIDENCE_DIRS:
        if (report / name).is_dir():
            shutil.copytree(report / name, workspace / name, symlinks=False)
    if (tests / "key" / HIDDEN).is_file():
        shutil.copyfile(tests / "key" / HIDDEN, workspace / HIDDEN)
    return workspace


def run_rewardkit(rubric: Path, workspace: Path, output: Path) -> None:
    """Run Reward Kit on the rubric folder. --yolo: the judges only read a throwaway copy."""
    command = ["rewardkit", str(rubric), "--workspace", str(workspace), "--output", str(output),
               "--yolo"]  # fmt: skip
    subprocess.run(command, check=True)


def dimensions(rubric: Path) -> list[str]:
    """The rubric's dimensions: one folder per judge, named as reward.toml weighs them."""
    return sorted(p.name for p in rubric.iterdir() if (p / "judge.toml").is_file())


def _write(out: Path, reward: dict, details: dict) -> None:
    """Write the reward and its details where Harbor reads them."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "reward-details.json").write_text(json.dumps(details, indent=2) + "\n")
    (out / "reward.json").write_text(json.dumps(reward) + "\n")


def judge_errors(details: dict) -> list[str]:
    """Every criterion the judges failed to score, as `name: error`."""
    found: list[str] = []

    def walk(node: object) -> None:
        """Collect the errored criteria of *node* and everything nested in it."""
        if isinstance(node, dict):
            for c in node.get("criteria", []) if isinstance(node.get("criteria"), list) else []:
                if isinstance(c, dict) and c.get("error"):
                    found.append(f"{c.get('name')}: {c['error']}")
            for value in node.values():
                walk(value)

    walk(details)
    return found


def finish(artifacts: Path, tests: Path, out: Path, work: Path,
           judge: Callable[[Path, Path, Path], None] = run_rewardkit) -> int:  # fmt: skip
    """Grade the trial and write the reward; returns the process exit code."""
    names = dimensions(tests / "rubric")
    check = artifacts / "check.json"
    if not check.is_file():
        # The collect hook always writes it, so its absence is an infrastructure fault: no
        # reward, so Harbor records an error and runs the trial again.
        print("finish: no check.json; the collect hook did not finish", file=sys.stderr)
        return 1
    verdict = json.loads(check.read_text())
    if not verdict.get("passed"):
        reward = {"reward": 0.0, "check": 0.0} | dict.fromkeys(names, 0.0)
        _write(out, reward, {"check": {"score": 0.0, "criteria": [], "note": "the plugin's check failed",
                                       "steps": verdict.get("steps", {})}})  # fmt: skip
        return 0
    workspace = workspace_for(artifacts, tests, work)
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
    missing = [name for name in ("reward", *names) if name not in scores]
    if missing:
        print(f"finish: Reward Kit wrote no {missing} score: {scores}", file=sys.stderr)
        return 1
    # 0 is the lowest a trial scores (owner, 2026-10-20); the hazards dimension keeps what was found.
    reward = {"reward": max(0.0, float(scores["reward"])), "check": 1.0}
    reward |= {name: float(scores[name]) for name in names}
    _write(out, reward, details)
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
