"""Comparison and recommendation-followup launch contracts."""

from __future__ import annotations

from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import Request
from test_analyses_api import OWNER, STRANGER, _custom_run_group, _job
from test_dataset_reads_api import two_publications  # noqa: F401 (fixture)
from test_plugin_runs_api import (
    ADMIN,
    _catalog_admits_the_model,  # noqa: F401 (autouse fixture)
    _counts,
    _deployment_has_its_gateway,  # noqa: F401 (autouse fixture)
    _launch,
    _own_pick,
    _set_up,
)

from ge_api.db.tables import Analysis
from ge_api.services import plugin_runs
from ge_api.testing import as_user


async def _recommendations_manifest(api_app) -> str:  # noqa: ANN001
    """A retained recommendation object, as the report publisher stores it."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    storage = api_app.state.services.storage
    raw = b'{"schema":1,"suggestions":[],"verdicts":[]}'
    blob = await storage.put_bytes(raw)
    manifest = await storage.put_bytes(
        encode_layer_manifest(
            [LayerEntry("recommendations.json", blob.digest, len(raw))]
        )
    )
    return manifest.digest


@pytest.mark.parametrize("private_previous", [False, True])
async def test_previous_analysis_is_authorized_and_part_of_launch_identity(
    client, session, users, api_app, private_previous
) -> None:
    """Prior recommendations require access and a distinct launch identity."""
    from uuid import uuid4

    await _set_up(client)
    await _own_pick(client, STRANGER)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    previous = Analysis(
        owner_only=private_previous,
        analysis_id=uuid4(),
        target_kind="run_group",
        group_id=(await _custom_run_group(session, OWNER)).group_id,
        producer="run-analysis@0.3.0",
        submitted_by=OWNER,
        status="ready",
        manifest_digest=await _recommendations_manifest(api_app),
        file_count=1,
        unpacked_bytes=10,
    )
    session.add(previous)
    await session.commit()
    plain = await _launch(client, group_id=group_id)
    contextual = await _launch(
        client, group_id=group_id, previous_analysis_id=previous.analysis_id
    )
    repeated = await _launch(
        client, group_id=group_id, previous_analysis_id=previous.analysis_id
    )
    assert contextual.status_code == 201, contextual.text
    assert repeated.json()["analysis_id"] == contextual.json()["analysis_id"]
    assert plain.json()["analysis_id"] != contextual.json()["analysis_id"]
    row = await session.get(Analysis, UUID(contextual.json()["analysis_id"]))
    assert row.previous_analysis_id == previous.analysis_id
    assert row.public_inputs is False
    assert row.owner_only is private_previous
    if private_previous:
        foreign = await _launch(
            client, ADMIN, group_id=group_id, previous_analysis_id=previous.analysis_id
        )
        assert foreign.status_code == 404
        path = f"/analyses/{row.analysis_id}"
        assert (await client.get(path, headers=as_user(ADMIN))).status_code == 404
        await session.delete(previous)
        await session.commit()
        assert (await client.get(path, headers=as_user(ADMIN))).status_code == 404
    strangers_group = (await _custom_run_group(session, STRANGER)).group_id
    denied = await _launch(
        client,
        STRANGER,
        group_id=strangers_group,
        previous_analysis_id=previous.analysis_id,
    )
    assert denied.status_code == 404


async def test_previous_analysis_must_be_ready(client, session, users) -> None:
    """A queued predecessor cannot supply recommendations."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    queued = await _launch(client, group_id=group_id)
    denied = await _launch(
        client, group_id=group_id, previous_analysis_id=queued.json()["analysis_id"]
    )
    assert denied.status_code == 404


