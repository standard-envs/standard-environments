"""A publish of up to 1,000 tasks sends the same statements for any count, so its
transaction stays short; on 2026-11-26 a 14,042-task publish stayed open 139 min."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from harbor_dataset_test_support import (
    admin_principal,
    session_scope_for,
    valid_storage,
    validated_import,
    write_n_task_fixture,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import Org, Task, TaskTaxonomyTerm
from ge_api.services import harbor_dataset_publish as publishing
from ge_core.task_taxonomy import (
    OPENROUTER_JEV_MODEL,
    OPENROUTER_TAXONOMY_PROVIDER,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    TAXONOMY_REPORT_FORMAT,
    FallbackReason,
)


def _accepted_report(validated: Any) -> dict[str, object]:
    """A taxonomy report the publish accepts, its evidence matching each member, with
    every other member a low-confidence best guess, as in a classifier's mixed run."""
    expected = publishing._taxonomy_evidence_expectations(validated)
    return {
        "format_version": TAXONOMY_REPORT_FORMAT,
        "taxonomy_version": TAXONOMY_REGISTRY.version,
        "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
        "tasks": [
            {
                "harbor_name": name,
                "source_task_id": source_task_id,
                "evidence_digest": evidence_digest,
                "provider": OPENROUTER_TAXONOMY_PROVIDER,
                "requested_model": OPENROUTER_JEV_MODEL,
                "resolved_model": OPENROUTER_JEV_MODEL,
                # Review finding shown invalid (2026-11-27): alternating NULLs split the
                # insert at every switch between NULL and a value, so without
                # `render_nulls` six tasks sent 177 statements where two sent 169, and
                # this test failed.
                "fallback_reason": (
                    FallbackReason.LOW_CONFIDENCE_BEST_GUESS.value
                    if index % 2
                    else None
                ),
                "assignments": [
                    {
                        "axis": "domain",
                        "key": "business_operations",
                        "confidence": 0.98,
                        "primary": True,
                    },
                    {
                        "axis": "capability",
                        "key": "workflow_execution",
                        "confidence": 0.97,
                        "primary": True,
                    },
                ],
            }
            for index, (name, (source_task_id, evidence_digest)) in enumerate(
                expected.items()
            )
        ],
    }


ORGS = ("fixture", "fixture-b", "fixture-c")
LABELS = (("Finance", "Audit"), ("Healthcare", "Triage"), ("Logistics", "Routing"))


def _edit(revision: int) -> Callable[[int, bytes], bytes]:
    """Member *i*'s `task.toml` in org and label pair `i % 3`, with even members'
    description naming *revision*, so revision 2 changes half the members."""

    def edit(ordinal: int, toml: bytes) -> bytes:
        """One member's `task.toml`, moved to its org, labelled and revised."""
        domain, category = LABELS[ordinal % 3]
        text = toml.decode().replace('"fixture/', f'"{ORGS[ordinal % 3]}/', 1)
        if ordinal % 2 == 0:
            text = text.replace("fixture.", f"fixture, revision {revision}.", 1)
        labels = f'\n[metadata]\ndomain = "{domain}"\ncategory = "{category}"\n'
        return (text + labels).encode()

    return edit


async def _publish(
    session: AsyncSession, admin: str, root: Path, count: int, revision: int
):  # noqa: ANN202
    """Publish revision *revision* of the varied `count`-task dataset."""
    # Each revision is a re-conversion, so it carries its own source revision.
    fixture = write_n_task_fixture(
        root / "tasks", count, _edit(revision), source_revision=str(revision) * 64
    )
    validated = await validated_import(fixture, root)
    publisher = publishing.PostgresDatasetPublisher(
        principal=admin_principal(admin),
        storage=valid_storage(),
        session_scope=session_scope_for(session),
        taxonomy_report=_accepted_report(validated),
        taxonomy_report_digest="sha256:" + str(revision) * 64,
    )
    result = await publisher.publish(validated)
    assert result.status == "accepted", [item.code for item in result.diagnostics]


async def _links(session: AsyncSession) -> list[tuple[Any, ...]]:
    """Each fixture task version as (org, name, version) beside the org, name and
    version of the row that supersedes it, or three Nones."""
    successor = aliased(Task)
    rows = await session.execute(
        sa.select(
            Task.org,
            Task.name,
            Task.version,
            successor.org,
            successor.name,
            successor.version,
        )
        .outerjoin(successor, successor.task_id == Task.superseded_by_task_id)
        .where(Task.org.in_(ORGS))
    )
    return sorted(tuple(row) for row in rows)


async def _statements(
    session: AsyncSession, admin: str, root: Path, count: int
) -> tuple[int, list[tuple[Any, ...]]]:
    """The statements a publish of a `count`-task dataset and then of its revision 2
    send, and the version links they leave, rolled back so each count starts afresh."""
    sent: list[str] = []

    def note(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001
        """Keep each statement the connection sends."""
        sent.append(statement)

    # Each count starts as a fresh request's session would, holding no loaded rows.
    session.expire_all()
    savepoint = await session.begin_nested()
    connection = (await session.connection()).sync_connection
    assert connection is not None
    sa.event.listen(connection, "before_cursor_execute", note)
    try:
        await _publish(session, admin, root / "1", count, 1)
        # Version 2 of the changed half reaches `_supersede`; the rest keep a digest.
        await _publish(session, admin, root / "2", count, 2)
        statements = len(sent)
        links = await _links(session)
    finally:
        sa.event.remove(connection, "before_cursor_execute", note)
        await savepoint.rollback()
    return statements, links


async def test_six_tasks_publish_in_as_many_statements_as_two(
    session: AsyncSession, users: dict[str, str], tmp_path: Path
) -> None:
    """Six tasks in three orgs and label pairs send as many statements as two tasks
    in two; the first count holds once-per-session setup, so it is not compared."""
    # Seed the orgs and terms so per-org claims and new-term inserts stay uncounted.
    await session.execute(
        pg_insert(Org)
        .values([{"name": org, "created_by": users["admin"]} for org in ORGS])
        .on_conflict_do_nothing()
    )
    await session.execute(
        pg_insert(TaskTaxonomyTerm)
        .values(
            [
                {
                    "kind": kind,
                    "normalized_key": label.casefold(),
                    "canonical_label": label,
                }
                for pair in LABELS
                for kind, label in zip(("domain", "category"), pair, strict=True)
            ]
        )
        .on_conflict_do_nothing()
    )
    runs = [
        await _statements(session, users["admin"], tmp_path / str(index), count)
        for index, count in enumerate((2, 6, 2))
    ]
    assert runs[1][0] == runs[2][0], [statements for statements, _ in runs]
    # Even members changed, so each v1 points at its own v2; odd ones kept their digest.
    none = (None, None, None)
    assert runs[1][1] == [
        ("fixture", "minimal-no-app", 1, "fixture", "minimal-no-app", 2),
        ("fixture", "minimal-no-app", 2, *none),
        ("fixture", "minimal-no-app-4", 1, *none),
        ("fixture-b", "minimal-no-app-2", 1, *none),
        ("fixture-b", "minimal-no-app-5", 1, "fixture-b", "minimal-no-app-5", 2),
        ("fixture-b", "minimal-no-app-5", 2, *none),
        ("fixture-c", "minimal-no-app-3", 1, "fixture-c", "minimal-no-app-3", 2),
        ("fixture-c", "minimal-no-app-3", 2, *none),
        ("fixture-c", "minimal-no-app-6", 1, *none),
    ]
