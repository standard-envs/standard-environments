"""Registry check: every private-family writer table queues `score_refresh_queue`
and member tables prune orphan `canonical_task_viewer_counts` on delete (STA-441)."""

from __future__ import annotations

import re
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

from alembic import op as alembic_op
from alembic.script import ScriptDirectory

import ge_api.db.tables  # noqa: F401 - register all ORM tables on Base.metadata
from ge_api.db.base import Base

API_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = API_ROOT / "migrations"
VERSIONS_DIR = MIGRATIONS_DIR / "versions"

# Matches statement triggers executing `queue_score_refresh(...)`.
_SCORE_TRIGGER_RE = re.compile(
    r"CREATE TRIGGER (\w+) AFTER (\w+) ON (\w+)\s+"
    r"REFERENCING .+ FOR EACH STATEMENT\s+"
    r"EXECUTE FUNCTION queue_score_refresh\('((?:[^']|'')*)', '([^']*)'"
    r"((?:, '\w+')*)\)",
    re.DOTALL,
)
_DROP_TRIGGER_RE = re.compile(
    r"DROP TRIGGER(?: IF EXISTS)? (\w+) ON (\w+)",
    re.IGNORECASE,
)
_ROW_TRIGGER_RE = re.compile(
    r"CREATE TRIGGER (\w+) (BEFORE|AFTER) (\w+) ON (\w+)\s+"
    r"(?:REFERENCING .+ )?FOR EACH (ROW|STATEMENT)\s+"
    r"EXECUTE FUNCTION (\w+)\(\)",
    re.DOTALL,
)
_FUNC_RE = re.compile(
    r"CREATE(?: OR REPLACE)? FUNCTION (\w+)\(\)\s+RETURNS trigger",
    re.IGNORECASE,
)

#: Private-family writer tables -> required (event, required watched columns on UPDATE).
PRIVATE_FAMILY_WRITER_REGISTRY: dict[str, dict[str, set[str]]] = {
    "trials": {
        "INSERT": set(),
        "UPDATE": {"owner_only", "task_id", "job_id"},
        "DELETE": set(),
    },
    "job_submissions": {
        "INSERT": set(),
        "UPDATE": {
            "harbor_job_config",
            "grading_purpose",
            "purged_at",
            "submitted_by",
            "task_id",
            "status",
            "kind",
        },
        "DELETE": set(),
    },
    "tasks": {
        "INSERT": set(),
        "UPDATE": {
            "visibility",
            "state",
            "generated_origin",
            "contributor_id",
            "org",
            "name",
        },
        "DELETE": set(),
    },
    "task_shares": {"INSERT": set(), "DELETE": set()},
    "task_run_returns": {
        "INSERT": set(),
        "UPDATE": {"fork_task_id", "parent_org", "parent_name"},
        "DELETE": set(),
    },
    "draft_revision_runs": {
        "INSERT": set(),
        "UPDATE": {"job_id"},
        "DELETE": set(),
    },
    "custom_benchmarks": {
        "UPDATE": {"visibility", "archived_at", "deletion_started_at", "owner_id"},
        "DELETE": set(),
    },
    "custom_benchmark_tasks": {
        "INSERT": set(),
        "UPDATE": {"benchmark_id", "task_id"},
        "DELETE": set(),
    },
    "custom_benchmark_shares": {"INSERT": set(), "DELETE": set()},
    "skill2env_task_origins": {
        "UPDATE": {"security_approved_at"},
        "DELETE": set(),
    },
    "users": {"UPDATE": {"role"}},
    "trial_team_members": {
        "INSERT": set(),
        "UPDATE": {
            "trial_id",
            "seat_name",
            "observed_model",
            "cost_usd",
            "labels",
            "activity_state",
            "activity_provenance",
        },
        "DELETE": set(),
    },
    "trial_seat_grade_reports": {
        "INSERT": set(),
        "UPDATE": {"grade_trial_id", "contract_version", "status", "detail"},
        "DELETE": set(),
    },
    "trial_seat_grades": {
        "INSERT": set(),
        "UPDATE": {"grade_trial_id", "seat_name", "score", "grader_not_used"},
        "DELETE": set(),
    },
    "trial_actor_metric_projections": {
        "INSERT": set(),
        "UPDATE": {"trial_id", "phase", "actor", "source_revision", "document"},
        "DELETE": set(),
    },
}


