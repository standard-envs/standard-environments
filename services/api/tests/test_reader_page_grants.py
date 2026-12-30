"""Commit-time reader grant withdrawal alongside the owner Analyze projections."""

import re
from pathlib import Path
from runpy import run_path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import sqlglot
from alembic import op
from sqlglot import exp
from test_authorized_analyze_grants import _eval_pg_expr
from test_public_analyze_boards import _installed

from ge_api.db.tables import AnalyzeReaderGroupStats, AnalyzeReaderModelStats
from ge_api.services.analyze_parts import EVIDENCE_NAME, MARK, _name
from ge_api.services.run_group_membership import MEMBERSHIP_TABLES


def test_private_watches_and_requests_do_not_depend_on_a_live_grant() -> None:
    """A denied or deleted page can keep its input watches and its next request."""
    tables = AnalyzeReaderGroupStats.metadata.tables
    assert {
        "analyze_reader_page_grants",
        "analyze_reader_page_inputs",
        "analyze_reader_page_asks",
    } <= tables.keys()
    grants = tables["analyze_reader_page_grants"]
    inputs = tables["analyze_reader_page_inputs"]
    asks = tables["analyze_reader_page_asks"]
    assert grants.primary_key.columns.keys() == ["board_id", "key"]
    assert inputs.primary_key.columns.keys() == ["source_id", "board_id"]
    assert asks.primary_key.columns.keys() == ["board_id"]
    assert asks.c.generation.identity is not None
    assert not any(table.foreign_keys for table in (grants, inputs, asks))
    assert set(grants.c.keys()) == {
        "board_id",
        "key",
        "page_id",
        "benchmark_id",
        "settings_id",
        "group_id",
        "partition_id",
        "is_default",
        "group_position",
        "updating",
    }
    assert {c.name for c in grants.c if c.nullable} == {
        "settings_id",
        "group_id",
        "partition_id",
        "group_position",
    }


@pytest.mark.parametrize(
    ("table", "namespace", "columns"),
    [
        ("pa_run_groups", "reader_page/", {"custom_benchmark_id"}),
        ("pa_tasks", "reader_family/", {"org", "name"}),
        ("pa_task_shares", "reader_task/", {"task_id"}),
        ("reader_page_users", "reader_user/", {"user_id"}),
        ("reader_page_custom_benchmark_shares", "reader_page/", {"benchmark_id"}),
        ("reader_page_trial_outcomes", "reader_root/", {"root_agent_job_id"}),
    ],
)
def test_new_dependencies_reach_readers_without_hiding_owner_boards(
    monkeypatch: pytest.MonkeyPatch, table: str, namespace: str, columns: set[str]
) -> None:
    """An unseen group, version or share must reach a previously registered watch."""
    body = _installed(monkeypatch)[table]
    arrays = re.findall(r"unnest\((ARRAY\[.*?\])\) changed", body)
    assert len(arrays) == 3
    for array in arrays:
        ids = sqlglot.parse_one(array, read="postgres")
        watch = [
            expr
            for expr in ids.expressions
            if namespace in {s.this for s in expr.find_all(exp.Literal)}
        ]
        assert len(watch) == 1
        assert {c.name for c in watch[0].find_all(exp.Column)} == columns
        assert not any(
            isinstance(expr, exp.Column) and expr.name in columns
            for expr in ids.expressions
        )


