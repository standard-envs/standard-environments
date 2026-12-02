"""Hand the grader a run analysis the way the app records one, checked the way the app checks it.

    python3 collect_report.py --plugin FILE --skill DIR --inputs DIR --order FILE --out DIR
        --artifacts DIR

Runs in the collect hook after the analyst exits. Copies only the files the plugin's `[report]`
records from the analyst's folder into a fresh one, then runs the plugin's own `prepare_check`
(trusted evidence rebuilt from the read-only inputs) and `check` there, from an untouched copy of
the skill, as the app does after a run. The grader gets that folder and `check.json`, and a
report that fails the check is still judged, with `check` 0 beside the reward. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

#: How much of a failed check's output the grader keeps.
OUTPUT_TAIL = 4000
MIB = 1024 * 1024
# Review finding shown invalid: this hook runs on the standard library alone, with no Harbor to import
# `AGENT_EXCEPTION_ENV` from; `test_eval_generator.py` holds this copy to it.
#: What Harbor sets on each collect hook when it recorded an error for the agent run: the error's type name.
AGENT_EXCEPTION = "HARBOR_AGENT_EXCEPTION"


def _plain(path: Path) -> bool:
    """A regular file reached without a link, as the app's `plain_file` keeps."""
    return path.is_file() and not path.is_symlink()


def recorded(plugin: dict, source: Path) -> list[Path]:
    """The report files `[report]` records under *source*, as relative paths."""
    report = plugin["report"]
    omit = tuple(report.get("omit_prefixes", []))
    found = [Path(name) for name in report["files"] if _plain(source / name)]
    for top in report.get("dirs", []):
        if (source / top).is_dir() and not (source / top).is_symlink():
            found += [
                p.relative_to(source)
                for p in sorted((source / top).rglob("*"))
                if _plain(p) and not p.name.startswith(omit)
            ]
    return found


def too_large(source: Path, files: list[Path], limits: dict) -> str | None:
    """The app's refusal for a report past its caps (`plugin_exec._report_files`), else None."""
    # Folders are manifest entries too (`plugin_exec.report_folders`).
    folders = {parent for rel in files for parent in rel.parents if parent != Path(".")}
    if len(files) + len(folders) > limits["max_entries"]:
        return f"the report holds more than {limits['max_entries']} entries"
    for rel in files:
        size = (source / rel).stat().st_size
        limit = limits["file_limits"].get(rel.as_posix(), limits["file_bytes"])
        if size > limit:
            return f"a report file is past the {limit // MIB} MiB a reader can open"
    return None


def _fill(argv: list[str], values: dict[str, str]) -> list[str]:
    """A manifest command with its `{name}` fields filled in, a `python3` one on this hook's
    own interpreter: the analyst, whom the hook runs as, may have put another on PATH."""
    filled = [part.format(**values) for part in argv]
    return [sys.executable, *filled[1:]] if filled[0] in ("python", "python3") else filled


def collect(plugin_file: Path, skill: Path, inputs: Path, order: Path, out: Path,
            artifacts: Path) -> int:  # fmt: skip
    """Copy, restore and check; writes `check.json` and the report folder; returns 0."""
    plugin = tomllib.loads(plugin_file.read_text(encoding="utf-8"))
    facts = json.loads(order.read_text(encoding="utf-8"))
    report = artifacts / "report"
    shutil.rmtree(report, ignore_errors=True)
    report.mkdir(parents=True)
    if (kind := os.environ.get(AGENT_EXCEPTION)) is not None:  # `plugin_exec._finish_role` reads no file
        files: list[Path] = []
        refused: str | None = f"the agent did not finish: Harbor recorded {kind}"
    else:
        files = recorded(plugin, out)
        refused = too_large(out, files, facts["report_limits"])
    if refused:
        # The app files nothing past its caps or from an unfinished run, so the grader gets no report either.
        verdict = {"passed": False, "steps": {"collect": {"exit": 1, "output": refused}}}
        (artifacts / "check.json").write_text(json.dumps(verdict, indent=2))
        return 0
    # Review note (Codex, PR 950): no credential scan here. Harbor runs this hook with the
    # container's env, not the agent's, so it holds no credential to look for, and handing
    # it one would widen exposure; the app's scan (`plugin_exec._report_files`) checks the
    # admin key a production run carries, which an eval run never has.
    for rel in files:
        (report / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(out / rel, report / rel, follow_symlinks=False)
    values = {"skill_dir": str(skill), "inputs": str(inputs), "out": str(report),
              "order": str(order)}  # fmt: skip
    # As the app does, the check alone gets the staged input's digest taken before the run.
    integrity = plugin["report"].get("input_integrity")
    digest = facts.get("input_digest")
    check_env = {**os.environ, integrity["environment_variable"]: digest} if integrity and digest else None
    steps = {}
    for key in ("prepare_check", "check"):
        argv = plugin["report"].get(key)
        if not argv:
            continue
        env = check_env if key == "check" else None
        done = subprocess.run(_fill(argv, values), capture_output=True, text=True, cwd=report, env=env)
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
