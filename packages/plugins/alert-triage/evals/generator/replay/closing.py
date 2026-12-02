"""The trial's closing driver, run once the agent run ends: the outcome the runner would build from triage's report
folder goes to the plugin's `after`, and what it returns is printed as JSON."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from replay import Replay, found, job_project

from ge_core.plugin_exec import ReportTooLarge, _report_files, job_token
from ge_core.plugin_step import RoleOutcome, StepOutcome, load_step
from ge_core.run_plugins import Plugin

# Review finding shown invalid: the task copy under `tasks/<slug>/environment/replay/` is held to these bytes by
# `test_eval_generate.py`'s driver test, so an edit to one copy alone fails there.

# Review finding shown invalid: this driver runs on the plugin-run image, whose Harbor (c21d007a) predates
# harbor-patches#114 and has no `AGENT_EXCEPTION_ENV` to import; `test_eval_closing.py` holds this copy to it.
#: What Harbor sets on each collect hook when it recorded an error for the agent run: the error's type name.
AGENT_EXCEPTION = "HARBOR_AGENT_EXCEPTION"


# Review findings shown invalid: this runs on the pinned plugin-run image's `ge_core`, which has no shared helper to
# import, so the timeout text is copied and `test_eval_closing.py` holds it to the real `_finish_role`. Harbor passes
# only the error's type, so a non-zero exit is 1 with no runner text to match (the runner's is the stderr tail), and
# no alert-triage step or rubric reads a role's exit code.
def unfinished(plugin: Plugin, kind: str) -> tuple[int, str]:
    """The exit code and error of a role whose agent run Harbor recorded as ending in `kind`, a timeout worded as
    `_finish_role` words it; a type not named here, such as a setup error, is an unfinished run too."""
    if kind == "AgentTimeoutError":
        return -1, f"the agent did not finish in {plugin.manifest.agent_timeout_sec}s"
    if kind == "NonZeroAgentExitCodeError":
        return 1, "the agent exited non-zero"
    return 1, f"the agent did not finish: Harbor recorded {kind}"


def main(argv: list[str] | None = None) -> int:
    """Build triage's outcome as `run_plugin` does once the first role's agent run ended, call `after` and print
    its return; an exception from `after` ends the process non-zero."""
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
    exit_code, error, filed = 0, None, []
    # Review finding shown invalid: Harbor sets no empty value, only `type(e).__name__` through `docker exec -e`, and
    # any value means the agent did not finish, a setup error included.
    if (kind := os.environ.get(AGENT_EXCEPTION)) is not None:  # `_finish_role` withholds an unfinished run's report
        exit_code, error = unfinished(plugin, kind)
    else:
        try:
            filed = _report_files(plugin, out)
        except ReportTooLarge as exc:  # `_finish_role` ends the role this way, exit 0 and no report
            error = str(exc)
    ok = bool(filed)  # the first role's report must hold a recorded file
    # A role after the first stays as never run: the executor had no prompt to run on, and a `serves` role is skipped.
    roles = {name: RoleOutcome(name) for name in plugin.role_names}
    roles[first] = RoleOutcome(
        first,
        ran=True,
        exit_code=exit_code,
        error=error or (None if ok else "the role wrote no report"),
        report=out if ok else None,
        scanned=frozenset(entry.path for entry in filed),
    )
    named = f"{first}: {error}" if error and many else error
    outcome = StepOutcome(roles, None if ok else named or "the first role wrote no report")
    print(json.dumps(after(replay.context(plugin, job_project(), job_token()), outcome), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