def _load_module(path: Path) -> ModuleType:
    """Import migration module at *path* without invoking Alembic runtime."""
    spec = spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _replay_trigger_chain() -> tuple[
    dict[tuple[str, str], dict[str, object]],
    dict[str, str],
]:
    """Replay `upgrade()` trigger DDL from `20261022_in_transaction_scores` to HEAD."""
    script_dir = ScriptDirectory(str(MIGRATIONS_DIR))
    revisions = list(reversed(list(script_dir.walk_revisions("b9d4f27a6c31", "head"))))
    # Include the base 20261022 revision itself.
    start = script_dir.get_revision("b9d4f27a6c31")
    assert start is not None
    chain = [start, *revisions]

    triggers: dict[tuple[str, str], dict[str, object]] = {}
    raw_defs: dict[tuple[str, str], str] = {}
    functions: dict[str, str] = {}

    def _record_sql(stmt: object) -> None:
        """Apply one trigger CREATE/DROP or function CREATE statement to state."""
        sql = str(stmt).strip()
        if drop := _DROP_TRIGGER_RE.fullmatch(sql):
            name, table = drop.groups()
            raw_defs.pop((table, name), None)
            for key in [
                k for k, v in triggers.items() if k[0] == table and v["name"] == name
            ]:
                triggers.pop(key, None)
            return
        if fn := _FUNC_RE.search(sql):
            functions[fn.group(1)] = sql
            return
        if score := _SCORE_TRIGGER_RE.fullmatch(sql):
            name, event, table, body, cols, flags = score.groups()
            watched = {c.strip() for c in cols.split(",") if c.strip()}
            triggers[(table, event)] = {
                "name": name,
                "sql": body.replace("''", "'"),
                "columns": watched,
                "flags": tuple(re.findall(r"'(\w+)'", flags)),
                "raw": sql,
            }
            raw_defs[(table, name)] = sql
            return
        if row := _ROW_TRIGGER_RE.fullmatch(sql):
            name, timing, event, table, level, func = row.groups()
            # Only this chain's triggers: another feature's on the same event stays out.
            if not name.startswith(("score_refresh_", "canonical_task_viewer_counts_")):
                return
            triggers[(table, event)] = {
                "name": name,
                "timing": timing,
                "level": level,
                "function": func,
                "columns": set(),
                "raw": sql,
            }
            raw_defs[(table, name)] = sql
            return
        if re.match(
            r"CREATE TRIGGER (?:score_refresh_|canonical_task_viewer_counts_prune_)",
            sql,
            re.IGNORECASE,
        ):
            raise AssertionError(f"Unrecognized trigger DDL format: {sql[:120]}")

    def _scalar(
        stmt: object, params: object = None, *_args: object, **_kwargs: object
    ) -> object:
        """Serve `pg_get_triggerdef` lookups for `_rewatch` migrations."""
        text = str(stmt)
        if "pg_get_triggerdef" in text:
            tbl = re.search(r"tgrelid\s*=\s*'(\w+)'::regclass", text)
            trg = re.search(r"tgname\s*=\s*'(\w+)'", text)
            trg_name = (
                trg.group(1)
                if trg
                else params.get("name")
                if isinstance(params, dict)
                else None
            )
            if tbl and trg_name:
                return raw_defs.get((tbl.group(1), str(trg_name)))
        return None

    def _driver_sql(stmt: object) -> SimpleNamespace:
        """Record a statement sent straight to the driver; it changed no row here."""
        _record_sql(stmt)
        return SimpleNamespace(rowcount=0)

    for rev in chain:
        path = Path(rev.path)
        source = path.read_text()
        if not any(
            tok in source
            for tok in (
                "score_refresh_",
                "queue_deleted_benchmark",
                "prune_orphan_canonical_task_viewer_counts",
                "canonical_task_viewer_counts_prune_",
            )
        ):
            continue
        mod = _load_module(path)
        fake_op = MagicMock()
        fake_op.execute.side_effect = lambda s, *_a, **_k: _record_sql(s)
        fake_op.get_bind.return_value = SimpleNamespace(
            scalar=_scalar,
            execute=lambda s, *_a, **_k: SimpleNamespace(scalar=lambda: _scalar(s)),
            exec_driver_sql=_driver_sql,
        )
        fake_op.get_context.return_value = MagicMock()
        with (
            patch.object(alembic_op, "_proxy", fake_op, create=True),
            patch.object(mod, "op", fake_op),
        ):
            mod.upgrade()

    return triggers, functions