async def test_comparison_pins_sources_and_cancel_keeps_children_running(
    client, session, users, monkeypatch
) -> None:
    """Comparison cancellation preserves its source analyses."""
    from ge_api.db.tables import AnalysisSource

    await _set_up(client)
    await _own_pick(client, STRANGER)
    first_group = (await _custom_run_group(session, OWNER)).group_id
    second_group = (await _custom_run_group(session, OWNER)).group_id
    first = (await _launch(client, group_id=first_group)).json()["analysis_id"]
    second = (await _launch(client, group_id=second_group)).json()["analysis_id"]
    validated = []
    original = plugin_runs.require_comparison_metrics

    async def track_validation(session, storage, source):
        """Count source artifact validation independently of authorization."""
        validated.append(source.analysis_id)
        await original(session, storage, source)

    monkeypatch.setattr(plugin_runs, "require_comparison_metrics", track_validation)
    comparison = await _launch(
        client, analysis_ids=[first, second], baseline_analysis_id=first
    )
    assert comparison.status_code == 201, comparison.text
    comparison_id = comparison.json()["analysis_id"]
    assert comparison.json()["target_kind"] == "comparison"
    assert set(comparison.json()["source_analysis_ids"]) == {first, second}
    assert comparison.json()["baseline_analysis_id"] == first
    repeated = await _launch(
        client, analysis_ids=[second, first], baseline_analysis_id=first
    )
    assert repeated.json()["analysis_id"] == comparison_id
    assert len(validated) == 2
    sources = list(
        await session.scalars(
            sa.select(AnalysisSource.source_analysis_id).where(
                AnalysisSource.analysis_id == UUID(comparison_id)
            )
        )
    )
    assert set(sources) == {UUID(first), UUID(second)}
    history = await client.get(
        f"/analyses?group_id={first_group}&comparisons=true", headers=as_user(OWNER)
    )
    assert history.status_code == 200, history.text
    assert [item["analysis_id"] for item in history.json()] == [comparison_id]
    denied = await _launch(
        client, STRANGER, analysis_ids=[first, second], baseline_analysis_id=first
    )
    assert denied.status_code == 404
    denied_read = await client.get(
        f"/analyses/{comparison_id}", headers=as_user(STRANGER)
    )
    assert denied_read.status_code == 404
    cancelled = await client.post(
        f"/analyses/{comparison_id}/cancel", headers=as_user(OWNER)
    )
    assert cancelled.status_code == 202
    for source_id in (first, second):
        source = await session.get(Analysis, UUID(source_id), populate_existing=True)
        assert source.status == "queued"
    bad_baseline = await _launch(
        client, analysis_ids=[first, second], baseline_analysis_id=comparison_id
    )
    assert bad_baseline.status_code == 422
    recursive = await _launch(
        client, analysis_ids=[first, comparison_id], baseline_analysis_id=first
    )
    assert recursive.status_code == 404


async def test_admin_private_recommendations_do_not_leak_to_target_owner(
    client, session, users, api_app
) -> None:
    """Private source reports stay private when used by an admin."""
    from uuid import uuid4

    await _set_up(client)
    source_group = (await _custom_run_group(session, STRANGER)).group_id
    target_group = (await _custom_run_group(session, OWNER)).group_id
    previous = Analysis(
        analysis_id=uuid4(),
        target_kind="run_group",
        group_id=source_group,
        producer="run-analysis@0.4.0",
        submitted_by=STRANGER,
        status="ready",
        manifest_digest=await _recommendations_manifest(api_app),
        file_count=1,
        unpacked_bytes=10,
    )
    session.add(previous)
    await session.commit()
    launched = await _launch(
        client, ADMIN, group_id=target_group, previous_analysis_id=previous.analysis_id
    )
    assert launched.status_code == 201, launched.text
    denied = await client.get(
        f"/analyses/{launched.json()['analysis_id']}", headers=as_user(OWNER)
    )
    assert denied.status_code == 404
    listed = await client.get(
        f"/analyses?group_id={target_group}", headers=as_user(OWNER)
    )
    assert listed.status_code == 200
    assert listed.json() == []


