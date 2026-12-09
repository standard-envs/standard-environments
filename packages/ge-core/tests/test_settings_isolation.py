"""Operator dotenv files cannot influence hermetic tests."""

import os
import runpy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from pydantic_settings import BaseSettings

from ge_api.settings import ApiSettings, get_api_settings
from ge_core.config import Settings
from ge_worker.settings import WorkerSettings, get_worker_settings


@pytest.fixture(autouse=True)
def _root_isolation():
    """Apply the root conftest isolation these settings tests exercise."""
    configure = runpy.run_path(
        str(Path(__file__).resolve().parents[3] / "conftest.py")
    )["_configure_dotenv_isolation"]
    cleanup = []
    config = SimpleNamespace(
        option=SimpleNamespace(markexpr="not live"),
        stash=pytest.Stash(),
        add_cleanup=cleanup.append,
    )
    configure(config)
    yield
    for callback in reversed(cleanup):
        callback()


def test_implicit_operator_dotenv_is_not_loaded(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GE_DATA_DIR", raising=False)
    (tmp_path / ".env").write_text("GE_DATA_DIR=/operator-data\n")
    assert Settings().data_dir != Path("/operator-data")


def test_fixture_dotenv_can_be_loaded_explicitly(tmp_path, monkeypatch):
    monkeypatch.delenv("GE_DATA_DIR", raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"GE_DATA_DIR={tmp_path}/fixture-data\n")
    assert Settings(_env_file=dotenv).data_dir == tmp_path / "fixture-data"


def test_hermetic_setup_preserves_lowercase_environment_label(monkeypatch):
    """An explicit nonlocal process label survives hermetic pytest setup."""
    monkeypatch.delenv("GE_ENVIRONMENT_NAME", raising=False)
    monkeypatch.setenv("ge_environment_name", "production")
    configure = runpy.run_path(
        str(Path(__file__).resolve().parents[3] / "conftest.py")
    )["_configure_dotenv_isolation"]
    cleanup = []
    config = SimpleNamespace(
        option=SimpleNamespace(markexpr="not live"),
        stash=pytest.Stash(),
        add_cleanup=cleanup.append,
    )
    try:
        configure(config)
        assert os.environ.get("GE_ENVIRONMENT_NAME") is None
        with pytest.raises(ValidationError, match="dev_header identity is local-only"):
            Settings(_env_file=None)
    finally:
        for callback in reversed(cleanup):
            callback()


def test_live_mode_without_a_label_refuses_dev_header(monkeypatch):
    """A live selection with no label cannot inherit the local opt-in."""
    for key in list(os.environ):
        if key.casefold() == "ge_environment_name":
            monkeypatch.delenv(key, raising=False)
    configure = runpy.run_path(
        str(Path(__file__).resolve().parents[3] / "conftest.py")
    )["_configure_dotenv_isolation"]
    cleanup = []
    config = SimpleNamespace(
        option=SimpleNamespace(markexpr="live"),
        stash=pytest.Stash(),
        add_cleanup=cleanup.append,
    )
    configure(config)
    try:
        with pytest.raises(ValidationError, match="explicit GE_ENVIRONMENT_NAME=local"):
            Settings(_env_file=None, identity={"backend": "dev_header"})
    finally:
        for callback in reversed(cleanup):
            callback()


@pytest.fixture
def operator_dotenv(tmp_path, monkeypatch):
    """A tmp cwd with no GE_* env, each settings class at `.env`, empty caches."""
    for key in [key for key in os.environ if key.casefold().startswith("ge_")]:
        monkeypatch.delenv(key)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.chdir(tmp_path)
    for settings in (Settings, ApiSettings, WorkerSettings):
        monkeypatch.setitem(settings.model_config, "env_file", ".env")
    previous_umask = os.umask(0o022)
    get_api_settings.cache_clear()
    get_worker_settings.cache_clear()
    yield tmp_path
    get_api_settings.cache_clear()
    get_worker_settings.cache_clear()
    os.umask(previous_umask)


def _from_fixture_env(settings: type[BaseSettings]) -> Any:
    """Build `settings` from `fixture.env`, the way a test passes an explicit dotenv."""
    return settings(_env_file="fixture.env")


def _configure_collection(request, markexpr):
    """Run the root conftest's `pytest_configure` for a run selecting `markexpr`."""
    # Review note (shown invalid): the old child pytest ran with plugin autoload off,
    # so it never pinned `tryfirst` or import order; its `ge_api.main` import read
    # settings only through `get_api_settings()` (create_app), asserted by the tests
    # below in the same state.
    root = Path(__file__).resolve().parents[3]
    namespace = runpy.run_path(str(root / "conftest.py"))
    config = SimpleNamespace(
        option=SimpleNamespace(markexpr=markexpr),
        stash=pytest.Stash(),
        add_cleanup=request.addfinalizer,
    )
    namespace["pytest_configure"](config)
    return namespace, config


def test_collection_ignores_invalid_operator_dotenv(request, operator_dotenv):
    """The hook nulls each settings class's dotenv, so collection reads defaults."""
    (operator_dotenv / "fixture.env").write_text(
        "GE_API_DATABASE_POOL_SIZE=17\n"
        "GE_WORKER_MAX_ATTEMPTS=37\n"
        "GE_DATA_DIR=/fixture-data\n"
    )
    (operator_dotenv / ".env").write_text(
        "GE_API_DATABASE_POOL_SIZE=invalid\n"
        "GE_WORKER_MAX_ATTEMPTS=invalid\n"
        "GE_DATA_DIR=/operator-data\n"
    )
    _configure_collection(
        request, "not docker and not harbor and not apex and not gcs and not live"
    )
    assert get_api_settings().database_pool_size == 10
    assert Settings().data_dir.as_posix() != "/operator-data"
    assert WorkerSettings().max_attempts == 3
    assert _from_fixture_env(ApiSettings).database_pool_size == 17
    assert _from_fixture_env(WorkerSettings).max_attempts == 37
    assert _from_fixture_env(Settings).data_dir.as_posix() == "/fixture-data"


def test_selected_live_mode_reads_dotenv_during_collection(
    request, operator_dotenv, monkeypatch
):
    """Live pytest keeps the operator's nonlocal dotenv label and overrides."""
    oidc = (
        "GE_IDENTITY__BACKEND=oidc\n"
        "GE_IDENTITY__WORKOS_CLIENT_ID=client_test\n"
        "GE_IDENTITY__OIDC_ISSUER=https://workos.example\n"
    )
    (operator_dotenv / "fixture.env").write_text(
        "GE_ENVIRONMENT_NAME=staging\n"
        "GE_API_DATABASE_POOL_SIZE=19\n"
        "GE_WORKER_MAX_ATTEMPTS=39\n"
        "GE_DATA_DIR=/fixture-data\n" + oidc
    )
    (operator_dotenv / ".env").write_text(
        "GE_ENVIRONMENT_NAME=prod\n"
        "GE_API_DATABASE_POOL_SIZE=17\n"
        "GE_WORKER_MAX_ATTEMPTS=37\n"
        "GE_DATA_DIR=/operator-data\n" + oidc
    )
    namespace, config = _configure_collection(request, "live")
    assert get_api_settings().database_pool_size == 17
    assert Settings().environment_name == "prod"
    assert Settings().data_dir.as_posix() == "/operator-data"
    assert WorkerSettings().max_attempts == 37
    # Per test: the autouse fixture's body keeps the dotenv for a live marker only.
    isolate = namespace["_isolate_implicit_dotenv"].__wrapped__
    marked = SimpleNamespace(get_closest_marker=lambda name: name == "live" or None)
    unmarked = SimpleNamespace(get_closest_marker=lambda name: None)
    isolate(SimpleNamespace(node=unmarked, config=config), monkeypatch)
    assert WorkerSettings().max_attempts == 3
    isolate(SimpleNamespace(node=marked, config=config), monkeypatch)
    assert ApiSettings().database_pool_size == 17
    assert Settings().environment_name == "prod"
    assert Settings().data_dir.as_posix() == "/operator-data"
    assert WorkerSettings().max_attempts == 37
    assert _from_fixture_env(ApiSettings).database_pool_size == 19
    assert _from_fixture_env(WorkerSettings).max_attempts == 39
    assert _from_fixture_env(Settings).environment_name == "staging"
    assert _from_fixture_env(Settings).data_dir.as_posix() == "/fixture-data"


@pytest.mark.parametrize(
    ("marker_expression", "allows_dotenv"),
    [
        ("not docker and not harbor and not apex and not gcs and not live", False),
        ("not docker", False),
        ("not (docker or harbor or apex or gcs or live)", False),
        ("docker", True),
        ("harbor", True),
        ("apex", True),
        ("gcs", True),
        ("live", True),
        ("not (not gcs)", True),
        ("live and not docker", True),
        ("not live and smoke", False),
        ("live or smoke", True),
        ("liveness", False),
        ("", True),
    ],
)
def test_collection_dotenv_marker_selection(request, marker_expression, allows_dotenv):
    """The root conftest lets a live marker select the operator dotenv."""
    root_conftest = Path(__file__).resolve().parents[3] / "conftest.py"
    selects = runpy.run_path(str(root_conftest))["_selects_live_dotenv"]
    assert selects(marker_expression) is allows_dotenv


def test_a_hermetic_test_reaches_no_docker_daemon():
    """A test not marked `docker` fails a docker call at once, whatever this
    machine's engine is doing, instead of waiting on it."""
    host = os.environ.get("DOCKER_HOST", "")
    assert host.startswith("unix://")
    assert not Path(host.removeprefix("unix://")).exists()
