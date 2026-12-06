"""Check that the Zero node gate runs the named npm script from the pushed tree."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "run_zero_tests", ROOT / "scripts/run_zero_tests.py"
)
assert SPEC and SPEC.loader
wrapper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wrapper)


@pytest.mark.parametrize("script", ["test", "test:coverage"])
def test_zero_wrapper_runs_the_named_npm_script_from_the_root(
    monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    """The named npm script runs under `services/zero` with the root as its cwd."""
    calls: list[tuple[list[str], Path, bool]] = []

    def run(command, *, cwd, check):
        """Capture the child command instead of starting npm."""
        calls.append((command, cwd, check))

    monkeypatch.setattr(wrapper.subprocess, "run", run)
    wrapper.run_tests(script)
    assert calls == [(["npm", "--prefix", "services/zero", "run", script], ROOT, True)]


def test_zero_wrapper_defaults_to_the_test_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no script named, the gate runs the `test` script."""
    commands: list[list[str]] = []

    def record(command, **_kwargs):
        """Record the npm command without starting it."""
        commands.append(command)

    monkeypatch.setattr(wrapper.subprocess, "run", record)
    wrapper.run_tests()
    assert commands == [["npm", "--prefix", "services/zero", "run", "test"]]


def test_zero_wrapper_lets_an_npm_failure_fail_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing npm run propagates so the gate stops the push."""

    def fail(*_args, **_kwargs):
        """Simulate a failing test subprocess."""
        raise RuntimeError("npm failed")

    monkeypatch.setattr(wrapper.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="npm failed"):
        wrapper.run_tests()