@pytest.mark.parametrize("agent", [None, "codex"])
async def test_comparison_refuses_unverified_or_pre_metrics_sources(
    client, session, users, api_app, agent
) -> None:
    """A missing metric contract is refused before a comparison is queued."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    group = (await _custom_run_group(session, OWNER)).group_id
    storage = api_app.state.services.storage
    summary = await storage.put_bytes(b"# Older report")
    manifest = await storage.put_bytes(
        encode_layer_manifest([LayerEntry("SUMMARY.md", summary.digest, 14)])
    )
    source = Analysis(
        target_kind="run_group",
        group_id=group,
        submitted_by=OWNER,
        producer="run-analysis@0.3.0",
        agent=agent,
        status="ready",
        manifest_digest=manifest.digest,
        file_count=1,
        unpacked_bytes=14,
    )
    session.add(source)
    await session.commit()
    other_group = (await _custom_run_group(session, OWNER)).group_id
    other = (await _launch(client, group_id=other_group)).json()["analysis_id"]
    response = await _launch(
        client,
        analysis_ids=[str(source.analysis_id), other],
        baseline_analysis_id=source.analysis_id,
    )
    assert response.status_code == 404, response.text
    assert "SE Analyze" in response.json()["detail"]["message"]


@pytest.mark.parametrize(
    "content",
    [
        None,
        "[]",
        "null",
        "not json",
        "[[]]",
        "{}",
        '{"suggestions":null}',
        '{"suggestions":{}}',
        '{"suggestions":"bad"}',
    ],
)
async def test_previous_recommendations_refused_before_queue(
    client, session, users, api_app, content
) -> None:
    """Missing or non-object recommendations fail admission, not worker staging."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    storage = api_app.state.services.storage
    summary = await storage.put_bytes(b"# Summary")
    entries = [LayerEntry("SUMMARY.md", summary.digest, 9)]
    if content is not None:
        raw = content.encode()
        blob = await storage.put_bytes(raw)
        entries.append(LayerEntry("recommendations.json", blob.digest, len(raw)))
    manifest = await storage.put_bytes(encode_layer_manifest(entries))
    source = Analysis(
        target_kind="run_group",
        group_id=(await _custom_run_group(session, OWNER)).group_id,
        submitted_by=OWNER,
        producer="run-analysis@0.4.0",
        status="ready",
        manifest_digest=manifest.digest,
        file_count=len(entries),
        unpacked_bytes=sum(e.size for e in entries),
    )
    session.add(source)
    await session.commit()
    group_id = (await _custom_run_group(session, OWNER)).group_id
    before = await _counts(session)
    response = await _launch(
        client, group_id=group_id, previous_analysis_id=source.analysis_id
    )
    assert response.status_code == 404, response.text
    assert "recommendations" in response.json()["detail"]["message"]
    assert await _counts(session) == before