def _benchmark_families(row: str) -> str:
    """The families of every member and every run-group task of *row*'s benchmark."""
    return (
        "SELECT t.org, t.name FROM custom_benchmark_tasks m"
        " JOIN tasks t ON t.task_id = m.task_id"
        f" WHERE m.benchmark_id = {row}.benchmark_id"
        " UNION SELECT t.org, t.name FROM run_groups g"
        " JOIN run_group_tasks m ON m.group_id = g.group_id"
        " JOIN tasks t ON t.task_id = m.task_id"
        f" WHERE g.custom_benchmark_id = {row}.benchmark_id"
    )


def test_every_private_family_writer_table_has_queueing_triggers() -> None:
    """Every private-family writer table queues `score_refresh_queue` for all events
    and watched columns without excluding private custom benchmarks."""
    triggers, functions = _replay_trigger_chain()

    for table, events in PRIVATE_FAMILY_WRITER_REGISTRY.items():
        real_columns = set(Base.metadata.tables[table].columns.keys())
        for event, required_cols in events.items():
            entry = triggers.get((table, event))
            assert entry is not None, f"Missing {event} trigger on {table}"
            watched = entry["columns"]
            assert isinstance(watched, set)
            # Every watched column in the trigger must be a real database column.
            nonexistent = watched - real_columns
            assert not nonexistent, (
                f"{table}.{event} watches nonexistent column(s): {sorted(nonexistent)}"
            )
            if required_cols:
                missing = required_cols - watched
                assert not missing, (
                    f"{table}.{event} missing watched columns: {sorted(missing)}"
                )

    # Private custom benchmark member edits must not be filtered to public/shared only,
    # and must stay queued_by_insert=true, drain_only=true.
    for event in ("INSERT", "UPDATE", "DELETE"):
        entry = triggers[("custom_benchmark_tasks", event)]
        sql = " ".join(str(entry["sql"]).split())
        # The whole query, so no public or shared filter can come back.
        assert sql == (
            "SELECT t.org, t.name, NULL::uuid FROM changed c"
            " JOIN tasks t ON t.task_id = c.task_id"
        )
        assert entry["flags"] == ("true", "true")
    # A repoint queues the task it leaves and the one it joins.
    repoint = str(triggers[("custom_benchmark_tasks", "UPDATE")]["raw"])
    assert "OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows" in repoint
    assert (
        "ELSE 'SELECT * FROM old_score_rows UNION ALL SELECT * FROM new_score_rows'"
        in functions["queue_score_refresh"]
    )

    # Custom benchmark UPDATE and BEFORE DELETE must cover private benchmarks too.
    bm_update = triggers[("custom_benchmarks", "UPDATE")]
    bm_update_sql = " ".join(str(bm_update["sql"]).split())
    # Ending here, so every change of these four queues and nothing filters it further.
    assert bm_update_sql.endswith(
        " WHERE (n.visibility, n.archived_at IS NULL, n.deletion_started_at IS NULL,"
        " n.owner_id) IS DISTINCT FROM (o.visibility, o.archived_at IS NULL,"
        " o.deletion_started_at IS NULL, o.owner_id)"
    )
    assert _benchmark_families("n") in bm_update_sql
    assert bm_update["flags"] == ("true", "true")

    delete_fn = " ".join(functions["queue_deleted_benchmark"].split())
    assert f"FROM ( {_benchmark_families('OLD')} ) families" in delete_fn

    # Fork return DELETE drops the row, so triggers must queue both parent and fork.
    for event in ("INSERT", "UPDATE", "DELETE"):
        ret_sql = str(triggers[("task_run_returns", event)]["sql"])
        assert "c.parent_org" in ret_sql
        assert "c.fork_task_id" in ret_sql

    # Draft revision links must queue both job-task and trial-task family branches.
    for event in ("INSERT", "UPDATE", "DELETE"):
        draft_sql = " ".join(
            str(triggers[("draft_revision_runs", event)]["sql"]).split()
        )
        assert (
            "JOIN job_submissions j ON j.job_id = c.job_id"
            " JOIN tasks t ON t.task_id = j.task_id" in draft_sql
        )
        assert (
            "UNION SELECT t.org, t.name, c.job_id FROM changed c"
            " JOIN trials r ON r.job_id = c.job_id"
            " JOIN tasks t ON t.task_id = r.task_id" in draft_sql
        )


