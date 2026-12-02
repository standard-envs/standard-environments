"""Merges publish the Zero schema's tables; a failure never blocks a release."""

import importlib.util
import json
from pathlib import Path

import pytest
import sqlalchemy as sa

from ge_api.db import zero_publication

#: Stands in for the Zero server's login: a predefined non-superuser role every cluster
#: has, so column grants are testable without an administrator creating one.
GRANTEE = "pg_signal_backend"
PUBLICATION = "ge_zero_rollout_test"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate.py"

# The publication production had on 2026-10-21 (before analysis files, #1141), less the
# grant, epoch and comparison tables the schema has since dropped.
BEFORE_ANALYSIS_FILES = """
CREATE PUBLICATION {name} FOR TABLE
 users (user_id,display_scrub_generation),
 tasks (task_id,org,name,version,digest,state,visibility),
 trials (trial_id,job_id,task_id,trial_name,task_name,agent_name,model_name,
  started_at,finished_at,exception_type),
 job_submissions (job_id,task_id,kind,status,submitted_at,started_at,finished_at),
 run_groups (group_id,selected_task_count,total_task_count,planned_trial_count,
  cancel_requested_at,created_at),
 task_display_projections,
 trial_display_projections
"""


@pytest.fixture
def zero_connection(migrated_database: str):
    """A migrated database in a rolled-back transaction, holding the old publication."""
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    with engine.connect() as connection:
        transaction = connection.begin()
        connection.execute(sa.text(BEFORE_ANALYSIS_FILES.format(name=PUBLICATION)))
        yield connection
        transaction.rollback()
    engine.dispose()


def document() -> dict:
    """The committed list, aimed at the test publication and the stand-in login."""
    return {
        **zero_publication.load_document(),
        "publication": PUBLICATION,
        "zero_server_db_login": GRANTEE,
    }


def test_a_table_the_schema_gained_is_published_and_granted(zero_connection) -> None:
    """The 2026-10-24 outage, a table in the schema and not the publication: one the
    list gained (`campaign_keys` here) is published with its columns and granted."""
    assert "campaign_keys" not in zero_publication.published(
        zero_connection, PUBLICATION
    )
    zero_publication.converge(zero_connection, document())
    published = zero_publication.published(zero_connection, PUBLICATION)
    assert published["campaign_keys"] == ["campaign_id", "key"]
    granted = {
        column
        for (column,) in zero_connection.execute(
            sa.text(
                "SELECT attname FROM pg_attribute"
                " WHERE attrelid = 'campaign_keys'::regclass "
                "AND attnum > 0 AND NOT attisdropped "
                "AND has_column_privilege(:login, 'campaign_keys', attname, 'SELECT')"
            ),
            {"login": GRANTEE},
        )
    }
    assert granted == set(published["campaign_keys"])


def test_the_login_reads_a_viewers_list_that_no_browser_is_sent(
    zero_connection,
) -> None:
    """Converging twice keeps the server's read of `users.permissions` and publishes of
    an account only its id, name, role and counters; an email stays unreadable."""
    for _ in range(2):
        zero_publication.converge(zero_connection, document())
        readable = {
            column: zero_connection.scalar(
                sa.text(
                    "SELECT has_column_privilege(:login, 'users', :column, 'SELECT')"
                ),
                {"login": GRANTEE, "column": column},
            )
            for column in ("user_id", "permissions", "email")
        }
        assert readable == {"user_id": True, "permissions": True, "email": False}
    published = zero_publication.published(zero_connection, PUBLICATION)
    assert published["users"] == [
        "display_name",
        "display_scrub_generation",
        "permissions_generation",
        "role",
        "user_id",
    ]


def test_the_servers_own_read_is_granted_from_the_committed_list() -> None:
    """The release converges only when publication.json changes (migrate-database.yml),
    so the list read is granted from that file and from nowhere else."""
    committed = zero_publication.load_document()
    assert committed["server_reads"] == [
        {"table": "users", "columns": ["user_id", "permissions", "role"]}
    ]
    grant = 'GRANT SELECT ("user_id", "permissions", "role") ON "users" TO "zero"'
    assert grant in zero_publication.grant_statements(committed, "zero")
    unlisted = {**committed, "server_reads": []}
    assert grant not in zero_publication.grant_statements(unlisted, "zero")


def test_the_login_is_granted_a_persons_published_name_and_role() -> None:
    """`people.names` reads `users.display_name` and `role` from the replica, so the
    published tables must grant both to the Zero login."""
    document = zero_publication.load_document()
    document["server_reads"] = []
    grants = zero_publication.grant_statements(document, "zero")
    (users,) = [grant for grant in grants if ' ON "users" ' in grant]
    for column in ('"display_name"', '"role"'):
        assert column in users, column


def test_published_columns_are_the_client_columns_only(zero_connection) -> None:
    """The projection tables were whole-table; only the client's columns stay."""
    zero_publication.converge(zero_connection, document())
    wanted = {t["table"]: t["columns"] for t in document()["tables"]}
    assert zero_publication.published(zero_connection, PUBLICATION) == wanted


def test_a_second_run_changes_nothing(zero_connection) -> None:
    """An unchanged list issues no ALTER, so a no-op merge never churns the replica."""
    zero_publication.converge(zero_connection, document())
    statements: list[str] = []
    sa.event.listen(
        zero_connection,
        "before_cursor_execute",
        lambda conn, cursor, statement, *rest: statements.append(statement),
    )
    result = zero_publication.converge(zero_connection, document())
    assert "already lists" in result
    assert not [s for s in statements if "ALTER PUBLICATION" in s]


