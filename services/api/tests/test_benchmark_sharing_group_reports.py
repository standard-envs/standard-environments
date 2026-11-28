"""A run group's reports reach a share reader only while they can open its trials."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from test_analyses_api import GZIP, _report
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group
from test_group_void_rerun import _shared_job
from test_sync_reads import _token, sync_enabled  # noqa: F401 (fixture)

from ge_api.db.tables import Trial
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.analyses import (
    AnalysisTarget,
    AnalysisTargetMissing,
    AnalysisTargetSpec,
    resolve_target,
)
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


async def test_a_trial_hidden_from_a_share_reader_hides_the_groups_report(
    client,
    session,
    users,
    tmp_path,
    sync_enabled,  # noqa: F811
):
    """A trial the reader cannot open hides the group's report from their list, detail,
    file, comparison-source and Zero grant reads; the owner reads it throughout."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    # The upload's rollback expires this session's rows, so the test keeps the id.
    _, trials, _, _ = await _shared_job(
        session, group, tasks[0], rewards=(1.0,), voids=0
    )
    trial_id = trials[0].trial_id
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.commit()
    published = await client.post(
        f"/analyses?group_id={group.group_id}&producer=run-analysis",
        content=_report(tmp_path / "report"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert published.status_code == 201, published.text
    report_id = published.json()["analysis_id"]
    detail = f"/analyses/{report_id}"
    reads = [detail, f"{detail}/files/content?path=SUMMARY.md"]
    sources = AnalysisTargetSpec(
        kind=AnalysisTarget.COMPARISON, analysis_ids=(UUID(report_id),)
    )

    async def assert_reader_sees(user: str, visible: bool) -> None:
        """*user*'s five reads of the report all show it, or all leave it out."""
        for path in reads:
            response = await client.get(path, headers=as_user(user))
            assert response.status_code == (200 if visible else 404), response.text
        granted = await client.post(
            "/sync/authorize",
            headers={"authorization": f"Bearer {await _token(client, user)}"},
            json={"resources": [{"kind": "analysis", "id": report_id}]},
        )
        assert granted.status_code == 200, granted.text
        assert [
            row["id"] for row in granted.json()["allowed"] if row["kind"] == "analysis"
        ] == ([report_id] if visible else [])
        listed = await client.get(
            f"/analyses?group_id={group.group_id}", headers=as_user(user)
        )
        assert listed.status_code == 200, listed.text
        assert [row["analysis_id"] for row in listed.json()] == (
            [report_id] if visible else []
        )
        principal = Principal(user_id=user, role=Role.CONTRIBUTOR)
        if visible:
            found = await resolve_target(session, sources, principal)
            assert [str(row.analysis_id) for row in found] == [report_id]
        else:
            with pytest.raises(AnalysisTargetMissing):
                await resolve_target(session, sources, principal)

    async def set_owner_only(value: bool) -> None:
        """Flip the group's one trial between owner-only and readable."""
        await session.execute(
            sa.update(Trial).where(Trial.trial_id == trial_id).values(owner_only=value)
        )
        await session.commit()

    await assert_reader_sees(STRANGER, True)
    await set_owner_only(True)
    await assert_reader_sees(STRANGER, False)
    await assert_reader_sees(OWNER, True)
    await set_owner_only(False)
    await assert_reader_sees(STRANGER, True)
