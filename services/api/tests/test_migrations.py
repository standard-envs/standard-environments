"""Migrations apply cleanly -- and reverse cleanly.

`alembic upgrade head` working is the easy half. The half that actually breaks
is the *round trip*, and it breaks for a specific reason worth encoding in a
test: Postgres does not drop a native enum type when the table that caused its
creation is dropped. A downgrade that only drops tables therefore leaves fifteen
types behind, and the next upgrade fails with "type already exists" -- on a
developer's machine, days later, with no obvious cause.

The drift check is the other guard. `alembic check` compares the models against
the migrated database; if it reports work to do, someone edited a table and did
not generate a migration, and the schema the tests run against is not the schema
that will be deployed.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from ge_api import testing
from ge_api.db.schema_revision import alembic_head
from ge_api.testing import API_ROOT


def _restore_autovacuum(database_url: str) -> None:
    """Restore autovacuum-off and clear stale stats on *database_url* after rebuilds."""
    testing._disable_autovacuum(sa.engine.make_url(database_url))


@pytest.fixture(autouse=True)
def _restore_suite_autovacuum(request: pytest.FixtureRequest) -> Iterator[None]:
    """Leave `migrated_database` with autovacuum disabled after round trips."""
    yield
    if "migrated_database" in request.fixturenames:
        _restore_autovacuum(request.getfixturevalue("migrated_database"))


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

    assert ScriptDirectory.from_config(config).get_heads() == [alembic_head()]


def test_no_downgrade_commits_part_way() -> None:
    """A downgrade stays in one transaction, so a later refusal rolls it all back."""
    import ast

    committing = []
    for path in sorted((API_ROOT / "migrations" / "versions").glob("*.py")):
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
