"""Alembic revision graph: one head, the recorded parents, and downgrade shape."""

from __future__ import annotations

import re

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from ge_api.db.schema_revision import alembic_heads
from ge_api.testing import API_ROOT
from scripts.repo_scans import scanned_files

#: The revisions the downgrade check reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/migrations/versions/*.py",)


def test_exactly_one_alembic_head() -> None:
    """Only one Alembic head may exist."""

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1, (
        f"expected exactly one alembic head, found {len(heads)}: {heads}. "
        "Rebase the newer migration's down_revision onto the current head -- "
        "see the reserved-revision convention in .notes/tickets/README.md."
    )


def test_runtime_schema_revision_is_the_single_alembic_head() -> None:

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))

    assert (
        tuple(
            sorted(
                ScriptDirectory.from_config(config).get_heads(consider_depends_on=True)
            )
        )
        == alembic_heads()
    )


def test_no_downgrade_commits_part_way() -> None:
    """A downgrade stays in one transaction, so a later refusal rolls it all back."""
    import ast

    committing = []
    for path in scanned_files(API_ROOT.parents[1], SCANS, untracked=True):
        functions = {
            node.name: node
            for node in ast.parse(path.read_text()).body
            if isinstance(node, ast.FunctionDef)
        }
        reached: set[str] = set()
        pending = ["downgrade"]
        while pending:
            name = pending.pop()
            if name in reached or name not in functions:
                continue
            reached.add(name)
            for node in ast.walk(functions[name]):
                if isinstance(node, ast.Name):
                    pending.append(node.id)
                elif (
                    isinstance(node, ast.Attribute) and node.attr == "autocommit_block"
                ):
                    committing.append(path.name)
    assert not committing, (
        f"{sorted(set(committing))} commit inside downgrade(): a refusal further "
        "down the chain then leaves the schema below head with no way back up."
    )


def test_canonical_dataset_migration_descends_from_ratified_head() -> None:

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    script = ScriptDirectory.from_config(config)
    revision = script.get_revision("116a1b2c3d4e")

    assert revision is not None
    assert revision.down_revision == "118b1c2d3e4f"
    # No head assertion here any more: M3's `116b1c2d3e4f` now descends from
    # this revision, so "M2 is the head" was true for exactly one milestone.
    # The head is asserted once, against the newest migration below.


def test_private_app_migration_descends_from_the_merged_m2_head() -> None:

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    revision = scripts.get_revision("116b1c2d3e4f")

    assert revision is not None
    assert revision.down_revision == "116a1b2c3d4e"
    # This revision's *parent* is what the test is about. Asserting it is also
    # the head made the assertion expire the moment anything landed after it,
    # and the single-head invariant already has its own enforcement in
    # `test_exactly_one_alembic_head` -- restating it here only produced a
    # second place to update.
    assert len(scripts.get_heads()) == 1


def test_dataset_pipeline_migration_descends_from_private_dataset_apps() -> None:

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    revision = scripts.get_revision("117a1b2c3d4e")

    assert revision is not None
    assert revision.down_revision == "125b1c2d3e4f"
    # 117's durable claim is its parentage above. Which revision is THE head
    # changes with every landed migration and is owned by
    # test_exactly_one_alembic_head; pinning the then-head here made this
    # test fail for every later migration (it broke on 126).
    assert len(scripts.get_heads()) == 1


def test_authoring_migration_header_matches_the_executable_graph() -> None:
    """108's human-readable ``Revises`` line must name Alembic's real parent."""

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    revision = ScriptDirectory.from_config(config).get_revision("108a1b2c3d4e")
    assert revision is not None
    match = re.search(r"^Revises:\s*(.*)$", revision.module.__doc__ or "", re.MULTILINE)
    assert match is not None, "migration 108a1b2c3d4e has no Revises header"
    documented_parent = match.group(1).strip() or None
    assert documented_parent == revision.down_revision, (
        f"migration {revision.revision} documents parent {documented_parent!r} "
        f"but down_revision is {revision.down_revision!r}"
    )


