"""Operator dotenv files cannot influence hermetic tests."""

import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from ge_core.config import Settings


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


def _run_isolated_pytest(tmp_path, source, dotenv, *args):
    repo = Path(__file__).resolve().parents[3]
    shutil.copyfile(repo / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / ".env").write_text(dotenv)
    (tmp_path / "test_collection.py").write_text(source)
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\n"
        "addopts = -m 'not docker and not harbor and not apex "
        "and not gcs and not live'\n"
        "markers =\n    docker\n    harbor\n    apex\n    gcs\n    live\n"
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GE_", "PYTEST_"))
    }
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            "pytest.ini",
            "--confcutdir",
            str(tmp_path),
            "-p",
            "no:cacheprovider",
            "-q",
            *args,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        # A hang guard, not a speed check: the child imports the whole app, which took
        # 13.6 s with every core busy and failed the 30 s limit twice under the gate.
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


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


def test_collection_ignores_invalid_operator_dotenv(tmp_path):
    (tmp_path / "fixture.env").write_text(
        "GE_API_DATABASE_POOL_SIZE=17\n"
        "GE_WORKER_MAX_ATTEMPTS=37\n"
        "GE_DATA_DIR=/fixture-data\n"
    )
    output = _run_isolated_pytest(
        tmp_path,
        "from ge_api.main import fastapi_app\n"
        "from ge_api.settings import PRODUCT_NAME, ApiSettings, get_api_settings\n"
        "from ge_core.config import Settings\n"
        "from ge_worker.settings import WorkerSettings\n"
        "assert get_api_settings().database_pool_size == 10\n"
        "assert Settings().data_dir.as_posix() != '/operator-data'\n"
        "assert WorkerSettings().max_attempts == 3\n"
        "assert ApiSettings(_env_file='fixture.env').database_pool_size == 17\n"
        "assert WorkerSettings(_env_file='fixture.env').max_attempts == 37\n"
        "assert Settings(_env_file='fixture.env').data_dir.as_posix() "
        "== '/fixture-data'\n"
        # Review note: the title reads PRODUCT_NAME on purpose; test_product_name.py
        # pins the literal spelling, so a rename edits one test, not this isolation one.
        "def test_imported_app():\n"
        "    assert fastapi_app.title == f'{PRODUCT_NAME} API'\n",
        "GE_API_DATABASE_POOL_SIZE=invalid\n"
        "GE_WORKER_MAX_ATTEMPTS=invalid\n"
        "GE_DATA_DIR=/operator-data\n",
    )
    assert "1 passed" in output


def test_selected_live_mode_reads_dotenv_during_collection(tmp_path):
    """Live pytest keeps the operator's nonlocal dotenv label and overrides."""
    oidc = (
        "GE_IDENTITY__BACKEND=oidc\n"
        "GE_IDENTITY__WORKOS_CLIENT_ID=client_test\n"
        "GE_IDENTITY__OIDC_ISSUER=https://workos.example\n"
    )
    (tmp_path / "fixture.env").write_text(
        "GE_ENVIRONMENT_NAME=staging\n"
        "GE_API_DATABASE_POOL_SIZE=19\n"
        "GE_WORKER_MAX_ATTEMPTS=39\n"
        "GE_DATA_DIR=/fixture-data\n" + oidc
    )
    output = _run_isolated_pytest(
        tmp_path,
        "import pytest\n"
        "from ge_api.main import fastapi_app\n"
        "from ge_api.settings import ApiSettings, get_api_settings\n"
        "from ge_core.config import Settings\n"
        "from ge_worker.settings import WorkerSettings\n"
        "assert get_api_settings().database_pool_size == 17\n"
        "assert Settings().environment_name == 'prod'\n"
        "assert Settings().data_dir.as_posix() == '/operator-data'\n"
        "assert WorkerSettings().max_attempts == 37\n"
        "@pytest.mark.live\n"
        "def test_live_settings():\n"
        "    assert ApiSettings().database_pool_size == 17\n"
        "    assert Settings().environment_name == 'prod'\n"
        "    assert Settings().data_dir.as_posix() == '/operator-data'\n"
        "    assert WorkerSettings().max_attempts == 37\n"
        "    assert ApiSettings(_env_file='fixture.env').database_pool_size == 19\n"
        "    assert WorkerSettings(_env_file='fixture.env').max_attempts == 39\n"
        "    assert Settings(_env_file='fixture.env').environment_name == 'staging'\n"
        "    assert Settings(_env_file='fixture.env').data_dir.as_posix() "
        "== '/fixture-data'\n",
        "GE_ENVIRONMENT_NAME=prod\n"
        "GE_API_DATABASE_POOL_SIZE=17\n"
        "GE_WORKER_MAX_ATTEMPTS=37\n"
        "GE_DATA_DIR=/operator-data\n" + oidc,
        "-m",
        "live",
    )
    assert "1 passed" in output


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
