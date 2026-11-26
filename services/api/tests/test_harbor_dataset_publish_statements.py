"""A publish of up to 1,000 tasks sends the same statements for any count, so its
transaction stays short; on 2026-11-26 a 14,042-task publish stayed open 139 min."""

from __future__ import annotations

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
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import harbor_dataset_publish as publishing
from ge_core.task_taxonomy import (
    OPENROUTER_JEV_MODEL,
    OPENROUTER_TAXONOMY_PROVIDER,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    TAXONOMY_REPORT_FORMAT,
)


def _accepted_report(validated: Any) -> dict[str, object]:
    """A taxonomy report the publish accepts, its evidence matching each member."""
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
                "fallback_reason": None,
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
            for name, (source_task_id, evidence_digest) in expected.items()
        ],
    }


async def _statements(session: AsyncSession, admin: str, root: Path, count: int) -> int:
    """The statements one accepted publish of a `count`-task dataset sends, rolled
    back afterwards so each count starts from the same rows."""
    validated = await validated_import(
        write_n_task_fixture(root / "tasks", count), root
    )
    publisher = publishing.PostgresDatasetPublisher(
        principal=admin_principal(admin),
        storage=valid_storage(),
        session_scope=session_scope_for(session),
        taxonomy_report=_accepted_report(validated),
        taxonomy_report_digest="sha256:" + "1" * 64,
    )
    sent: list[str] = []

    def note(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001
        """Keep each statement the connection sends."""
        sent.append(statement)

    savepoint = await session.begin_nested()
    connection = (await session.connection()).sync_connection
    assert connection is not None
    sa.event.listen(connection, "before_cursor_execute", note)
    try:
        result = await publisher.publish(validated)
    finally:
        sa.event.remove(connection, "before_cursor_execute", note)
        await savepoint.rollback()
    assert result.status == "accepted", [item.code for item in result.diagnostics]
    return len(sent)


async def test_six_tasks_publish_in_as_many_statements_as_two(
    session: AsyncSession, users: dict[str, str], tmp_path: Path
) -> None:
    """Six tasks send as many statements as two; the first publish also sends what a
    session sends only once, so only the last two counts are compared."""
    counts = [
        await _statements(session, users["admin"], tmp_path / str(index), count)
        for index, count in enumerate((2, 6, 2))
    ]
    assert counts[1] == counts[2], counts
