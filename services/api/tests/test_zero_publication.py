"""Merges publish the Zero schema's tables; a failure never blocks a release."""

import importlib.util
import json
from pathlib import Path

from ge_api.db import zero_publication

#: Stands in for the Zero server's login: a predefined non-superuser role every cluster
#: has, so column grants are testable without an administrator creating one.
GRANTEE = "pg_signal_backend"
PUBLICATION = "ge_zero_rollout_test"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate.py"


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
        {"table": "users", "columns": ["user_id", "permissions", "role", "email"]}
    ]
    columns = '"user_id", "permissions", "role", "email"'
    grant = f'GRANT SELECT ({columns}) ON "users" TO "zero"'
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
    """A user id and replay key never reach a browser; the keyed row carries its
    setup."""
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
    assert tables["campaigns"] == {
        "campaign_id",
        "claimed_count",
        "completed_at",
        "config_digest",
        "contributor_count",
        "created_at",
        "custom_benchmark_id",
        "dataset_id",
        "ended_at",
        "finished_count",
        "fired_at",
        "harness",
        "harness_version",
        "model",
        "provider",
        "publish_error",
        "published_at",
        "reasoning_effort",
        "running_count",
        "score_so_far",
        "setup",
        "starter_may_end",
        "status",
        "task_total",
        "updated_at",
    }
    assert tables["campaign_viewers"] == {
        "campaign_id",
        "contributor_ref",
        "group_ids",
        "is_starter",
        "user_id",
    }


def test_publication_json_is_valid_json_with_the_login() -> None:
    """The login is named once, beside the list."""
    data = json.loads(zero_publication.PUBLICATION_FILE.read_text())
    assert data["zero_server_db_login"].endswith(".iam")


def test_repo_imports_publish_named_columns_only() -> None:
    """Internal manifest, scan and review payloads never leave PostgreSQL."""
    tables = {
        item["table"]: set(item["columns"])
        for item in zero_publication.load_document()["tables"]
    }
    assert tables["repo_imports"] == {
        "import_id",
        "source_id",
        "manifest_path",
        "commit_sha",
        "state",
        "reason",
        "created_at",
        "finished_at",
    }
    assert tables["repo_import_tasks"] == {
        "import_id",
        "path",
        "state",
        "task_id",
        "trusted",
        "reason",
        "has_review_snapshot",
    }
    assert "repo_import_trees" not in tables
    assert "repo_blob_objects" not in tables