def test_without_the_publication_it_skips(zero_connection) -> None:
    """Local and test databases, and production before bootstrap, lack a publication."""
    result = zero_publication.converge(
        zero_connection, {**document(), "publication": "ge_no_such_publication"}
    )
    assert result.startswith("skipped")


def test_a_listed_column_no_table_has_fails_loudly(zero_connection) -> None:
    """schema.ts naming a column no migration creates is refused, not published."""
    broken = document()
    broken["tables"][0]["columns"].append("no_such_column")
    with pytest.raises(sa.exc.ProgrammingError):
        zero_publication.converge(zero_connection, broken)


def test_a_missing_login_role_fails_loudly(zero_connection) -> None:
    """The migrate entrypoint turns this into a warning; converge must not hide it."""
    with pytest.raises(RuntimeError, match="does not exist"):
        zero_publication.converge(
            zero_connection, {**document(), "zero_server_db_login": "ge_no_such_login"}
        )


def test_the_committed_list_matches_the_migrated_schema(zero_connection) -> None:
    """Every table and column in publication.json exists after Alembic runs to head."""
    for item in zero_publication.load_document()["tables"]:
        have = {
            column
            for (column,) in zero_connection.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :t"
                ),
                {"t": item["table"]},
            )
        }
        assert set(item["columns"]) <= have, item["table"]


def test_a_converge_failure_warns_and_the_migration_still_succeeds(
    monkeypatch, capsys
) -> None:
    """A missing login role is a warning; the job succeeds and the next run retries."""
    spec = importlib.util.spec_from_file_location("migrate_script", SCRIPT)
    migrate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migrate)

    def refuse(connection, *args, **kwargs):
        """Fail the way converge does when the Zero server's login is not a role."""
        raise RuntimeError("database role ge-dev-zero@x.iam does not exist")

    class Engine:
        """A stand-in engine; nothing here reaches a database."""

        def begin(self):
            """A connection scope that holds nothing."""
            from contextlib import nullcontext

            return nullcontext(object())

        def dispose(self) -> None:
            """Nothing to release."""

    monkeypatch.setattr(zero_publication, "converge", refuse)
    monkeypatch.setattr(migrate.sa, "create_engine", lambda url: Engine())
    migrate.converge_zero_publication("postgresql+asyncpg://m@/ge")
    out = capsys.readouterr().out
    assert out.startswith("::warning title=Zero publication not converged::")
    assert "ge-dev-zero@x.iam does not exist" in out


def test_a_campaign_publishes_its_named_columns_only() -> None:
    """A user id, a replay key and the setup document never reach a browser."""
    tables = {
        item["table"]: set(item["columns"])
        for item in zero_publication.load_document()["tables"]
    }
    assert tables["campaign_tasks"] == {
        "campaign_id",
        "task_id",
        "ordinal",
        "task_name",
        "state",
        "contributor_ref",
        "contributor_label",
        "job_id",
        "trial_id",
        "reward",
        "return_count",
        "last_failure",
        "finished_at",
        "updated_at",
    }
    assert not tables["campaigns"] & {"started_by", "setup", "config_digest"}


def test_publication_json_is_valid_json_with_the_login() -> None:
    """The login is named once, beside the list."""
    data = json.loads(zero_publication.PUBLICATION_FILE.read_text())
    assert data["zero_server_db_login"].endswith(".iam")


def test_the_migrate_url_production_builds_reaches_converge(
    migrated_database: str, capsys
) -> None:
    """migrate-database.yml builds a postgresql+asyncpg URL; converge must run on it."""
    spec = importlib.util.spec_from_file_location("migrate_script", SCRIPT)
    migrate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migrate)
    assert migrated_database.startswith("postgresql+asyncpg://")
    migrate.converge_zero_publication(migrated_database)
    out = capsys.readouterr().out
    assert out.startswith("zero: "), out


def test_privileges_no_longer_listed_are_revoked(zero_connection) -> None:
    """A narrower list narrows the login: whole-table grants and dropped tables go."""
    listed_table = "trial_display_projections"
    zero_connection.execute(sa.text(f'GRANT SELECT ON {listed_table} TO "{GRANTEE}"'))
    zero_connection.execute(sa.text(f'GRANT SELECT ON trials TO "{GRANTEE}"'))
    zero_connection.execute(sa.text(f'GRANT SELECT ON alembic_version TO "{GRANTEE}"'))
    zero_publication.converge(zero_connection, document())
    listed = next(t for t in document()["tables"] if t["table"] == listed_table)

    def readable(table: str) -> set[str]:
        """The columns of `table` the Zero login can select."""
        return set(
            zero_connection.scalars(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :table "
                    "AND has_column_privilege(:role, :table, column_name, 'SELECT')"
                ),
                {"role": GRANTEE, "table": table},
            )
        )

    assert readable(listed_table) == set(listed["columns"])
    # `trials` left the list (2026-11-06): no page read it, so its grant goes too.
    assert not any(t["table"] == "trials" for t in document()["tables"])
    assert readable("trials") == set()
    assert not zero_connection.scalar(
        sa.text("SELECT has_table_privilege(:role, 'alembic_version', 'SELECT')"),
        {"role": GRANTEE},
    )