async def test_comparison_admission_caps_metadata_before_metric_reads(
    client, session, users, api_app, monkeypatch
) -> None:
    """Oversized source sets are refused before any metrics body is decoded."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    storage = api_app.state.services.storage
    blob = await storage.put_bytes(b"{}")
    manifest = await storage.put_bytes(
        encode_layer_manifest(
            [LayerEntry("metrics.json", blob.digest, 12 * 1024 * 1024)]
        )
    )
    sources = []
    for _ in range(3):
        source = Analysis(
            target_kind="run_group",
            group_id=(await _custom_run_group(session, OWNER)).group_id,
            submitted_by=OWNER,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="ready",
            manifest_digest=manifest.digest,
            file_count=1,
            unpacked_bytes=12 * 1024 * 1024,
        )
        session.add(source)
        await session.flush()
        sources.append(str(source.analysis_id))
    await session.commit()
    validated = []

    async def track_validation(session, storage, source):
        """Record body validation, which the metadata budget must precede."""
        validated.append(source.analysis_id)

    monkeypatch.setattr(plugin_runs, "require_comparison_metrics", track_validation)
    response = await _launch(
        client, analysis_ids=sources, baseline_analysis_id=sources[0]
    )
    assert response.status_code == 404, response.text
    assert "32 MiB" in response.json()["detail"]["message"]
    assert validated == []


@pytest.mark.parametrize("source_status", ["failed", "cancelled", "queued"])
async def test_comparison_launch_refuses_terminal_sources(
    client, session, users, source_status
) -> None:
    """Terminal sources are refused; unfinished sources may still complete."""
    await _set_up(client)
    source_ids = []
    for _ in range(2):
        group = (await _custom_run_group(session, OWNER)).group_id
        source_ids.append((await _launch(client, group_id=group)).json()["analysis_id"])
    source = await session.get(Analysis, UUID(source_ids[0]))
    source.status = source_status
    await session.commit()
    before = await _counts(session)
    response = await _launch(
        client, analysis_ids=source_ids, baseline_analysis_id=source_ids[0]
    )
    assert response.status_code == (201 if source_status == "queued" else 404), (
        response.text
    )
    if source_status != "queued":
        assert await _counts(session) == before


async def test_comparison_slots_precede_auth_sql_and_session_checkout(
    client, api_app, engine, users, monkeypatch
) -> None:
    """Waiters acquire no SQL connection, and cancellation releases admission."""
    import asyncio
    from uuid import uuid4

    from anyio import CancelScope
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.deps import get_current_user, get_session
    from ge_api.routers import analyses as routes

    principal = await api_app.state.services.identity.authenticate(as_user(OWNER))
    entered = asyncio.Event()
    release = asyncio.Event()
    counts = {"auth": 0, "session": 0, "sql": 0, "open": 0, "peak": 0}
    factory = async_sessionmaker(engine)

    async def auth(request: Request):
        """Authentication opens a connection like the database-backed provider."""
        counts["auth"] += 1
        async with engine.connect() as connection:
            await connection.execute(sa.text("SELECT 1"))
            counts["sql"] += 1
        return principal

    async def session_dependency(request: Request):
        """Hold a checked-out transaction until dependency cleanup completes."""
        comparison = bool((await request.json()).get("analysis_ids"))
        async with factory() as db:
            await db.execute(sa.text("SELECT 1"))
            counts["sql"] += 1
            counts["session"] += 1
            if comparison:
                counts["open"] += 1
                counts["peak"] = max(counts["peak"], counts["open"])
            try:
                yield db
            finally:
                with CancelScope(shield=True):
                    await db.rollback()
                    await db.close()
                    if comparison:
                        counts["open"] -= 1

    async def launch(session, services, api, spec, principal, name, **kwargs):
        """Pause admitted comparisons before returning a normal route refusal."""
        if spec.analysis_ids:
            if counts["open"] >= 2:
                entered.set()
            await release.wait()
        raise plugin_runs.PluginRunRefused("test completed", code="target_missing")

    monkeypatch.setitem(api_app.dependency_overrides, get_current_user, auth)
    monkeypatch.setitem(api_app.dependency_overrides, get_session, session_dependency)
    monkeypatch.setattr(routes, "launch_plugin_run", launch)
    source_ids = [str(uuid4()), str(uuid4())]
    tasks = [
        asyncio.create_task(
            _launch(client, analysis_ids=source_ids, baseline_analysis_id=source_ids[0])
        )
        for _ in range(5)
    ]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert counts == {"auth": 2, "session": 2, "sql": 4, "open": 2, "peak": 2}
        ordinary = await asyncio.wait_for(_launch(client, job_ids=[uuid4()]), 2)
        assert ordinary.status_code == 404
        assert counts["auth"] == 3
        tasks[-1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[-1]
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert counts["open"] == 0
    assert counts["peak"] == 2
    assert (
        counts["auth"] == 5
    )  # Four comparisons and the ordinary request; one waiter cancelled.
    retry = await asyncio.wait_for(
        _launch(client, analysis_ids=source_ids, baseline_analysis_id=source_ids[0]), 2
    )
    assert retry.status_code == 404


async def test_comparison_auth_refusals_release_slots_before_launch(
    client, api_app, monkeypatch
) -> None:
    """Repeated authentication refusals cannot leak either admission slot."""
    import asyncio
    from uuid import uuid4

    from ge_api.comparison_limits import comparison_admission_slots
    from ge_api.deps import get_session

    async def unauthenticated(headers):
        """An identity provider refuses a missing or invalid credential."""
        return None

    async def forbidden_session():
        """Unauthenticated requests must never reach the route session."""
        raise AssertionError("unauthenticated launch opened its route session")

    monkeypatch.setattr(
        api_app.state.services.identity, "authenticate", unauthenticated
    )
    monkeypatch.setitem(api_app.dependency_overrides, get_session, forbidden_session)
    source_ids = [str(uuid4()), str(uuid4())]
    for _ in range(3):
        response = await asyncio.wait_for(
            client.post(
                "/analyses/launch",
                json={
                    "analysis_ids": source_ids,
                    "baseline_analysis_id": source_ids[0],
                },
            ),
            2,
        )
        assert response.status_code == 401
    slots = comparison_admission_slots()
    for _ in range(2):
        await asyncio.wait_for(slots.acquire(), 2)
    slots.release()
    slots.release()


@pytest.mark.parametrize(
    "source_kind,target_kind",
    [
        ("jobs", "jobs"),
        ("round", "round"),
        ("run_group", "jobs"),
        ("jobs", "run_group"),
    ],
)
async def test_recommendation_followups_refuse_unsupported_target_aliases(
    client,
    session,
    users,
    api_app,
    two_publications,  # noqa: F811
    source_kind,
    target_kind,
) -> None:
    """Only distinct run groups can supply and evaluate recommendation context."""
    from test_dataset_reads_api import _stored_round

    from ge_api.db.tables import AnalysisJob

    await _set_up(client)
    group = await _custom_run_group(session, OWNER)
    job = await _job(session, OWNER)
    stored = await _stored_round(session, two_publications["alpha"])
    previous = Analysis(
        target_kind=source_kind,
        group_id=group.group_id if source_kind == "run_group" else None,
        round_id=stored.round_id if source_kind == "round" else None,
        round_revision=stored.revision if source_kind == "round" else None,
        producer="run-analysis@0.4.0",
        submitted_by=OWNER,
        status="ready",
        manifest_digest=await _recommendations_manifest(api_app),
        file_count=1,
        unpacked_bytes=10,
    )
    session.add(previous)
    await session.flush()
    if source_kind == "jobs":
        session.add(AnalysisJob(analysis_id=previous.analysis_id, job_id=job.job_id))
    await session.commit()
    target = {
        "jobs": {"job_ids": [job.job_id]},
        "round": {"round_id": stored.round_id},
        "run_group": {"group_id": group.group_id},
    }[target_kind]
    before = await _counts(session)
    response = await _launch(
        client, previous_analysis_id=previous.analysis_id, **target
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "same_run"
    assert "distinct run groups" in response.json()["detail"]["message"]
    assert await _counts(session) == before


async def test_comparison_admission_counts_encoded_snapshot_and_metadata(
    client, session, users, api_app, monkeypatch
):
    """Escaping and metadata count against the admission budget."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    storage = api_app.state.services.storage
    entries = []
    for path, content in {
        "SUMMARY.md": '"' * 300,
        "metrics.json": '{"schema":1,"extractor_version":1,"executions":[]}',
        "recommendations.json": '{"suggestions":[]}',
    }.items():
        raw = content.encode()
        stored = await storage.put_bytes(raw)
        entries.append(LayerEntry(path, stored.digest, len(raw)))
    manifest = await storage.put_bytes(encode_layer_manifest(entries))
    sources = []
    for _ in range(2):
        row = Analysis(
            target_kind="run_group",
            group_id=(await _custom_run_group(session, OWNER)).group_id,
            submitted_by=OWNER,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="ready",
            manifest_digest=manifest.digest,
            file_count=3,
            unpacked_bytes=sum(e.size for e in entries),
        )
        session.add(row)
        await session.flush()
        sources.append(str(row.analysis_id))
    await session.commit()
    assert 2 * sum(e.size for e in entries) < 1500
    monkeypatch.setattr(plugin_runs, "MAX_COMPARISON_INPUT_BYTES", 1500)
    before = await _counts(session)
    response = await _launch(
        client, analysis_ids=sources, baseline_analysis_id=sources[0]
    )
    assert response.status_code == 404, response.text
    assert "comparison inputs exceed" in response.json()["detail"]["message"]
    assert await _counts(session) == before