def test_pass_five_withdraws_and_reasks_only_the_watched_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost dependency or archive closes the matching grant, a score keeps it."""
    body = _installed(monkeypatch)["settle_public_analyze"]
    assert "DELETE FROM analyze_reader_page_grants" in body
    start = body.index("WITH reader_targets AS")
    assert body.index("pg_advisory_xact_lock(1034, 1)") < start
    statement = sqlglot.parse_one(body[start : body.index(";", start)], read="postgres")
    assert isinstance(statement, exp.Insert)
    assert statement.this.this.name == "analyze_reader_page_asks"
    assert statement.expression.find(exp.Table).name == "reader_targets"
    assert statement.args["conflict"].expressions[0].this.name == "generation"
    delete = statement.find(exp.Delete)
    assert delete is not None and delete.this.name == "analyze_reader_page_grants"
    watched = next(
        query
        for query in statement.find_all(exp.Select)
        if query.args.get("from_")
        and query.args["from_"].this.name == "analyze_reader_page_inputs"
    )
    source, other, board = uuid4(), uuid4(), uuid4()
    for changes, archives, allowed in [
        ([], [], True),
        ([other], [], True),
        ([source], [], False),
        ([], [source], False),
        ([source], [other], False),
    ]:
        env = {
            "source_id": source,
            "changed": [source, other],
            "withdraw_ids": changes,
            "archived_ids": archives,
            "rebuilt_ids": [],
            "reader_truncated": False,
        }
        assert _eval_pg_expr(watched.args["where"].this, env) is not allowed
    for candidate in (board, other):
        assert _eval_pg_expr(
            delete.args["where"].this, {"g.board_id": candidate, "t.board_id": board}
        ) == (candidate == board)

    obsolete = next(
        query
        for query in statement.find_all(exp.Select)
        if query.args.get("from_")
        and query.args["from_"].this.name == "analyze_reader_page_grants"
    )
    page = uuid4()
    for changed, withdrawn, truncated, removed in [
        ([board, page], [page], False, True),
        ([other, page], [page], False, False),
        ([board, other], [other], False, False),
        ([board], [board], False, True),
        ([board], [], False, False),
        ([], [], True, True),
    ]:
        env = {
            "board_id": board,
            "page_id": page,
            "changed": changed,
            "withdraw_ids": withdrawn,
            "reader_truncated": truncated,
        }
        assert _eval_pg_expr(obsolete.args["where"].this, env) is removed


@pytest.fixture
def installed_ddl(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture the new revision's installed trigger and function statements."""
    migration = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261230_reader_page_grants.py"
        )
    )
    ran: list[str] = []
    monkeypatch.setattr(op, "execute", ran.append)
    for name in ("create_table", "create_index"):
        monkeypatch.setattr(op, name, MagicMock())
    migration["upgrade"]()
    return ran


def test_membership_changes_reach_both_job_paths_but_rewards_do_not(
    installed_ddl: list[str],
) -> None:
    """Newly linked launches and slot replacements require a fresh reader decision."""
    (trigger,) = [
        sql
        for sql in installed_ddl
        if sql.startswith("CREATE TRIGGER reader_page_definition")
    ]
    sources = set(re.findall(r"'(\w+)'", trigger))
    assert sources == {
        *(table.__tablename__ for table in MEMBERSHIP_TABLES),
        "custom_benchmarks",
        "custom_benchmark_tasks",
        "benchmark_membership_snapshots",
        "leaderboard_groups",
        "leaderboard_model_settings",
        "leaderboard_model_groups",
    }
    (capture,) = [
        sql
        for sql in installed_ddl
        if sql.startswith("CREATE FUNCTION reader_page_definition")
    ]
    assert "md5('reader_group/' || id::text)::uuid, true" in capture
    assert "FROM unnest(NEW.group_ids) id" in capture


def test_superseded_evidence_uses_the_writer_version_prefix(
    installed_ddl: list[str],
) -> None:
    """A replacement keeps the new version and the mark, a delete drops the board."""
    for table in (AnalyzeReaderGroupStats, AnalyzeReaderModelStats):
        assert any(
            f"analyze_board_parts_drop AFTER DELETE ON {table.__tablename__} " in sql
            and "REFERENCING OLD TABLE AS gone" in sql
            and "EXECUTE FUNCTION analyze_board_parts_drop()" in sql
            for sql in installed_ddl
        )
        assert any(
            f"AFTER UPDATE ON {table.__tablename__} " in sql
            and "OLD.page_id IS DISTINCT FROM NEW.page_id" in sql
            and "EXECUTE FUNCTION reader_page_obsolete()" in sql
            for sql in installed_ddl
        )
    (obsolete,) = [
        sql
        for sql in installed_ddl
        if sql.startswith("CREATE FUNCTION reader_page_obsolete")
    ]
    assert "WHERE board_id = OLD.board_id" in obsolete
    (prefix,) = re.findall(r"starts_with\(part, (.*?)\)", obsolete)
    old, new = str(uuid4()), str(uuid4())
    parts = [_name(EVIDENCE_NAME, version, "row") for version in (old, new)]
    pattern = "".join(
        old if token == "OLD.page_id::text" else token.strip("'")
        for token in prefix.split(" || ")
    )
    assert [part.startswith(pattern) for part in [*parts, MARK]] == [True, False, False]
