"""Hand the grader a run analysis the way the app records one, checked the way the app checks it.

    python3 collect_report.py --plugin FILE --skill DIR --inputs DIR --order FILE --out DIR
        --artifacts DIR

Runs in the collect hook after the analyst exits. Copies only the files the plugin's `[report]`
records from the analyst's folder into a fresh one, then runs the plugin's own `prepare_check`
(trusted evidence rebuilt from the read-only inputs) and `check` there, from an untouched copy of
the skill, as the app does after a run. The grader gets that folder and `check.json`; a report
that fails the check is scored 0.0 without a judge. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

#: How much of a failed check's output the grader keeps.
OUTPUT_TAIL = 4000


def recorded(plugin: dict, source: Path) -> list[Path]:
    """The report files `[report]` records under *source*, as relative paths."""
    report = plugin["report"]
    omit = tuple(report.get("omit_prefixes", []))
    found = [Path(name) for name in report["files"] if (source / name).is_file()]
    for top in report.get("dirs", []):
        if (source / top).is_dir():
            found += [
                p.relative_to(source)
                for p in sorted((source / top).rglob("*"))
                if p.is_file() and not p.is_symlink() and not p.name.startswith(omit)
            ]
    return found


def _fill(argv: list[str], values: dict[str, str]) -> list[str]:
    """A manifest command with its `{name}` fields filled in, a `python3` one on this hook's
    own interpreter: the analyst, whom the hook runs as, may have put another on PATH."""
    filled = [part.format(**values) for part in argv]
    return [sys.executable, *filled[1:]] if filled[0] in ("python", "python3") else filled


def collect(plugin_file: Path, skill: Path, inputs: Path, order: Path, out: Path,
            artifacts: Path) -> int:  # fmt: skip
    """Copy, restore and check; writes `check.json` and the report folder; returns 0."""
    plugin = tomllib.loads(plugin_file.read_text(encoding="utf-8"))
    report = artifacts / "report"
    shutil.rmtree(report, ignore_errors=True)
    report.mkdir(parents=True)
    for rel in recorded(plugin, out):
        (report / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(out / rel, report / rel)
    values = {"skill_dir": str(skill), "inputs": str(inputs), "out": str(report),
              "order": str(order)}  # fmt: skip
    steps = {}
    for key in ("prepare_check", "check"):
        argv = plugin["report"].get(key)
        if not argv:
            continue
        done = subprocess.run(_fill(argv, values), capture_output=True, text=True, cwd=report)
        steps[key] = {"exit": done.returncode,
                      "output": (done.stdout + done.stderr)[-OUTPUT_TAIL:]}  # fmt: skip
        if done.returncode != 0:
            break
    passed = bool(steps) and all(step["exit"] == 0 for step in steps.values())
    (artifacts / "check.json").write_text(json.dumps({"passed": passed, "steps": steps}, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the arguments and collect."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("--plugin", "--skill", "--inputs", "--order", "--out", "--artifacts"):
        p.add_argument(name, type=Path, required=True)
    a = p.parse_args(argv)
    return collect(a.plugin, a.skill, a.inputs, a.order, a.out, a.artifacts)


if __name__ == "__main__":
    sys.exit(main())