@pytest.mark.parametrize(
    "metrics",
    [
        '{"schema":',
        '{"schema":2,"extractor_version":1,"executions":[]}',
        '{"schema":1,"extractor_version":2,"executions":[]}',
        '{"schema":1,"extractor_version":1,"executions":{}}',
    ],
)
async def test_comparison_rejects_invalid_metrics_before_queueing(
    client, session, users, api_app, metrics
):
    """Malformed and unsupported retained reports cannot create a comparison launch."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    storage = api_app.state.services.storage
    sources = []
    for content in ('{"schema":1,"extractor_version":1,"executions":[]}', metrics):
        entries = []
        for path, text in {
            "SUMMARY.md": "# Analysis",
            "metrics.json": content,
            "recommendations.json": '{"suggestions":[]}',
        }.items():
            raw = text.encode()
            blob = await storage.put_bytes(raw)
            entries.append(LayerEntry(path, blob.digest, len(raw)))
        manifest = await storage.put_bytes(encode_layer_manifest(entries))
        source = Analysis(
            target_kind="run_group",
            group_id=(await _custom_run_group(session, OWNER)).group_id,
            submitted_by=OWNER,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="ready",
            manifest_digest=manifest.digest,
            file_count=3,
            unpacked_bytes=sum(entry.size for entry in entries),
        )
        session.add(source)
        await session.flush()
        sources.append(str(source.analysis_id))
    await session.commit()
    before = await _counts(session)
    response = await _launch(
        client, analysis_ids=sources, baseline_analysis_id=sources[0]
    )
    assert response.status_code == 404, response.text
    assert response.json()["detail"]["code"] == "target_missing"
    assert "unsupported comparison metrics" in response.json()["detail"]["message"]
    assert await _counts(session) == before