def test_member_tables_prune_orphan_viewer_counts_on_delete_without_repin_wipe() -> (
    None
):
    """Both member tables have AFTER DELETE statement triggers pruning orphan viewer
    counts only when absent from both member tables and both source tables."""
    triggers, functions = _replay_trigger_chain()
    for table in ("canonical_dataset_task_members", "custom_benchmark_task_members"):
        entry = triggers.get((table, "DELETE"))
        assert entry is not None, (
            f"Missing AFTER DELETE orphan-prune trigger on {table}"
        )
        assert entry["function"] == "prune_orphan_canonical_task_viewer_counts"
        assert entry["timing"] == "AFTER"
        assert entry["level"] == "STATEMENT"

    prune_sql = " ".join(functions["prune_orphan_canonical_task_viewer_counts"].split())
    assert "DELETE FROM canonical_task_viewer_counts v" in prune_sql
    assert "WHERE v.task_org = d.org AND v.task_name = d.name" in prune_sql
    for expected_guard in (
        "AND NOT EXISTS ( SELECT 1 FROM canonical_dataset_task_members m"
        " WHERE m.org = d.org AND m.name = d.name )",
        "AND NOT EXISTS ( SELECT 1 FROM custom_benchmark_task_members c"
        " WHERE c.org = d.org AND c.name = d.name )",
        "AND NOT EXISTS ( SELECT 1 FROM custom_benchmark_tasks bt"
        " JOIN tasks t ON t.task_id = bt.task_id AND t.digest = bt.task_digest"
        " WHERE t.org = d.org AND t.name = d.name )",
        "AND NOT EXISTS ( SELECT 1 FROM canonical_dataset_tasks dt"
        " JOIN tasks t ON t.task_id = dt.task_id AND t.digest = dt.task_digest"
        " WHERE t.org = d.org AND t.name = d.name )",
    ):
        assert expected_guard in prune_sql


