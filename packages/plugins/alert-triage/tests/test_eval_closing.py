"""The eval's closing driver: an agent run Harbor names as unfinished closes as the runner closes a stopped role."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
from at_support import PLUGIN
from step_world import DECISION, REPORT, step_module

from ge_core.plugin_exec import _finish_role

REPLAY = PLUGIN / "evals" / "generator" / "replay"


def driver() -> ModuleType:
    """The closing driver, imported from its own folder as `python closing.py` runs it, with the `replay` it imports."""
    if str(REPLAY) not in sys.path:
        sys.path.insert(0, str(REPLAY))
    module = importlib.import_module("closing")
    # Review finding shown invalid: every importer of `replay` in this suite (this file, `generate.py`) loads it from
    # this folder, and the check below fails by name if another copy ever came first.
    for name in ("closing", "replay"):
        assert Path(sys.modules[name].__file__ or "").parent == REPLAY, f"{name} came from {sys.modules[name].__file__}"
    return module


def closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harbor_error: str | None) -> Any:
    """Run the driver over a HOME holding a ready-looking triage report, with `harbor_error` as Harbor's variable;
    the outcome `after` was handed."""
    closing = driver()
    home = tmp_path / "home"
    out = home / closing.found().report.folder
    out.mkdir(parents=True)
    (out / "decision.json").write_text(json.dumps(DECISION))
    (out / "SUMMARY.md").write_text(REPORT)
    settings = tmp_path / "settings.json"
    closing.Replay.made("dependency-bump", "m-1", tmp_path, home).write(settings)
    handed: list[Any] = []

    def after(ctx: Any, outcome: Any) -> dict[str, Any]:
        """Keep the outcome the driver hands the plugin's `after`."""
        handed.append(outcome)
        return {}

    monkeypatch.setattr(closing, "load_step", lambda found: (None, after))
    monkeypatch.setattr(closing, "job_project", lambda: "project")
    monkeypatch.setattr(closing, "job_token", lambda: lambda: "token")
    if harbor_error is None:
        monkeypatch.delenv("HARBOR_AGENT_EXCEPTION", raising=False)
    else:
        monkeypatch.setenv("HARBOR_AGENT_EXCEPTION", harbor_error)
    assert closing.main(["--settings", str(settings)]) == 0
    return handed[0]


def runner_timeout_error() -> str | None:
    """The error the runner's own `_finish_role` gives a first role whose agent ran past the plugin's timeout."""
    job = SimpleNamespace(found=driver().found())
    role = SimpleNamespace(exited=SimpleNamespace(timed_out=True, material=(), exit_code=-1))
    finished = asyncio.run(_finish_role(cast(Any, job), cast(Any, role), first=True, input_digest=None))
    assert finished.exit_code == -1
    return finished.error


def test_a_timed_out_agent_with_a_ready_looking_report_ends_needs_you(tmp_path, monkeypatch) -> None:
    """On Harbor's timeout the driver withholds triage's report and fails the step in the runner's own words, so
    `end` cannot read a ready report and the run ends needing you."""
    outcome = closed(tmp_path, monkeypatch, "AgentTimeoutError")
    triage = outcome.roles["triage"]
    error = runner_timeout_error()
    assert (triage.ran, triage.exit_code, triage.report, triage.scanned) == (True, -1, None, frozenset())
    assert triage.error == error
    assert outcome.error == f"triage: {error}"  # a many-role plugin names the role, as `run_plugin` does
    labels = step_module("step.labels")
    assert step_module("step.ending").end(outcome, cast(Any, None)).label == labels.NEEDS_YOU


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("NonZeroAgentExitCodeError", "the agent exited non-zero"),
        ("AgentSetupTimeoutError", "the agent did not finish: Harbor recorded AgentSetupTimeoutError"),
    ],
)
def test_any_other_error_harbor_names_withholds_the_report(tmp_path, monkeypatch, kind, error) -> None:
    """Every error type Harbor names is an unfinished run, one the driver does not map included: no report, a failed
    step, and the run ends needing you."""
    outcome = closed(tmp_path, monkeypatch, kind)
    triage = outcome.roles["triage"]
    assert (triage.ran, triage.exit_code, triage.report, triage.scanned) == (True, 1, None, frozenset())
    assert (triage.error, outcome.error) == (error, f"triage: {error}")
    labels = step_module("step.labels")
    assert step_module("step.ending").end(outcome, cast(Any, None)).label == labels.NEEDS_YOU


def test_a_finished_agent_files_its_report(tmp_path, monkeypatch) -> None:
    """Without Harbor's variable the agent finished, and its recorded report is filed as before."""
    outcome = closed(tmp_path, monkeypatch, None)
    triage = outcome.roles["triage"]
    assert (triage.exit_code, triage.error, triage.report) == (0, None, tmp_path / "home" / "alert-triage")
    assert triage.scanned == frozenset({"SUMMARY.md", "decision.json"})
    assert outcome.error is None


def test_the_driver_reads_the_variable_the_pinned_harbor_sets() -> None:
    """The driver's variable is the one the pinned Harbor sets on each collect hook (harbor-patches#114)."""
    from harbor.constants import AGENT_EXCEPTION_ENV

    assert driver().AGENT_EXCEPTION == AGENT_EXCEPTION_ENV
