"""Merges publish the Zero schema's tables; a failure never blocks a release."""

import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_api.db import zero_publication

#: Stands in for the Zero server's login: a predefined non-superuser role every cluster
#: has, so column grants are testable without an administrator creating one.
GRANTEE = "pg_signal_backend"
PUBLICATION = "ge_zero_rollout_test"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate.py"
#: Catalog rows as `REPLICA_COLUMNS` returns them: table, oid, column, attnum, type oid
#: (25 text, 23 int4, 20 int8), NOT NULL, place in the primary key.
RUN_ID = ("runs", 16384, "run_id", 1, 25, True, 1)
SCORE = ("runs", 16384, "score", 2, 23, False, None)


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


def test_each_change_zero_resets_on_changes_the_replica_shape() -> None:
    """Zero 1.12 without event triggers copies afresh on each (`getTableDifference`)."""
    before = zero_publication.replica_shape([RUN_ID, SCORE])
    resets = {
        "type": [RUN_ID, SCORE[:4] + (20,) + SCORE[5:]],
        "not null": [RUN_ID, SCORE[:5] + (True, None)],
        "key added": [RUN_ID, SCORE[:5] + (True, 2)],
        "key dropped": [RUN_ID[:6] + (None,), SCORE],
        "column re-added": [RUN_ID, SCORE[:3] + (3,) + SCORE[4:]],
        "table re-created": [row[:1] + (16390,) + row[2:] for row in (RUN_ID, SCORE)],
        "column unpublished": [RUN_ID],
    }
    for change, rows in resets.items():
        assert zero_publication.replica_shape(rows) != before, change


def test_a_key_compares_its_published_columns_in_key_order() -> None:
    """Zero compares the published key names in order, not their positions."""
    both = [RUN_ID, SCORE[:5] + (True, 2)]
    swapped = [RUN_ID[:6] + (2,), SCORE[:5] + (True, 1)]
    assert zero_publication.replica_shape(swapped) != zero_publication.replica_shape(
        both
    )
    behind_unpublished = [RUN_ID[:6] + (2,), SCORE]
    assert zero_publication.replica_shape(
        behind_unpublished
    ) == zero_publication.replica_shape([RUN_ID, SCORE])
    assert zero_publication.replica_shape(
        [SCORE, RUN_ID]
    ) == zero_publication.replica_shape([RUN_ID, SCORE])


def test_a_type_only_change_moves_the_generation_at_the_next_real_commit(
    monkeypatch,
) -> None:
    """A migration that changes only a published column's type wakes the launcher;
    an unchanged catalog and an autocommit block do not."""
    listeners = {}
    monkeypatch.setattr(
        zero_publication.sa.event,
        "listen",
        lambda target, name, fn: listeners.__setitem__(name, fn),
    )
    monkeypatch.setattr(
        zero_publication.sa.event,
        "remove",
        lambda target, name, fn: listeners.pop(name),
    )
    notified = []
    monkeypatch.setattr(
        zero_publication, "notify", lambda connection, name: notified.append(name)
    )
    catalog = [RUN_ID, SCORE]
    options = {}

    class Connection:
        """Answers every read with the catalog rows as they stand at the call."""

        def execute(self, statement, parameters=None):
            """The current catalog rows."""
            return list(catalog)

        def get_execution_options(self):
            """The isolation level the test set."""
            return options

    connection = Connection()
    with zero_publication.publication_notifications(connection, PUBLICATION) as arm:
        arm()
        listeners["commit"](connection)
        assert notified == []
        catalog[1] = SCORE[:4] + (20,) + SCORE[5:]
        options["isolation_level"] = "AUTOCOMMIT"
        listeners["commit"](connection)
        assert notified == []
        options.clear()
        listeners["commit"](connection)
        assert notified == [PUBLICATION]
    assert listeners == {}


#: The list a release starts from; each test converges to a changed copy of it.
HELD = {"runs": ["run_id", "score"], "tasks": ["task_id"]}


#: A table's row in `COPY_STATE`: a listed column, the table's age, the slot's age.
PENDING = (True, 9, 2)
COPIED = (False, 9, 2)


