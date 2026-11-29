"""`infra/zero/bootstrap.py`: production's first-time publication bootstrap, and the
local path `mise run dev:zero` takes through the same renderer."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_api.db import zero_publication

DOCUMENT = {
    "publication": "ge_display",
    "zero_server_db_login": "zero@example.iam",
    "server_reads": [{"table": "users", "columns": ["user_id", "permissions"]}],
    "tables": [{"table": "tasks", "columns": ["id", "name"]}],
}
# Written out from bootstrap.sql and its generated block, not read back from the code.
PRODUCTION = "\n".join(
    [
        "-- Run as the migrator through the application's Cloud SQL connector after"
        " migrations.",
        "-- psql variables zero_user and database_name identify the dedicated IAM"
        " runtime role.",
        "BEGIN;",
        'ALTER ROLE "zero@example.iam" WITH REPLICATION;',
        'GRANT CONNECT, CREATE ON DATABASE "ge" TO "zero@example.iam";',
        'GRANT USAGE ON SCHEMA public TO "zero@example.iam";',
        "-- The publication and its column grants come from"
        " services/zero/publication.json (bootstrap.py).",
        'CREATE PUBLICATION "ge_display";',
        'GRANT SELECT ("id", "name") ON "tasks" TO "zero@example.iam";',
        'GRANT SELECT ("user_id", "permissions") ON "users" TO "zero@example.iam";',
        'ALTER PUBLICATION "ge_display" SET TABLE "tasks" ("id", "name");',
        "GRANT SELECT (name, generation) ON public.zero_publication_revisions"
        ' TO "zero@example.iam";',
        "INSERT INTO public.zero_publication_revisions (name, generation)"
        " VALUES ('ge_display', 1) ON CONFLICT (name) DO UPDATE"
        " SET generation = zero_publication_revisions.generation + 1;",
        "SELECT pg_notify('ge_zero_publication_changed', 'ge_display');",
        "COMMIT;",
    ]
)


def _load_bootstrap(monkeypatch: pytest.MonkeyPatch):
    """The bootstrap script, loaded from its file, reading the small document above."""
    monkeypatch.setattr(zero_publication, "load_document", lambda: DOCUMENT)
    path = Path(__file__).parents[3] / "infra" / "zero" / "bootstrap.py"
    spec = importlib.util.spec_from_file_location("ge_test_zero_bootstrap", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_production_bootstrap_runs_todays_statements_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local split leaves production's script as it was: same lines, same order."""
    bootstrap = _load_bootstrap(monkeypatch)

    assert bootstrap.bootstrap_sql("zero@example.iam", "ge") == PRODUCTION


def test_the_local_bootstrap_leaves_out_only_the_replication_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ge` may alter no role and zero-cache replicates as `ge`, so the local rendering
    drops the `ALTER ROLE` line and keeps every other one."""
    bootstrap = _load_bootstrap(monkeypatch)
    expected = PRODUCTION.replace(
        'ALTER ROLE "zero@example.iam" WITH REPLICATION;\n', ""
    )

    rendered = bootstrap.bootstrap_sql(
        "zero@example.iam", "ge", grant_replication=False
    )

    assert rendered == expected


async def test_production_bootstrap_still_needs_the_cloud_sql_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`main()` keeps refusing a database it would not reach through the connector."""
    bootstrap = _load_bootstrap(monkeypatch)
    monkeypatch.setattr(
        bootstrap, "get_api_settings", lambda: SimpleNamespace(cloud_sql_instance=None)
    )

    with pytest.raises(ValueError, match="GE_API_CLOUD_SQL_INSTANCE is required"):
        await bootstrap.main("zero@example.iam")
