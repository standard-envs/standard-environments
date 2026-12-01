"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from uuid import UUID

import pytest
import sqlalchemy as sa
from analyses_api_support import OWNER

from ge_api.db.tables import (
    Analysis,
    AnalysisSource,
)
from ge_api.testing import as_user

ADMIN = "dev-admin"
TREE = "sha256:" + "d" * 64


@pytest.fixture(autouse=True)
def no_workflow_wakes(api_app):
    """Keep deletion tests off Temporal unless they assert the wake contract."""

    async def ignore(**_: str) -> None:
        """Discard a deleted row's wake in tests without a Temporal server."""

    api_app.state.workflow_waker = ignore


@pytest.fixture
def run_files(api_app, tmp_path):  # noqa: ANN001, ANN201
    """The bucket's named objects as a local folder, for the delete route."""
    from ge_api.plugin_run_files import plugin_run_files
    from ge_core.gcp_batch.objects import LocalNamedObjectStore

    store = LocalNamedObjectStore(tmp_path / "bucket")

    async def local():  # noqa: ANN202
        """The local folder, in place of the CAS bucket."""
        yield store

    api_app.dependency_overrides[plugin_run_files] = local
    yield store
    api_app.dependency_overrides.pop(plugin_run_files, None)


async def _analysis(
    session, group_id: UUID, *, by: str = OWNER, status: str = "failed", **fields
) -> Analysis:
    """A run-group analysis as a launch files one; `ready` carries its report tree."""
    tree = (
        {"manifest_digest": TREE, "file_count": 3, "unpacked_bytes": 120}
        if status == "ready"
        else {}
    )
    row = Analysis(
        target_kind="run_group",
        group_id=group_id,
        producer="run-analysis@0.4.0",
        agent="codex",
        submitted_by=by,
        status=status,
        **tree,
        **fields,
    )
    session.add(row)
    await session.flush()
    return row


async def _comparison(session, *sources: Analysis, by: str = OWNER) -> Analysis:
    """A saved comparison over *sources*, the first as its baseline."""
    row = Analysis(
        target_kind="comparison",
        baseline_analysis_id=sources[0].analysis_id,
        producer="run-analysis@0.4.0",
        agent="codex",
        submitted_by=by,
        status="failed",
    )
    session.add(row)
    await session.flush()
    for source in sources:
        session.add(
            AnalysisSource(
                analysis_id=row.analysis_id, source_analysis_id=source.analysis_id
            )
        )
    await session.flush()
    return row


async def _preview(client, analysis_id: UUID, user: str = OWNER):  # noqa: ANN001, ANN202
    """POST the delete preview as *user*."""
    return await client.post(
        f"/analyses/{analysis_id}/delete/preview", headers=as_user(user)
    )


async def _confirm(client, analysis_id: UUID, token: str, user: str = OWNER):  # noqa: ANN001, ANN202
    """POST the delete confirmation as *user*."""
    return await client.post(
        f"/analyses/{analysis_id}/delete",
        json={"preview_token": token},
        headers=as_user(user),
    )


async def _exists(session, analysis_id: UUID) -> bool:
    """Whether the row is still stored, read past the session's identity map."""
    return bool(
        await session.scalar(
            sa.select(sa.func.count()).where(Analysis.analysis_id == analysis_id)
        )
    )
