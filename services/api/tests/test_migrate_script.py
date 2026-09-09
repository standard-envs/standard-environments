"""`mise run migrate` picks the migrator identity instead of failing as the runtime."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate.py"
RUNTIME = "postgresql+asyncpg://ge-dev-runtime%40proj.iam@/ge?host=%2Ftmp%2Fge-runtime.x%2Fproj%3Aus-east1%3Age-dev-pg"
# The shape `ps -axo command` printed for the live proxies on 2026-09-09.
PS_LINES = [
    "/usr/bin/cloud-sql-proxy --unix-socket /tmp/ge-runtime.ofzXCI --auto-iam-authn "
    "--impersonate-service-account ge-dev-runtime@proj.iam.gserviceaccount.com "
    "proj:us-east1:ge-dev-pg",
    "/usr/bin/cloud-sql-proxy --unix-socket /tmp/ge-migrate.W1PgQL --auto-iam-authn "
    "--impersonate-service-account ge-dev-migrator@proj.iam.gserviceaccount.com "
    "proj:us-east1:ge-dev-pg",
    "bash -c set -o pipefail",
]


def _load():
    spec = importlib.util.spec_from_file_location("migrate_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_an_explicit_migrator_url_wins():
    migrate = _load()
    url, source = migrate.choose_database_url(
        {"GE_MIGRATE_DATABASE_URL": "postgresql+asyncpg://m@/ge"}, PS_LINES, RUNTIME
    )
    assert (url, source) == ("postgresql+asyncpg://m@/ge", "GE_MIGRATE_DATABASE_URL")


def test_a_running_migrator_proxy_is_discovered_from_the_process_list():
    migrate = _load()
    url, source = migrate.choose_database_url({}, PS_LINES, RUNTIME)
    assert source == "running migrator proxy"
    assert url == (
        "postgresql+asyncpg://ge-dev-migrator%40proj.iam@/ge"
        "?host=%2Ftmp%2Fge-migrate.W1PgQL%2Fproj%3Aus-east1%3Age-dev-pg"
    )


def test_without_a_migrator_the_runtime_url_is_used_and_the_refusal_says_what_to_do():
    migrate = _load()
    url, source = migrate.choose_database_url({}, PS_LINES[:1], RUNTIME)
    assert (url, source) == (RUNTIME, "GE_API_DATABASE_URL")
    message = migrate.refusal("ge-dev-runtime@proj.iam")
    assert "ge-dev-runtime@proj.iam cannot create tables" in message
    assert "control-plane:db:proxy" in message and "GE_MIGRATE_DATABASE_URL" in message