class Catalog:
    """Postgres as converge meets it: what the publication and the login hold, and
    every statement that changed something, in order."""

    def __init__(self, *, ready: bool = True, detection: bool = True) -> None:
        """A bootstrapped publication, Zero's schema open to the migrator or not."""
        self.ready = ready
        self.detection = detection
        self.told = HELD
        self.selects: list[tuple[str, str | None]] = []
        self.maintained: list[str] = []
        #: What `COPY_STATE` says of a table, or None before that read is open.
        self.copies: dict[str, tuple[bool, int, int | None]] | None = {}
        self.changes: list[str] = []

    def execute(self, statement, parameters=None):
        """Answer converge's reads from the state above; record anything else."""
        sql = str(statement)
        if statement is zero_publication.GRANTED_SELECTS:
            return list(self.selects)
        if statement is zero_publication.MAINTAINED_TABLES:
            return [(table,) for table in self.maintained]
        if statement is zero_publication.COPY_STATE:
            assert self.copies is not None, "read a table the migrator cannot use"
            assert parameters["slots"] == "ge_display_0_", "another app's slots"
            return [(t, *self.copies.get(t, COPIED)) for t in parameters["tables"]]
        if "FROM pg_publication_tables" in sql:
            return [(table, list(columns)) for table, columns in HELD.items()]
        if sql.startswith("SELECT 1 FROM"):
            return SimpleNamespace(first=lambda: (1,))
        if '"ddlDetection"' in sql:
            assert self.ready, "read a schema the migrator cannot use"
            return SimpleNamespace(one=lambda: (self.detection, zero_list(self.told)))
        self.changes.append(sql)
        return None

    def scalar(self, statement, parameters=None):
        """Whether Zero's schema is open, and the revision table's existence."""
        if statement is zero_publication.SHARD_OPEN:
            return self.ready
        if statement is zero_publication.COPIES_READABLE:
            return self.copies is not None
        return "zero_publication_revisions"

    def index(self, part: str) -> int:
        """Where the one change naming *part* sits."""
        (position,) = [i for i, sql in enumerate(self.changes) if part in sql]
        return position

    def revokes(self) -> list[str]:
        """What converge took from the login, in order."""
        return [sql for sql in self.changes if sql.startswith("REVOKE")]

    def restarts_zero(self) -> bool:
        """Whether the launcher would be told to copy everything again."""
        return any(
            "generation + 1" in sql or "pg_notify" in sql for sql in self.changes
        )


def zero_list(tables: dict[str, list[str]]) -> dict:
    """The list Zero stores for *tables*, its own metadata table among them."""
    return {
        "indexes": [],
        "tables": [
            {"schema": "ge_display_0", "name": "clients", "columns": {"clientID": {}}},
            *(
                {"schema": "public", "name": t, "columns": {c: {"pos": 1} for c in cs}}
                for t, cs in tables.items()
            ),
        ],
    }


def listing(tables: dict[str, list[str]]) -> dict:
    """A publication document over *tables* for the stand-in login."""
    return {
        "publication": PUBLICATION,
        "zero_server_db_login": GRANTEE,
        "tables": [{"table": t, "columns": c} for t, c in tables.items()],
    }


def test_an_added_table_and_column_reach_zero_without_a_restart() -> None:
    """Zero hears of the change in the same transaction, and may lock and locate rows
    in the two changed tables only."""
    catalog = Catalog()
    wanted = {**HELD, "runs": ["run_id", "score", "cost"], "new": ["id"]}
    done = zero_publication.converge(catalog, listing(wanted))
    assert not catalog.restarts_zero()
    assert "in place" in done and "new, runs" in done
    grants = [sql for sql in catalog.changes if "MAINTAIN" in sql]
    assert grants == [
        f'GRANT MAINTAIN, SELECT (ctid) ON "{table}" TO "{GRANTEE}"'
        for table in ("new", "runs")
    ]
    alter = catalog.index("ALTER PUBLICATION")
    # The baseline must be the list the replica holds, so it is read before the ALTER.
    assert catalog.index("schema_specs()") < alter < catalog.index("update_schemas()")


@pytest.mark.parametrize(
    "wanted",
    [
        {"runs": ["run_id", "score"]},
        {"runs": ["run_id"], "tasks": ["task_id"]},
        {"runs": ["run_id", "cost"], "tasks": ["task_id"], "new": ["id"]},
    ],
    ids=["table removed", "column removed", "column swapped beside a new table"],
)
def test_a_removal_still_makes_zero_copy_afresh(wanted) -> None:
    """Only a pure addition is applied in place, whatever else the release adds."""
    catalog = Catalog()
    zero_publication.converge(catalog, listing(wanted))
    assert catalog.restarts_zero()
    assert not [sql for sql in catalog.changes if "MAINTAIN" in sql]
    assert not [sql for sql in catalog.changes if "update_schemas" in sql]
    # The launcher stores the list at its next start; until then nothing is in place.
    assert not [sql for sql in catalog.changes if "publishedSchema" in sql]


