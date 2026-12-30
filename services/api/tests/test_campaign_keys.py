"""The stored campaign keys' and wave-1 flag triggers' SQL, held equal to their
migrations, plus registry and ordering invariants for wave-1 settlement."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from ge_api.services.analyze_stats import BOARD_OWNERS
from ge_api.services.campaign_keys import (
    SETTLE_FOR_TX_FN,
    campaign_key_sql,
    settle_downgrade_sql,
    settle_functions_sql,
)
from ge_api.services.stored_page_flags import (
    OWNER_PAGE_TABLES,
    STORED_PAGE_TABLES,
    stored_page_flag_downgrade_sql,
    stored_page_flag_sql,
)

#: The initial migration that installed campaign keys, as a frozen copy.
MIGRATION = Path(__file__).parents[1] / "migrations/versions/20261130_campaign_keys.py"
#: The prior flag-trigger migration (`9c4e7a2d5f18`) restored by downgrade.
PRIOR_FLAG_MIGRATION = (
    Path(__file__).parents[1]
    / "migrations/versions/20261112_flag_triggers_read_queue_by_family.py"
)
#: The follow-on migration that orders wave-1 campaign keys before stored-page flags.
WAVE1_MIGRATION = (
    Path(__file__).parents[1]
    / "migrations/versions/20261216_ordered_wave1_keys_before_flags.py"
)

_ACTION_RE = re.compile(
    r"PERFORM\s+(?P<call>settle_campaign_keys_for_tx)\s*\((?P<arg>[^;]+)\);"
    r"|UPDATE\s+(?P<table>analyze_[a-z_]+_stats)\b",
    re.IGNORECASE,
)


def _load_migration(path: Path) -> Any:
    """Import one Alembic migration module directly from disk."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _function_body(sql: str) -> str:
    """Extract the `BEGIN ... END` body of a PL/pgSQL function DDL statement."""
    match = re.search(r"\bBEGIN\b(.*)\bEND\b", sql, re.IGNORECASE | re.DOTALL)
    assert match is not None, f"no PL/pgSQL BEGIN..END body in:\n{sql}"
    return match.group(1)


def _body_actions(sql: str) -> list[tuple[str, str]]:
    """Return ordered `(kind, target)` actions (`call`/`update`) from a body."""
    actions: list[tuple[str, str]] = []
    for match in _ACTION_RE.finditer(_function_body(sql)):
        if match.group("call"):
            actions.append(
                ("call", f"{match.group('call')}({match.group('arg').strip()})")
            )
        else:
            actions.append(("update", match.group("table")))
    return actions


def test_the_installed_functions_and_triggers_are_the_ones_this_module_states() -> None:
    """Migrations `20261130_campaign_keys.py` and
    `20261216_ordered_wave1_keys_before_flags.py` match the SQL these modules state."""
    base = _load_migration(MIGRATION)
    base.op = MagicMock()
    base.upgrade()
    base_ran = [call.args[0] for call in base.op.execute.call_args_list]
    stated = list(campaign_key_sql())
    # `20261130` installed rows/queues (0..2), self-contained settle (3), then triggers.
    assert base_ran[:3] == stated[:3]
    assert base_ran[3] == settle_downgrade_sql()[0].replace(
        "CREATE OR REPLACE FUNCTION", "CREATE FUNCTION", 1
    )
    assert base_ran[4 : len(base_ran) - 1] == stated[5:]
    assert base_ran[-1] == base.BACKFILL

    wave1 = _load_migration(WAVE1_MIGRATION)
    wave1.op = MagicMock()
    wave1.upgrade()
    ran_up = [call.args[0] for call in wave1.op.execute.call_args_list]
    expected_up = [*settle_functions_sql(), *stored_page_flag_sql(readers=False)]
    assert ran_up == expected_up

    reader = _load_migration(
        WAVE1_MIGRATION.with_name("20261230_reader_page_grants.py")
    )
    reader.op = MagicMock()
    reader.upgrade()
    installed = [call.args[0] for call in reader.op.execute.call_args_list]
    assert [sql for sql in installed if "FUNCTION refresh_stored_page_" in sql] == list(
        stored_page_flag_sql()
    )

    wave1.op = MagicMock()
    wave1.downgrade()
    ran_down = [call.args[0] for call in wave1.op.execute.call_args_list]
    expected_down = [*stored_page_flag_downgrade_sql(), *settle_downgrade_sql()]
    assert ran_down == expected_down
    drop_idx = ran_down.index(f"DROP FUNCTION {SETTLE_FOR_TX_FN}(bigint)")
    assert drop_idx == len(ran_down) - 1

    # Downgrade flag functions must stay byte-identical to revision `9c4e7a2d5f18`.
    prior_flags = _load_migration(PRIOR_FLAG_MIGRATION)
    assert stored_page_flag_downgrade_sql() == tuple(
        prior_flags._functions(by_family=True)
    )


