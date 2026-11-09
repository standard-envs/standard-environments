from dataclasses import replace

from alert_triage.targets import load_target
from at_support import GRAPH

TARGET = load_target(GRAPH / "targets/general-environments.toml")


def test_the_general_environments_row_loads():
    """The general environments row loads."""
    assert TARGET.repo == "davidbzyk/general-environments"
    assert TARGET.branch_prefix == "bot/"
    assert TARGET.runbook == "okf/runbooks/aikido-findings.md"


def test_the_smoke_row_is_the_general_environments_row_on_the_scratch_copy():
    """The smoke row is the general environments row on the scratch copy."""
    smoke = load_target(GRAPH / "targets/ge-smoke-target.toml")
    assert smoke.repo == "davidbzyk/ge-smoke-target"
    assert smoke.remote == "https://github.com/davidbzyk/ge-smoke-target.git"
    assert replace(smoke, repo=TARGET.repo, remote=TARGET.remote) == TARGET
