"""Tests for the Terminal Bench 4.1 in-place metadata migration."""

from __future__ import annotations

from importlib import util as importlib_util
from typing import Any

import alembic.op
import pytest

from ge_api.testing import API_ROOT

_MIGRATION = API_ROOT / "migrations/versions/20261231_retitle_tb41_metadata.py"


def _load_migration() -> Any:
    """Load the Terminal Bench 4.1 metadata migration module from disk."""
    spec = importlib_util.spec_from_file_location(
        "m_20261231_retitle_tb41_metadata", _MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_updates_source_upstream_and_v120_title_with_lock_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade fixes source_upstream across TB4 versions and v1.2.0 payload title."""
    module = _load_migration()
    executed: list[str] = []
    monkeypatch.setattr(alembic.op, "execute", executed.append)

    module.upgrade()

    assert len(executed) == 3
    assert executed[0] == "SET LOCAL lock_timeout = '2s'"
    assert "UPDATE canonical_dataset_publications" in executed[1]
    assert (
        "SET source_upstream = 'https://github.com/harbor-framework/terminal-bench'"
        in executed[1]
    )
    assert (
        "WHERE name = 'terminal-bench-4/terminal-bench-4' "
        "AND source_upstream = 'https://huggingface.co/datasets/harbor-framework/terminal-bench'"
    ) in executed[1]
    assert "UPDATE datasets" in executed[2]
    assert (
        "SET harbor_payload = jsonb_set("
        "harbor_payload, '{title}', to_jsonb('Terminal Bench 4.1'::text), true)"
    ) in executed[2]
    assert (
        "WHERE name = 'terminal-bench-4/terminal-bench-4' "
        "AND version = '1.2.0' "
        "AND COALESCE(harbor_payload->>'title', '') <> 'Terminal Bench 4.1'"
    ) in executed[2]


def test_downgrade_reverts_source_upstream_and_v120_title_with_lock_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Downgrade restores the previous source_upstream and v1.2.0 payload title."""
    module = _load_migration()
    executed: list[str] = []
    monkeypatch.setattr(alembic.op, "execute", executed.append)

    module.downgrade()

    assert len(executed) == 3
    assert executed[0] == "SET LOCAL lock_timeout = '2s'"
    assert "UPDATE canonical_dataset_publications" in executed[1]
    assert (
        "SET source_upstream = "
        "'https://huggingface.co/datasets/harbor-framework/terminal-bench'"
    ) in executed[1]
    assert (
        "WHERE name = 'terminal-bench-4/terminal-bench-4' "
        "AND source_upstream = 'https://github.com/harbor-framework/terminal-bench'"
    ) in executed[1]
    assert "UPDATE datasets" in executed[2]
    assert (
        "SET harbor_payload = jsonb_set("
        "harbor_payload, '{title}', to_jsonb('Terminal Bench 4'::text), true)"
    ) in executed[2]
    assert (
        "WHERE name = 'terminal-bench-4/terminal-bench-4' "
        "AND version = '1.2.0' "
        "AND COALESCE(harbor_payload->>'title', '') = 'Terminal Bench 4.1'"
    ) in executed[2]
