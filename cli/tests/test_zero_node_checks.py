"""Check the Zero node gate's database isolation and source boundary."""

from __future__ import annotations

import importlib.util
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "run_zero_tests", ROOT / "scripts/run_zero_tests.py"
)
assert SPEC and SPEC.loader
wrapper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wrapper)


@pytest.mark.parametrize("script", ["test", "test:coverage"])
def test_zero_wrapper_uses_owned_database_and_restores_environment(
    monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    """The named npm script receives the temporary URL while cleanup always runs."""
    from ge_api import testing

    calls: list[object] = []

    @contextmanager
    def database(dsn: str, *, purpose: str):
        """Record database creation and disposal around the subprocess."""
        calls.append((dsn, purpose, os.environ["GE_API_CLOUD_SQL_INSTANCE"]))
        try:
            yield "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_isolated"
        finally:
            calls.append("dropped")

    def run(command, *, cwd, env, check):
        """Capture the child command and its isolated environment."""
        calls.append(
            (
                command,
                cwd,
                env["ZERO_TEST_DATABASE_URL"],
                env["GE_API_CLOUD_SQL_INSTANCE"],
                check,
            )
        )

    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL", "postgresql+asyncpg://ge:ge@localhost/ge_test_owned"
    )
    monkeypatch.setenv("GE_API_CLOUD_SQL_INSTANCE", "original")
    monkeypatch.setattr(testing, "temporary_migrated_database", database)
    monkeypatch.setattr(wrapper.subprocess, "run", run)
    wrapper.run_tests(script)
    assert calls == [
        ("postgresql+asyncpg://ge:ge@localhost/ge_test_owned", "zero-node-gate", ""),
        (
            ["npm", "--prefix", "services/zero", "run", script],
            ROOT,
            "postgresql://ge:ge@localhost:5432/ge_test_isolated",
            "",
            True,
        ),
        "dropped",
    ]
    assert os.environ["GE_API_CLOUD_SQL_INSTANCE"] == "original"


@pytest.mark.parametrize("worker", ["gw0", "gw9"])
def test_zero_wrapper_gives_each_lane_its_own_template_base(
    monkeypatch: pytest.MonkeyPatch, worker: str
) -> None:
    """A slot suffix keeps two Zero gates from renaming one migration template."""
    from ge_api import testing

    seen: list[tuple[str, str]] = []

    @contextmanager
    def database(dsn: str, *, purpose: str):
        """Record the base URL the gate asks to migrate."""
        seen.append((dsn, purpose))
        yield "postgresql://ge:ge@localhost/ge_test_owned"

    def run(*_args, **_kwargs):
        """Stand in for the npm test subprocess."""

    monkeypatch.delenv("GE_API_TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
    monkeypatch.setattr(testing, "temporary_migrated_database", database)
    monkeypatch.setattr(wrapper.subprocess, "run", run)
    wrapper.run_tests()
    assert seen == [
        (
            f"postgresql+asyncpg://ge:ge@localhost:5432/ge_test_zero_gate_{worker}",
            "zero-node-gate",
        )
    ]


def test_zero_wrapper_rejects_an_unsafe_lane_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker id other than gwN is refused before a database name is built."""
    from ge_api import testing

    def database(dsn: str, *, purpose: str):
        """A reached database means the bad identity was accepted."""
        raise AssertionError(dsn)

    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL", "postgresql://ge:ge@localhost/ge_test_owned"
    )
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "../shared")
    monkeypatch.setattr(testing, "temporary_migrated_database", database)
    with pytest.raises(ValueError, match="gwN"):
        wrapper.run_tests()


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://ge:ge@example.com/ge_test_x",
        "postgresql://ge:ge@localhost/production",
        "postgresql://ge:ge@localhost/ge_test_owned?host=remote.example",
    ],
)
def test_zero_wrapper_rejects_nonlocal_or_nontest_database(
    monkeypatch: pytest.MonkeyPatch, dsn: str
) -> None:
    """Reject remote and non-test targets before importing database helpers."""
    monkeypatch.setenv("GE_API_TEST_DATABASE_URL", dsn)
    with pytest.raises(ValueError, match="local ge_test"):
        wrapper.run_tests()


def test_zero_wrapper_rejects_import_from_another_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already imported foreign helper cannot service a pushed-tree gate."""
    foreign = ModuleType("ge_api")
    foreign.testing = ModuleType("ge_api.testing")
    foreign.testing.__file__ = "/other-checkout/ge_api/testing.py"
    monkeypatch.setitem(sys.modules, "ge_api", foreign)
    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL", "postgresql://ge:ge@localhost/ge_test_owned"
    )
    with pytest.raises(RuntimeError, match="outside the pushed tree"):
        wrapper.run_tests()


def test_zero_wrapper_restores_environment_and_drops_database_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing npm test still drops its database and restores the environment."""
    from ge_api import testing

    dropped: list[bool] = []

    @contextmanager
    def database(dsn: str, *, purpose: str):
        """Record whether the failing test releases its database."""
        try:
            yield "postgresql://ge:ge@localhost/ge_test_owned"
        finally:
            dropped.append(True)

    def fail(*args, **kwargs):
        """Simulate a failing test subprocess."""
        raise RuntimeError("npm failed")

    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL", "postgresql://ge:ge@localhost/ge_test_owned"
    )
    monkeypatch.delenv("GE_API_CLOUD_SQL_INSTANCE", raising=False)
    monkeypatch.setattr(testing, "temporary_migrated_database", database)
    monkeypatch.setattr(wrapper.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="npm failed"):
        wrapper.run_tests()
    assert dropped == [True]
    assert "GE_API_CLOUD_SQL_INSTANCE" not in os.environ
