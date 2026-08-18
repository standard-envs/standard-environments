"""Forking an indexed task (SPEC 8.4g, ticket 008; first used by 015).

008 added `tasks.forked_from_digest` and the trigger that privatises anything
carrying one. These are the tests that the *write* path honours what the column
promised: a fork is its own identity, it points at the version it came from, it
is private whatever the parent was, and it does not quietly become more
commercially eligible than its parent.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.services.bundles import ingest_bundle
from ge_api.services.forks import ForkRefused, fork_task, rewrite_task_name
from ge_api.testing import write_bundle
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


def test_rewrite_renames_the_task_and_nothing_else(tmp_path: Path) -> None:
    """`name` is not unique in a task.toml -- every MCP server has one."""
    root = write_bundle(tmp_path / "bundle")
    rewrite_task_name(root / "task.toml", "acme/widget-fork")

    text = (root / "task.toml").read_text()
    assert 'name = "acme/widget-fork"' in text
    assert 'name = "sheets"' in text, "renamed an MCP server instead of the task"


def test_rewrite_preserves_comments(tmp_path: Path) -> None:
    """The corpus's comments carry gotchas; a TOML round-trip would drop them.

    Also the reason the fork's digest differs from its parent's in exactly one
    file rather than everywhere.
    """
    root = write_bundle(tmp_path / "bundle")
    before = (root / "task.toml").read_text().splitlines()
    rewrite_task_name(root / "task.toml", "acme/widget-fork")
    after = (root / "task.toml").read_text().splitlines()

    assert len(before) == len(after)
    assert sum(a != b for a, b in zip(before, after, strict=True)) == 1


def test_rewrite_refuses_a_task_toml_with_no_name(tmp_path: Path) -> None:
    task_toml = tmp_path / "task.toml"
    task_toml.write_text("[task]\ndescription = 'nameless'\n")
    with pytest.raises(ForkRefused):
        rewrite_task_name(task_toml, "acme/widget-fork")


async def test_a_fork_is_a_new_identity_pointing_at_its_parent(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task

    result = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        bundle_root=tmp_path / "bundles",
        name="widget-fork",
    )

    assert result.created is True
    assert result.task.qualified_name == "acme/widget-fork"
    assert result.digest != parent.digest, "a fork must not collide with its parent"
    assert result.task.forked_from_digest == parent.digest
    # Version numbering is per (org, name), so a fork starts its own history
    # rather than superseding the task it came from.
    assert result.task.version == 1
    await session.refresh(parent)
    assert parent.superseded_by_task_id is None


async def test_a_fork_of_a_public_task_is_private(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """R25/SPEC 8.4g: forking a public task must not republish it.

    `benchmark` is the value that matters here: it is public regardless of
    review state, and the imported corpus every fork will come from carries it.
    """
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == parent.task_id)
        .values(visibility=TaskVisibility.BENCHMARK)
    )
    await session.refresh(parent)
    assert parent.visibility.is_public

    result = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        bundle_root=tmp_path / "bundles",
        name="widget-fork",
    )

    assert result.task.visibility is TaskVisibility.PRIVATE


async def test_a_fork_inherits_provenance_rather_than_defaulting(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """SPEC 8.6: forking benchmark content must not make it listable."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
    ).task
    assert parent.provenance is TaskProvenance.BENCHMARK_REFERENCE

    result = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        bundle_root=tmp_path / "bundles",
        name="widget-fork",
    )

    assert result.task.provenance is TaskProvenance.BENCHMARK_REFERENCE


async def test_a_fork_gets_its_own_ungated_gate_row(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The fork is a different task version, so nothing about the parent's gate
    result carries over -- it has to be gated on its own bytes."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    await session.execute(
        sa.update(ValidityGateResult)
        .where(ValidityGateResult.task_id == parent.task_id)
        .values(nop_reward=0.0, oracle_reward=1.0)
    )

    result = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        bundle_root=tmp_path / "bundles",
        name="widget-fork",
    )

    gate = await session.get(ValidityGateResult, result.task.task_id)
    assert gate is not None
    assert gate.nop_reward is None
    assert gate.oracle_reward is None


async def test_forking_the_fork_chains_lineage(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    first = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        bundle_root=tmp_path / "bundles",
        name="widget-fork",
    )
    second = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        first.task,
        bundle_root=tmp_path / "bundles",
        name="widget-fork-2",
    )

    assert second.task.forked_from_digest == first.digest
    assert first.task.forked_from_digest == parent.digest


async def test_a_fork_cannot_reuse_the_parents_name(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Refused with a message rather than left to fail on the digest UNIQUE."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task

    with pytest.raises(ForkRefused):
        await fork_task(
            session,
            bundle_storage,
            CONTRIBUTOR,
            parent,
            bundle_root=tmp_path / "bundles",
            name=parent.name,
        )


async def test_a_task_with_no_bytes_cannot_be_forked(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    parent.archive_digest = None
    await session.flush()

    with pytest.raises(ForkRefused):
        await fork_task(
            session,
            bundle_storage,
            CONTRIBUTOR,
            parent,
            bundle_root=tmp_path / "bundles",
            name="widget-fork",
        )