def test_source_published_dates_backfill_migration_sql_and_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Migration propagates siblings, fills nulls, and guards UTC date corrections."""
    from datetime import date
    from importlib import util as importlib_util

    import alembic.op

    path = (
        API_ROOT
        / "migrations"
        / "versions"
        / "20261207_source_published_dates_backfill.py"
    )
    spec = importlib_util.spec_from_file_location("m_20261207_source_dates", path)
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)

    first_names = [name for name, _ in module._FIRST_DATES]
    corr_names = [name for name, _, _ in module._CORRECTIONS]
    assert len(first_names) == len(set(first_names))
    assert len(corr_names) == len(set(corr_names))
    assert not (set(first_names) & set(corr_names))
    for _, day in module._FIRST_DATES:
        date.fromisoformat(day)
    for _, old_day, new_day in module._CORRECTIONS:
        assert date.fromisoformat(old_day) != date.fromisoformat(new_day)

    executed: list[str] = []
    monkeypatch.setattr(alembic.op, "execute", executed.append)
    module.upgrade()
    module.downgrade()

    assert len(executed) == 3
    assert "min(source_published_at)" in executed[0]
    assert executed[0].endswith(
        "WHERE p.name = s.name AND p.source_published_at IS NULL"
    )
    assert executed[1].endswith(
        "WHERE p.name = v.name AND p.source_published_at IS NULL"
    )
    assert executed[2].endswith(
        "WHERE p.name = v.name "
        "AND (p.source_published_at IS NULL "
        "OR (p.source_published_at AT TIME ZONE 'UTC')::date = v.old_day)"
    )
    assert "dolphinbench/dolphinbench" in executed[2]
    assert "swtbench/swtbench" in executed[2]
    assert "terminal-bench-4/terminal-bench-4" in executed[2]


def test_source_published_at_provenance_migration_sql_and_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provenance migration adds columns, backfills 32 nulls, and fixes TB 4.1."""
    from datetime import datetime
    from importlib import util as importlib_util

    import alembic.op

    from ge_api.db.tables import CanonicalDatasetPublication, DatasetPipelineRun
    from ge_api.services.dataset_source_metadata import SOURCE_PUBLISHED_AT_KINDS

    path = (
        API_ROOT
        / "migrations"
        / "versions"
        / "20261229_source_published_at_provenance.py"
    )
    spec = importlib_util.spec_from_file_location("m_20261229_provenance", path)
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)

    rows = module._BACKFILL_DATES
    names = [name for name, _, _, _ in rows]
    assert len(rows) == 32
    assert len(names) == len(set(names))
    assert "terminal-bench-4/terminal-bench-4" not in names
    kinds = [kind for _, _, _, kind in rows]
    assert kinds.count("upstream_repo_created") == 21
    assert kinds.count("harbor_hub_fallback") == 11
    for _, ts, source, kind in rows:
        parsed = datetime.fromisoformat(ts)
        assert parsed.tzinfo is not None
        assert source.startswith("https://")
        assert kind in SOURCE_PUBLISHED_AT_KINDS

    tb_name, tb_version, tb_old_day, tb_ts, tb_source, tb_kind = module._TB41_CORRECTION
    assert (tb_name, tb_version, tb_old_day, tb_kind) == (
        "terminal-bench-4/terminal-bench-4",
        "1.2.0",
        "2026-07-23",
        "upstream_release",
    )
    assert datetime.fromisoformat(tb_ts).date().isoformat() == "2026-11-03"
    assert tb_source.startswith("https://github.com/harbor-framework/terminal-bench/")

    import sqlalchemy as sa

    for table in (
        CanonicalDatasetPublication.__table__,
        DatasetPipelineRun.__table__,
    ):
        assert isinstance(table, sa.Table)
        for constraint in table.constraints:
            if constraint.name is not None:
                assert len(str(constraint.name).encode()) <= 63

    executed: list[str] = []
    added_cols: list[tuple[str, str]] = []
    added_checks: list[tuple[str, str]] = []
    dropped_cols: list[tuple[str, str]] = []
    dropped_checks: list[tuple[str, str]] = []
    monkeypatch.setattr(alembic.op, "execute", executed.append)
    monkeypatch.setattr(
        alembic.op,
        "add_column",
        lambda table, col: added_cols.append((table, col.name)),
    )
    monkeypatch.setattr(
        alembic.op,
        "create_check_constraint",
        lambda name, table, expr: added_checks.append((table, name)),
    )
    monkeypatch.setattr(
        alembic.op,
        "drop_column",
        lambda table, name: dropped_cols.append((table, name)),
    )
    monkeypatch.setattr(
        alembic.op,
        "drop_constraint",
        lambda name, table, type_=None: dropped_checks.append((table, name)),
    )

    module.upgrade()
    module.downgrade()

    assert added_cols == [
        ("canonical_dataset_publications", "source_published_at_source"),
        ("canonical_dataset_publications", "source_published_at_kind"),
        ("dataset_pipeline_runs", "source_published_at_source"),
        ("dataset_pipeline_runs", "source_published_at_kind"),
    ]
    assert added_checks == [
        ("canonical_dataset_publications", "published_at_kind_closed"),
        ("canonical_dataset_publications", "published_at_source_coherent"),
        ("dataset_pipeline_runs", "published_at_kind_closed"),
        ("dataset_pipeline_runs", "published_at_source_coherent"),
    ]
    assert set(dropped_cols) == set(added_cols)
    assert set(dropped_checks) == set(added_checks)
    assert len(executed) == 4
    assert executed[0] == "SET LOCAL lock_timeout = '2s'"
    assert executed[1].endswith(
        "WHERE p.name = v.name AND p.source_published_at IS NULL"
    )
    assert (
        "WHERE name = 'terminal-bench-4/terminal-bench-4' AND version = '1.2.0'"
        in (executed[2])
    )
    assert executed[3] == "SET LOCAL lock_timeout = '2s'"