def test_the_migration_names_the_test_that_holds_its_copy_equal() -> None:
    """A reader of either frozen copy finds its guard by the name it gives."""
    guard = test_the_installed_functions_and_triggers_are_the_ones_this_module_states
    assert f"`{guard.__name__}`" in MIGRATION.read_text()
    assert f"`{guard.__name__}`" in WAVE1_MIGRATION.read_text()


def test_stored_page_tables_cover_every_board_owner_with_page_flags() -> None:
    """`OWNER_PAGE_TABLES` covers every `BOARD_OWNERS` table holding stored-page flags
    and matches revision `9c4e7a2d5f18`'s lock order."""
    prior_flags = _load_migration(PRIOR_FLAG_MIGRATION)
    assert tuple(prior_flags._TABLES) == OWNER_PAGE_TABLES

    expected = {
        table.__tablename__
        for owner in BOARD_OWNERS
        for table in owner.tables
        if hasattr(table, "scores_updating") and hasattr(table, "page_id")
    }
    assert set(OWNER_PAGE_TABLES) == expected


def test_flag_functions_settle_campaign_keys_before_every_stored_page_update() -> None:
    """Both flag functions call `settle_campaign_keys_for_tx(txid_current())` before all
    six stored-page table updates while keeping per-task `OFFSET 0` queue probes."""
    settle_for_tx, settle_trigger = settle_functions_sql()
    queue_fn, mark_fn = stored_page_flag_sql()

    assert f"FUNCTION {SETTLE_FOR_TX_FN}(p_txid bigint)" in settle_for_tx
    assert "IF NOT EXISTS (SELECT 1 FROM campaign_key_pending p" in settle_for_tx
    assert "WHERE p.txid = p_txid)" in settle_for_tx
    assert "DELETE FROM campaign_key_pending WHERE txid = p_txid" in settle_for_tx
    assert "ORDER BY t.task_id FOR SHARE" in settle_for_tx
    assert "pg_advisory_xact_lock" in settle_for_tx
    assert "INSERT INTO campaign_keys" in settle_for_tx

    assert _body_actions(settle_trigger) == [("call", f"{SETTLE_FOR_TX_FN}(NEW.txid)")]
    assert "pg_advisory_xact_lock" not in settle_trigger

    expected_actions = [
        ("call", f"{SETTLE_FOR_TX_FN}(txid_current())"),
        *[("update", table) for table in STORED_PAGE_TABLES],
    ]
    for fn_sql in (queue_fn, mark_fn):
        assert _body_actions(fn_sql) == expected_actions
        assert "OFFSET 0" in fn_sql
        assert "IS DISTINCT FROM" in fn_sql


def test_both_reader_pages_follow_owner_flags_in_each_pass_one_callback() -> None:
    """The queue and mark each update both reader tables after the owner locks."""
    from ge_api.db.tables import AnalyzeReaderGroupStats, AnalyzeReaderModelStats

    owners = _load_migration(PRIOR_FLAG_MIGRATION)._TABLES
    readers = [
        AnalyzeReaderGroupStats.__tablename__,
        AnalyzeReaderModelStats.__tablename__,
    ]
    for ddl in stored_page_flag_sql():
        assert _body_actions(ddl) == [
            ("call", "settle_campaign_keys_for_tx(txid_current())"),
            *(("update", table) for table in [*owners, *readers]),
        ]