@pytest.mark.parametrize(
    "state", [{"ready": False}, {"detection": False}], ids=["closed", "detection off"]
)
def test_an_addition_restarts_a_zero_that_cannot_apply_it(state) -> None:
    """Before the launcher opens Zero's schema, or while it keeps detection off, an
    addition takes the full copy it always took."""
    catalog = Catalog(**state)
    zero_publication.converge(catalog, listing({**HELD, "new": ["id"]}))
    assert catalog.restarts_zero()
    assert not [sql for sql in catalog.changes if "MAINTAIN" in sql]
    assert not [sql for sql in catalog.changes if "publishedSchema" in sql]


@pytest.mark.parametrize(
    "told",
    [{**HELD, "new": ["id"]}, {**HELD, "runs": ["run_id"]}, {"runs": HELD["runs"]}],
    ids=["table taken away by hand", "column added by hand", "table added by hand"],
)
def test_an_addition_after_a_change_nobody_announced_copies_afresh(told) -> None:
    """Zero holds the list it was told of last: adding to any other one crashed it at
    every start on a column it already had (2026-12-30)."""
    catalog = Catalog()
    catalog.told = told
    zero_publication.converge(catalog, listing({**HELD, "new": ["id"]}))
    assert catalog.restarts_zero()
    assert not [sql for sql in catalog.changes if "MAINTAIN" in sql]
    assert not [sql for sql in catalog.changes if "publishedSchema" in sql]


def lend(catalog: Catalog, *tables: str) -> None:
    """The login holds its columns, and on *tables* what an addition lent too."""
    catalog.maintained = list(tables)
    catalog.selects = [(t, c) for t, columns in HELD.items() for c in columns]
    catalog.selects += [(table, "ctid") for table in tables]


def taken_back(*tables: str) -> list[str]:
    """The REVOKEs that end both permissions on *tables*."""
    return [
        *(f'REVOKE MAINTAIN ON "{t}" FROM "{GRANTEE}"' for t in tables),
        *(f'REVOKE SELECT ("ctid") ON "{t}" FROM "{GRANTEE}"' for t in tables),
    ]


def test_a_table_zero_is_still_copying_keeps_both_permissions() -> None:
    """A migrate run 91 seconds after an addition took them back mid-copy, and every
    retry was refused (2026-12-31); a table already copied still loses them."""
    catalog = Catalog()
    lend(catalog, "runs", "tasks")
    catalog.copies = {"runs": PENDING}
    done = zero_publication.converge(catalog, listing(HELD))
    assert catalog.revokes() == taken_back("tasks")
    assert "runs" in done and "tasks" not in done


@pytest.mark.parametrize(
    ("unread", "kept"),
    [(10, True), (9, True), (8, False), (None, False)],
    ids=["slot behind", "slot at the change", "slot past it", "no slot"],
)
def test_no_pending_column_is_proof_only_once_zero_read_the_change(
    unread, kept
) -> None:
    """While Zero is down it lists nothing for a table it was just told of, so a
    migrate run then would cut off a copy that has yet to start."""
    catalog = Catalog()
    lend(catalog, "runs")
    catalog.copies = {"runs": (False, 9, unread)}
    zero_publication.converge(catalog, listing(HELD))
    assert catalog.revokes() == ([] if kept else taken_back("runs"))


def test_permissions_stay_while_converge_cannot_see_zeros_copies() -> None:
    """Migrate runs before the launcher that opens the read: not knowing is no proof
    that the copy finished."""
    catalog = Catalog()
    lend(catalog, "runs")
    catalog.copies = None
    done = zero_publication.converge(catalog, listing(HELD))
    assert catalog.revokes() == []
    assert "runs" in done