def test_pr2_migration_executes_pure_ddl_and_downgrade_restores_prior_triggers() -> (
    None
):
    """STA-441 PR 2 executes only trigger/function DDL (no backfill or DML) and
    restores prior triggers on downgrade."""
    mod = _load_module(VERSIONS_DIR / "20261205_private_family_triggers.py")
    upgrade_sql: list[str] = []
    downgrade_sql: list[str] = []
    live_defs = {
        ("job_submissions", "score_refresh_update"): (
            "CREATE TRIGGER score_refresh_update AFTER UPDATE ON job_submissions"
            " REFERENCING OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"
            " FOR EACH STATEMENT EXECUTE FUNCTION queue_score_refresh("
            "'SELECT t.org, t.name, c.job_id FROM changed c', 'job_id, status')"
        ),
        ("tasks", "score_refresh_update"): (
            "CREATE TRIGGER score_refresh_update AFTER UPDATE ON tasks"
            " REFERENCING OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"
            " FOR EACH STATEMENT EXECUTE FUNCTION queue_score_refresh("
            "'SELECT c.org, c.name, NULL::uuid FROM changed c', 'task_id, visibility')"
        ),
    }

    def _apply(target: list[str], stmt: object) -> None:
        """Record DDL statement and keep `live_defs` updated for `_rewatch`."""
        text = str(stmt).strip()
        target.append(text)
        if score := _SCORE_TRIGGER_RE.fullmatch(text):
            live_defs[(score.group(3), score.group(1))] = text

    def _scalar(
        stmt: object, params: object = None, *_a: object, **_k: object
    ) -> object:
        """Return current trigger definition for `_rewatch`."""
        text = str(stmt)
        if "pg_get_triggerdef" in text:
            tbl = re.search(r"tgrelid\s*=\s*'(\w+)'::regclass", text)
            if tbl is not None:
                return live_defs.get((tbl.group(1), "score_refresh_update"))
        return None

    fake_op = MagicMock()
    fake_op.execute.side_effect = lambda s, *_a, **_k: _apply(upgrade_sql, s)
    fake_op.get_bind.return_value = SimpleNamespace(scalar=_scalar)
    with patch.object(mod, "op", fake_op):
        mod.upgrade()

    assert upgrade_sql
    for stmt in upgrade_sql:
        head = stmt.lstrip().upper()
        assert head.startswith(
            (
                "SET LOCAL LOCK_TIMEOUT =",
                "CREATE TRIGGER ",
                "DROP TRIGGER ",
                "CREATE OR REPLACE FUNCTION ",
            )
        ), f"Unexpected non-DDL statement in upgrade(): {stmt[:80]}"

    fake_op = MagicMock()
    fake_op.execute.side_effect = lambda s, *_a, **_k: _apply(downgrade_sql, s)
    fake_op.get_bind.return_value = SimpleNamespace(scalar=_scalar)
    with patch.object(mod, "op", fake_op):
        mod.downgrade()

    assert (
        "grading_purpose" not in live_defs[("job_submissions", "score_refresh_update")]
    )
    assert "generated_origin" not in live_defs[("tasks", "score_refresh_update")]
    assert any(
        "DROP FUNCTION IF EXISTS prune_orphan_canonical_task_viewer_counts()" in s
        for s in downgrade_sql
    )
    assert any(
        "DROP TRIGGER IF EXISTS score_refresh_insert ON task_run_returns" in s
        for s in downgrade_sql
    )
    assert any(
        "DROP TRIGGER IF EXISTS score_refresh_insert ON draft_revision_runs" in s
        for s in downgrade_sql
    )
    assert any(
        "CREATE TRIGGER score_refresh_update AFTER UPDATE ON custom_benchmarks" in s
        for s in downgrade_sql
    )
    assert any(
        "CREATE OR REPLACE FUNCTION queue_score_refresh()" in s
        and "SKIP LOCKED" not in s
        for s in downgrade_sql
    )


def test_drain_only_queue_and_deleted_benchmark_coalesce_with_skip_locked() -> None:
    """Drain-only queue_score_refresh and queue_deleted_benchmark coalesce unlocked
    pending drain_only asks per family via FOR UPDATE SKIP LOCKED + NOT EXISTS."""
    _, functions = _replay_trigger_chain()
    for name in ("queue_score_refresh", "queue_deleted_benchmark"):
        sql = " ".join(functions[name].split())
        assert "FOR UPDATE OF q SKIP LOCKED" in sql, name
        assert "UPDATE score_refresh_queue q" in sql, name
        assert "SET xact_id = txid_current()" in sql, name
        assert "WHERE q.drain_only AND q.job_id IS NULL AND q.failed_at IS NULL" in sql
        assert "NOT EXISTS ( SELECT 1 FROM bumped b" in sql, name
        assert "b.task_org = w.org AND b.task_name = w.name" in sql, name
    queue_sql = " ".join(functions["queue_score_refresh"].split())
    assert "queued_by_insert = (q.queued_by_insert AND %L::boolean)" in queue_sql
    assert "IF is_drain_only THEN" in queue_sql
