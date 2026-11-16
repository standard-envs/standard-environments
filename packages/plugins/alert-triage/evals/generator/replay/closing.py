"""The trial's closing driver, run after the agent exits: the outcome the runner would build from triage's report
folder goes to the plugin's `after`, and what it returns is printed as JSON."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from replay import Replay, found, job_project

from ge_core.plugin_exec import ReportTooLarge, _report_files, job_token
from ge_core.plugin_step import RoleOutcome, StepOutcome, load_step


def main(argv: list[str] | None = None) -> int:
    """Build triage's outcome as `run_plugin` does for a first role that exited 0, call `after` and print its return;
    an exception from `after` ends the process non-zero."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    replay = Replay.read(parser.parse_args(argv).settings)
    plugin = found()
    _, after = load_step(plugin)
    if after is None:
        raise ValueError(f"{plugin.name} names no after step")
    first, many = plugin.role_names[0], len(plugin.role_names) > 1
    out = replay.home / plugin.report.folder  # as `_run_role` builds it, so a linked folder is refused there too
    # No `material`: the runner's is the role's own model credential, which Harbor hands the agent and no driver
    # holds, so a report refused for holding it is not replayed here.
    try:
        filed, refused = _report_files(plugin, out), None
    except ReportTooLarge as exc:  # `_finish_role` ends the role this way, exit 0 and no report
        filed, refused = [], str(exc)
    ok = bool(filed)  # the first role's report must hold a recorded file
    # A role after the first stays as never run: the executor had no prompt to run on, and a `serves` role is skipped.
    roles = {name: RoleOutcome(name) for name in plugin.role_names}
    roles[first] = RoleOutcome(
        first,
        ran=True,
        exit_code=0,
        error=refused or (None if ok else "the role wrote no report"),
        report=out if ok else None,
        scanned=frozenset(entry.path for entry in filed),
    )
    named = f"{first}: {refused}" if refused and many else refused
    outcome = StepOutcome(roles, None if ok else named or "the first role wrote no report")
    print(json.dumps(after(replay.context(plugin, job_project(), job_token()), outcome), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
