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




