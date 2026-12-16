"""The stored campaign keys' and wave-1 flag triggers' SQL, held equal to their
migrations, plus behavioral verification of keys-before-flags wave-1 settlement."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from ge_api.services.campaign_keys import (
    SETTLE_FOR_TX_FN,
    campaign_key_sql,
    settle_downgrade_sql,
    settle_functions_sql,
)
from ge_api.services.stored_page_flags import (
    STORED_PAGE_TABLES,
    stored_page_flag_downgrade_sql,
    stored_page_flag_sql,
)

#: The initial migration that installed campaign keys, as a frozen copy.
MIGRATION = Path(__file__).parents[1] / "migrations/versions/20261130_campaign_keys.py"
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
    stated_base = list(campaign_key_sql(include_wave1_helper=False))
    # `20261130` installed the self-contained `settle_campaign_keys()`, then backfill.
    assert base_ran[:3] == stated_base[:3]
    assert base_ran[4 : len(stated_base)] == stated_base[4:]
    assert base_ran[len(stated_base) :] == [base.BACKFILL]
    assert base_ran[3] == settle_downgrade_sql()[0].replace(
        "CREATE OR REPLACE FUNCTION", "CREATE FUNCTION", 1
    )

    wave1 = _load_migration(WAVE1_MIGRATION)
    wave1.op = MagicMock()
    wave1.upgrade()
    ran_up = [call.args[0] for call in wave1.op.execute.call_args_list]
    expected_up = [*settle_functions_sql(), *stored_page_flag_sql()]
    assert ran_up == expected_up

    wave1.op = MagicMock()
    wave1.downgrade()
    ran_down = [call.args[0] for call in wave1.op.execute.call_args_list]
    expected_down = [*stored_page_flag_downgrade_sql(), *settle_downgrade_sql()]
    assert ran_down == expected_down
    drop_idx = ran_down.index(f"DROP FUNCTION {SETTLE_FOR_TX_FN}(bigint)")
    assert drop_idx == len(ran_down) - 1


def test_the_migration_names_the_test_that_holds_its_copy_equal() -> None:
    """A reader of either frozen copy finds its guard by the name it gives."""
    guard = test_the_installed_functions_and_triggers_are_the_ones_this_module_states
    assert f"`{guard.__name__}`" in MIGRATION.read_text()
    assert f"`{guard.__name__}`" in WAVE1_MIGRATION.read_text()


def test_flag_functions_settle_campaign_keys_before_every_stored_page_update() -> None:
    """Both flag functions call `settle_campaign_keys_for_tx(txid_current())` before all
    four stored-page table updates while keeping per-task `OFFSET 0` queue probes."""
    settle_for_tx, settle_trigger = settle_functions_sql()
    queue_fn, mark_fn = stored_page_flag_sql()

    assert f"FUNCTION {SETTLE_FOR_TX_FN}(p_txid bigint)" in settle_for_tx
    assert "IF NOT EXISTS (SELECT 1 FROM campaign_key_pending p" in settle_for_tx
    assert "WHERE p.txid = p_txid)" in settle_for_tx
    assert "ORDER BY t.task_id FOR SHARE" in settle_for_tx
    assert "pg_advisory_xact_lock" in settle_for_tx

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


@pytest.mark.parametrize(
    "queued_events",
    [
        ("keys", "queue_insert"),
        ("queue_insert", "keys"),
        ("queue_update_failed", "keys"),
        ("queue_delete", "keys"),
        ("mark_insert", "keys"),
        ("mark_delete", "keys"),
        ("keys", "mark_insert"),
        ("queue_insert", "queue_delete", "keys"),
        ("mark_insert", "queue_insert", "keys"),
        ("queue_insert",),
        ("keys",),
    ],
)
def test_wave1_drain_orders_campaign_keys_before_stored_page_locks(
    queued_events: tuple[str, ...],
) -> None:
    """Executing the generated SQL actions in PostgreSQL FIFO deferred-trigger order
    always settles campaign keys once before any stored-page table lock."""
    settle_for_tx_sql, settle_trigger_sql = settle_functions_sql()
    queue_fn_sql, mark_fn_sql = stored_page_flag_sql()
    has_exists_guard = (
        "IF NOT EXISTS (SELECT 1 FROM campaign_key_pending p" in settle_for_tx_sql
    )

    pending_txids: set[int] = {42} if "keys" in queued_events else set()
    locks_acquired: list[str] = []

    def run_settle_for_tx(txid: int | None) -> None:
        """Simulate `settle_campaign_keys_for_tx(p_txid)` honoring its pending guard."""
        if has_exists_guard and (txid is None or txid not in pending_txids):
            return
        pending_txids.discard(txid or -1)
        locks_acquired.append("campaign_keys:advisory")

    def run_function(sql: str, txid: int | None) -> None:
        """Drive one PL/pgSQL trigger body in exact statement order."""
        for kind, target in _body_actions(sql):
            if kind == "call":
                run_settle_for_tx(txid)
            else:
                locks_acquired.append(f"page_row:{target}")

    event_sql = {
        "keys": settle_trigger_sql,
        "queue_insert": queue_fn_sql,
        "queue_update_failed": queue_fn_sql,
        "queue_delete": queue_fn_sql,
        "mark_insert": mark_fn_sql,
        "mark_delete": mark_fn_sql,
    }
    for event in queued_events:
        run_function(event_sql[event], txid=42)

    # Negative check: NULL txid never acquires campaign-key locks.
    before_null = list(locks_acquired)
    run_settle_for_tx(None)
    assert locks_acquired == before_null

    assert not pending_txids
    key_indices = [
        i for i, lock in enumerate(locks_acquired) if lock == "campaign_keys:advisory"
    ]
    page_indices = [
        i for i, lock in enumerate(locks_acquired) if lock.startswith("page_row:")
    ]
    if "keys" in queued_events:
        assert key_indices == [0]
        if page_indices:
            assert max(key_indices) < min(page_indices)
    else:
        assert key_indices == []
        assert len(page_indices) == len(STORED_PAGE_TABLES) * len(queued_events)