@pytest.mark.parametrize(
    "copies", [{"tasks": PENDING}, None], ids=["pending", "unreadable"]
)
def test_a_table_no_longer_published_loses_both_permissions(copies) -> None:
    """Zero has no copy left to finish of a table the release takes away."""
    catalog = Catalog()
    lend(catalog, "tasks")
    catalog.copies = copies
    zero_publication.converge(catalog, listing({"runs": HELD["runs"]}))
    maintain, columns = catalog.revokes()
    assert maintain == f'REVOKE MAINTAIN ON "tasks" FROM "{GRANTEE}"'
    assert '"ctid"' in columns and 'ON "tasks"' in columns


def test_a_second_addition_leaves_the_first_ones_copy_its_permissions() -> None:
    """Two releases close together each add a table; neither copy may be cut off."""
    catalog = Catalog()
    lend(catalog, "runs")
    catalog.copies = {"runs": PENDING}
    zero_publication.converge(catalog, listing({**HELD, "new": ["id"]}))
    assert catalog.revokes() == []
    grants = [sql for sql in catalog.changes if "GRANT MAINTAIN" in sql]
    assert grants == [f'GRANT MAINTAIN, SELECT (ctid) ON "new" TO "{GRANTEE}"']


def test_the_next_migration_takes_both_permissions_back() -> None:
    """A run that changes nothing still revokes what a finished copy was lent."""
    catalog = Catalog()
    catalog.maintained = ["runs"]
    catalog.selects = [("runs", "run_id"), ("runs", "score"), ("runs", "ctid")]
    done = zero_publication.converge(catalog, listing(HELD))
    assert "already lists" in done
    assert [sql for sql in catalog.changes if sql.startswith("REVOKE")] == [
        f'REVOKE MAINTAIN ON "runs" FROM "{GRANTEE}"',
        f'REVOKE SELECT ("ctid") ON "runs" FROM "{GRANTEE}"',
    ]


@pytest.mark.parametrize("wanted", [{**HELD, "new": ["id"]}, {"runs": ["run_id"]}])
def test_permissions_change_only_once_the_publication_holds_its_table_locks(
    wanted,
) -> None:
    """A MAINTAIN written before the ALTER deadlocks with an autovacuum of that table,
    which holds the lock the ALTER needs and waits on the written row (2026-12-30)."""
    catalog = Catalog()
    catalog.maintained = ["runs"]
    zero_publication.converge(catalog, listing(wanted))
    alter = catalog.index("ALTER PUBLICATION")
    permissions = [
        i
        for i, sql in enumerate(catalog.changes)
        if sql.startswith(("GRANT", "REVOKE"))
    ]
    assert permissions and min(permissions) > alter


def test_converge_names_the_schema_the_launcher_starts_zero_with() -> None:
    """Zero names its schema for the app id in config.ts and shard 0."""
    config = zero_publication.REPO_ROOT / "services" / "zero" / "src" / "config.ts"
    (app_id,) = re.findall(r"ZERO_APP_ID = '(\w+)'", config.read_text())
    assert f"{app_id}_0" == zero_publication.SHARD_SCHEMA


def test_authorized_analyze_board_grants_publish_named_columns_only() -> None:
    """Authorized grant/state tables publish their selection and status columns."""
    tables = {
        item["table"]: set(item["columns"])
        for item in zero_publication.load_document()["tables"]
    }
    assert tables.get("analyze_board_grants") == {
        "board_id",
        "computed_at",
        "group_id",
        "is_default",
        "judge_board_id",
        "judge_computed_at",
        "key",
        "owner_id",
        "owner_kind",
        "partition_id",
        "priority",
        "settings_id",
        "status",
    }
    assert tables.get("analyze_board_states") == {
        "board_id",
        "group_id",
        "is_default",
        "key",
        "owner_id",
        "owner_kind",
        "partition_id",
        "priority",
        "settings_id",
        "waiting",
    }
    assert "public_analyze_archives" not in tables


def test_ranked_search_publishes_reader_columns_without_build_state() -> None:
    """Publish packed results and keyed tasks without the queue or build digests."""
    tables = {
        item["table"]: set(item["columns"])
        for item in zero_publication.load_document()["tables"]
    }
    assert tables.get("benchmark_search_words") == {
        "word",
        "dataset_id",
        "direct_score",
        "task_count",
        "best_score",
        "hits",
    }
    assert tables.get("benchmark_search_facets") == {"dataset_id", "axis", "vals"}
    assert tables.get("task_search_keyed") == {
        "task_id",
        "digest",
        "name",
        "title",
        "search_text",
        "facets",
    }
    assert "benchmark_search_stale" not in tables
    assert "benchmark_search_digests" not in tables
