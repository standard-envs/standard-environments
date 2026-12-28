"""Cross-suite isolation for process-wide and destructive test resources."""

# isort: off
# First, so litellm's load_dotenv() is disarmed before anything imports litellm.
from ge_core.pytest_isolation import LIVE_MARKERS as _LIVE_MARKERS
from ge_core.pytest_isolation import (  # noqa: F401
    fresh_runner_snapshot,
    isolated_data_dir,
    isolated_docker,
)

# isort: on
import ast
import gc
import os
import re
import signal

import pytest
from _pytest.mark.expression import IDENT_PREFIX, Scanner, expression

from ge_api.testing import (  # noqa: F401 -- the autouse fixtures run for every suite
    credential_guard,
    forget_fastapi_callables,
)
from ge_core.harbor.provider_liveness import (
    _reset_docker_client_environment_for_testing,
)

_WORKER_SUFFIX_ENV = "GE_TEST_WORKER_SUFFIX"
_DOTENV_DEFAULTS = pytest.StashKey[dict]()


def _selects_live_dotenv(markexpr: str) -> bool:
    """Recognize positive live markers using pytest's own expression grammar."""
    if not markexpr:
        return True

    def positive_live(node: ast.AST, negated: bool = False) -> bool:
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return positive_live(node.operand, not negated)
        if isinstance(node, ast.Name):
            return not negated and node.id.removeprefix(IDENT_PREFIX) in _LIVE_MARKERS
        return any(
            positive_live(child, negated) for child in ast.iter_child_nodes(node)
        )

    try:
        # pytest's private API: 9.2 returns the names too, so recheck this on a pytest bump.
        tree, _ = expression(Scanner(markexpr))
        return positive_live(tree)
    except SyntaxError as exc:
        raise pytest.UsageError(f"invalid marker expression: {markexpr!r}") from exc


def _configure_dotenv_isolation(config: pytest.Config) -> None:
    """Isolate hermetic settings and opt test fixtures into development identity."""
    from ge_api.settings import ApiSettings
    from ge_core.config import Settings
    from ge_worker.settings import WorkerSettings

    defaults = {
        settings: settings.model_config.get("env_file")
        for settings in (Settings, ApiSettings, WorkerSettings)
    }
    config.stash[_DOTENV_DEFAULTS] = defaults
    if _selects_live_dotenv(config.option.markexpr):
        return
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    if not any(key.casefold() == "ge_environment_name" for key in os.environ):
        patch.setenv("GE_ENVIRONMENT_NAME", "local")
    for settings in defaults:
        patch.setitem(settings.model_config, "env_file", None)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Isolate collection settings and give each xdist worker a stable suffix; its
    database is recreated only by a suite that asks for one."""
    # A host umask of 002 makes fixtures group-writable; artifact checks refuse those.
    os.umask(0o022)
    _configure_dotenv_isolation(config)
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker or worker == "master":
        os.environ.pop(_WORKER_SUFFIX_ENV, None)
        return
    if re.fullmatch(r"gw\d+", worker) is None:
        raise pytest.UsageError(f"unsafe xdist worker identity: {worker!r}")
    os.environ[_WORKER_SUFFIX_ENV] = f"_{worker}"


def pytest_collection_finish(session: pytest.Session) -> None:
    """Freeze what collection left alive, so each test's collection in
    `forget_fastapi_callables` scans only what tests made since."""
    gc.collect()
    gc.freeze()


@pytest.fixture(autouse=True)
def _reset_process_docker_client_environment():
    _reset_docker_client_environment_for_testing()
    yield
    _reset_docker_client_environment_for_testing()


@pytest.fixture(autouse=True)
def _isolate_implicit_dotenv(request, monkeypatch):
    """Hermetic tests opt into fixture dotenv files; live gates keep operator config."""
    live = any(request.node.get_closest_marker(marker) for marker in _LIVE_MARKERS)
    for settings, env_file in request.config.stash[_DOTENV_DEFAULTS].items():
        monkeypatch.setitem(
            settings.model_config, "env_file", env_file if live else None
        )


@pytest.fixture(autouse=True)
def _restore_signal_handlers():
    """A test that runs a supervisor in-process (harbor_process.main) must not leave
    its SIGINT forwarding on the xdist worker for the next test file."""
    signals = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
    saved = {signum: signal.getsignal(signum) for signum in signals}
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    yield
    for signum, handler in saved.items():
        if handler is not None:
            signal.signal(signum, handler)
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
