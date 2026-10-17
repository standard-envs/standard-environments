"""Named-job reports require every input to remain readable through sharing."""

import pytest
from test_analyses_api import GZIP, _job, _report
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group, _trial

from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user


@pytest.mark.parametrize("other_kind", ["shared", "retry", "unshared", "owner_only"])
async def test_named_report_requires_all_shared_jobs(
    client, session, users, tmp_path, other_kind
):
    """Read all-shared inputs, including retries, but refuse mixed or private inputs."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    first, _ = await _trial(session, group, tasks[0])
    if other_kind == "unshared":
        second = await _job(session, OWNER)
    else:
        second, _ = await _trial(
            session,
            group,
            tasks[0],
            retry_of=first if other_kind == "retry" else None,
            member=other_kind != "retry",
        )
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        granted_by=OWNER,
        can_edit=False,
    )
    session.add(grant)
    await session.commit()
    published = await client.post(
        f"/analyses?job_id={first.job_id}&job_id={second.job_id}&producer=run-analysis",
        content=_report(tmp_path / "report"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert published.status_code == 201, published.text
    assert published.json()["group_id"] is None
    assert published.json()["target_kind"] == "jobs"
    report_id = published.json()["analysis_id"]
    detail = f"/analyses/{report_id}"
    if other_kind == "owner_only":
        second.harbor_job_config = {"owner_only": True}
        await session.commit()
    allowed = other_kind in {"shared", "retry"}
    for path in [detail, f"{detail}/files/content?path=SUMMARY.md"]:
        response = await client.get(path, headers=as_user(STRANGER))
        assert response.status_code == (200 if allowed else 404), response.text
        assert (await client.get(path, headers=as_user("dev-lab"))).status_code == 404
    listed = await client.get(
        f"/analyses?job_id={first.job_id}", headers=as_user(STRANGER)
    )
    assert listed.status_code == 200, listed.text
    assert [row["analysis_id"] for row in listed.json()] == (
        [report_id] if allowed else []
    )
    assert (await client.get(detail, headers=as_user(OWNER))).status_code == 200
    await session.delete(grant)
    await session.commit()
    assert (await client.get(detail, headers=as_user(STRANGER))).status_code == 404
    assert (
        await client.get(
            f"{detail}/files/content?path=SUMMARY.md", headers=as_user(STRANGER)
        )
    ).status_code == 404
