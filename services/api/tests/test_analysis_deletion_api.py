"""Deleting an analysis: its launcher or an admin deletes a finished one with every
comparison built on it, follow-ups keep their report, and the files go too."""

from __future__ import annotations

import asyncio
import time
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_analyses_api import OWNER, STRANGER, _custom_run_group

from ge_api.db.tables import (
    Analysis,
    AnalysisSource,
    AnalysisUsageFinalization,
    DeletedAnalysisTree,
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


async def test_the_launcher_deletes_a_finished_analysis(client, session, users) -> None:
    """Preview names the one analysis; the confirm deletes it and reads say so."""
    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    await session.commit()

    read = await client.get(f"/analyses/{row.analysis_id}", headers=as_user(OWNER))
    preview = await _preview(client, row.analysis_id)
    confirm = await _confirm(client, row.analysis_id, preview.json()["preview_token"])

    assert read.json()["can_delete"] is True
    assert preview.status_code == 200, preview.text
    assert preview.json()["analysis_ids"] == [str(row.analysis_id)]
    assert preview.json()["comparisons"] == 0
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["deleted_analysis_ids"] == [str(row.analysis_id)]
    assert not await _exists(session, row.analysis_id)


async def test_deleted_analyses_wake_their_exact_workflows_after_commit(
    client, session, users, api_app
) -> None:
    """The committed delete signals the exact workflow for every deleted comparison."""
    from ge_core.run_plugins import plugin_run_workflow_id

    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    comparison = await _comparison(session, row)
    await session.commit()
    woken: list[str] = []
    wake_check = asyncio.Lock()

    async def wake(*, workflow_id: str) -> None:
        """Check the row is gone before its workflow receives the wake."""
        async with wake_check:
            assert not await _exists(session, UUID(workflow_id.split("/")[1]))
        woken.append(workflow_id)

    api_app.state.workflow_waker = wake
    preview = await _preview(client, row.analysis_id)
    confirm = await _confirm(client, row.analysis_id, preview.json()["preview_token"])

    assert confirm.status_code == 200, confirm.text
    assert set(woken) == {
        plugin_run_workflow_id(row.analysis_id),
        plugin_run_workflow_id(comparison.analysis_id),
    }


async def test_analysis_delete_wakes_overlap_and_wait_for_one_waker_window(
    client, session, users, api_app
) -> None:
    """Several committed delete wakes overlap, so their wait is one waker window."""
    from ge_core.run_plugins import plugin_run_workflow_id

    request_samples: list[float] = []
    wake_windows: list[float] = []
    peaks: list[int] = []
    for _ in range(3):
        group = await _custom_run_group(session, OWNER)
        row = await _analysis(session, group.group_id)
        comparisons = [await _comparison(session, row) for _ in range(3)]
        await session.commit()
        active = peak = 0
        first_started: float | None = None
        last_finished: float | None = None
        woken: list[str] = []

        async def wake(*, workflow_id: str, woken_ids: list[str] = woken) -> None:
            """Model a 50 ms workflow wake while measuring overlap."""
            nonlocal active, peak, first_started, last_finished
            active += 1
            peak = max(peak, active)
            first_started = first_started or time.perf_counter()
            try:
                await asyncio.sleep(0.05)
            finally:
                last_finished = time.perf_counter()
                active -= 1
            woken_ids.append(workflow_id)

        api_app.state.workflow_waker = wake
        preview = await _preview(client, row.analysis_id)
        started = time.perf_counter()
        confirm = await _confirm(
            client, row.analysis_id, preview.json()["preview_token"]
        )
        request_samples.append((time.perf_counter() - started) * 1000)
        peaks.append(peak)

        assert confirm.status_code == 200, confirm.text
        assert first_started is not None and last_finished is not None
        wake_windows.append((last_finished - first_started) * 1000)
        assert set(woken) == {
            plugin_run_workflow_id(analysis.analysis_id)
            for analysis in [row, *comparisons]
        }
        for analysis in [row, *comparisons]:
            assert not await _exists(session, analysis.analysis_id)

    print(
        f"analysis_delete_request_ms={request_samples} "
        f"wake_window_ms={wake_windows} peak_inflight={peaks} items=4 delay_ms=50"
    )
    assert peaks == [4, 4, 4]
    assert max(wake_windows) < 100


async def test_a_queued_analysis_is_cancelled_before_it_is_deleted(
    client, session, users
) -> None:
    """A running analysis offers no delete and the preview refuses it."""
    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id, status="queued")
    await session.commit()

    read = await client.get(f"/analyses/{row.analysis_id}", headers=as_user(OWNER))
    preview = await _preview(client, row.analysis_id)

    assert read.json()["can_delete"] is False
    assert preview.status_code == 409, preview.text
    assert preview.json()["detail"]["code"] == "running"
    assert await _exists(session, row.analysis_id)


async def test_only_its_launcher_or_an_admin_deletes_it(client, session, users) -> None:
    """An admin's launch on the owner's group reads for the owner but is not theirs to
    delete; a stranger cannot read it at all; the admin deletes it."""
    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id, by=ADMIN)
    await session.commit()

    owner = await _preview(client, row.analysis_id, OWNER)
    stranger = await _preview(client, row.analysis_id, STRANGER)
    admin = await _preview(client, row.analysis_id, ADMIN)

    assert owner.status_code == 403, owner.text
    assert stranger.status_code == 404, stranger.text
    assert admin.status_code == 200, admin.text
    deleted = await _confirm(
        client, row.analysis_id, admin.json()["preview_token"], ADMIN
    )
    assert deleted.status_code == 200, deleted.text
    assert not await _exists(session, row.analysis_id)


async def test_comparisons_built_on_it_go_with_it(client, session, users) -> None:
    """A comparison naming it as baseline, one naming it as a source, and one built on
    that comparison all go; an unrelated source analysis stays."""
    group = await _custom_run_group(session, OWNER)
    other = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    kept = await _analysis(session, other.group_id)
    as_baseline = await _comparison(session, row, kept)
    as_source = await _comparison(session, kept, row)
    nested = await _comparison(session, as_source, kept)
    await session.commit()

    preview = await _preview(client, row.analysis_id)
    confirm = await _confirm(client, row.analysis_id, preview.json()["preview_token"])

    gone = {
        row.analysis_id,
        as_baseline.analysis_id,
        as_source.analysis_id,
        nested.analysis_id,
    }
    assert preview.status_code == 200, preview.text
    assert {UUID(i) for i in preview.json()["analysis_ids"]} == gone
    assert preview.json()["comparisons"] == 3
    assert confirm.status_code == 200, confirm.text
    for analysis_id in gone:
        assert not await _exists(session, analysis_id)
    assert await _exists(session, kept.analysis_id)
    left = await session.scalar(sa.select(sa.func.count()).select_from(AnalysisSource))
    assert left == 0


async def test_another_users_comparison_refuses_the_owners_delete(
    client, session, users
) -> None:
    """The owner cannot remove an admin's comparison by deleting its source; the admin
    may delete both."""
    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    theirs = await _comparison(session, row, by=ADMIN)
    await session.commit()

    owner = await _preview(client, row.analysis_id, OWNER)
    admin = await _preview(client, row.analysis_id, ADMIN)
    hidden = await client.get(f"/analyses/{theirs.analysis_id}", headers=as_user(OWNER))
    confirm = await _confirm(
        client, row.analysis_id, admin.json()["preview_token"], OWNER
    )

    assert hidden.status_code == 404, hidden.text
    assert owner.status_code == 403, owner.text
    assert confirm.status_code == 403, confirm.text
    for response in (owner, confirm):
        assert response.json()["detail"] == {
            "code": "forbidden",
            "message": "this analysis cannot be deleted",
        }
    assert admin.status_code == 200, admin.text
    assert admin.json()["comparisons"] == 1
    assert await _exists(session, theirs.analysis_id)


@pytest.mark.parametrize("followup_author", [OWNER, STRANGER])
async def test_a_follow_up_keeps_its_report_and_loses_only_the_link(
    client, session, users, followup_author
) -> None:
    """Principal (2026-10-14): links stay until removed; a deleted predecessor clears
    the follow-up's link and leaves its report."""
    group = await _custom_run_group(session, OWNER)
    later = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    followup = await _analysis(
        session,
        later.group_id,
        by=followup_author,
        status="ready",
        previous_analysis_id=row.analysis_id,
    )
    await session.commit()

    preview = await _preview(client, row.analysis_id)
    confirm = await _confirm(client, row.analysis_id, preview.json()["preview_token"])

    assert preview.json()["cleared_followups"] == 1
    assert confirm.status_code == 200, confirm.text
    assert await _exists(session, followup.analysis_id)
    link = await session.scalar(
        sa.select(Analysis.previous_analysis_id).where(
            Analysis.analysis_id == followup.analysis_id
        )
    )
    assert link is None
    retained = (
        await session.execute(
            sa.select(
                Analysis.submitted_by, Analysis.status, Analysis.manifest_digest
            ).where(Analysis.analysis_id == followup.analysis_id)
        )
    ).one()
    assert retained == (followup_author, "ready", TREE)


async def test_a_confirm_refuses_once_the_set_has_changed(
    client, session, users
) -> None:
    """A comparison saved after the preview would go unseen, so the confirm refuses
    and deletes nothing."""
    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    await session.commit()
    token = (await _preview(client, row.analysis_id)).json()["preview_token"]
    late = await _comparison(session, row)
    await session.commit()

    confirm = await _confirm(client, row.analysis_id, token)

    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"]["code"] == "stale"
    assert await _exists(session, row.analysis_id)
    assert await _exists(session, late.analysis_id)


async def test_a_delete_frees_the_reports_tree_and_run_files(
    client, session, users, run_files
) -> None:
    """The report root waits for the content-store sweep; the run's result and traces
    under `plugin-runs/<id>/` go at once, and another run's stay."""
    from ge_core.plugin_exec import run_files as run_prefix

    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id, status="ready")
    other = await _analysis(session, group.group_id)
    await session.commit()
    await run_files.write(run_prefix(row.analysis_id) + "result.json", b"{}")
    await run_files.write(run_prefix(row.analysis_id) + "traces/codex.jsonl", b"{}")
    await run_files.write(run_prefix(other.analysis_id) + "result.json", b"{}")

    preview = await _preview(client, row.analysis_id)
    confirm = await _confirm(client, row.analysis_id, preview.json()["preview_token"])

    assert confirm.status_code == 200, confirm.text
    recorded = await session.scalars(sa.select(DeletedAnalysisTree.manifest_digest))
    assert list(recorded) == [TREE]
    assert not await run_files.exists(run_prefix(row.analysis_id) + "result.json")
    assert not await run_files.exists(
        run_prefix(row.analysis_id) + "traces/codex.jsonl"
    )
    assert await run_files.exists(run_prefix(other.analysis_id) + "result.json")


async def test_a_follow_up_saved_after_the_preview_refuses_the_confirm(
    client, session, users
) -> None:
    """The preview counted the links it clears; a new one makes the confirm stale."""
    group = await _custom_run_group(session, OWNER)
    later = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    await session.commit()
    token = (await _preview(client, row.analysis_id)).json()["preview_token"]
    followup = await _analysis(
        session, later.group_id, previous_analysis_id=row.analysis_id
    )
    await session.commit()

    confirm = await _confirm(client, row.analysis_id, token)

    assert confirm.status_code == 409, confirm.text
    assert await _exists(session, row.analysis_id)
    link = await session.scalar(
        sa.select(Analysis.previous_analysis_id).where(
            Analysis.analysis_id == followup.analysis_id
        )
    )
    assert link == row.analysis_id


async def test_a_queued_follow_up_refuses_the_delete(client, session, users) -> None:
    """Review (Sonnet, 5ed104bb3): a queued follow-up stages its predecessor's
    recommendations when it starts, so its link is not cleared under it."""
    group = await _custom_run_group(session, OWNER)
    later = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    followup = await _analysis(
        session, later.group_id, status="queued", previous_analysis_id=row.analysis_id
    )
    await session.commit()

    preview = await _preview(client, row.analysis_id)

    assert preview.status_code == 409, preview.text
    assert preview.json()["detail"]["code"] == "running"
    link = await session.scalar(
        sa.select(Analysis.previous_analysis_id).where(
            Analysis.analysis_id == followup.analysis_id
        )
    )
    assert link == row.analysis_id


async def test_a_failed_file_delete_keeps_the_rows(session, users) -> None:
    """Review (Sonnet, 5ed104bb3): the rows are flushed, not committed, before the
    run files go, so a failing store leaves every row for Delete again to retry."""
    from ge_api.services.analysis_deletion import (
        delete_analysis,
        preview_analysis_deletion,
    )
    from ge_core.adapters import DEFAULT_FIXTURES

    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    comparison = await _comparison(session, row)
    await session.commit()
    principal = next(p for p in DEFAULT_FIXTURES if p.user_id == OWNER)
    ids = (row.analysis_id, comparison.analysis_id)
    token = (await preview_analysis_deletion(session, row, principal)).preview_token

    class FailingStore:
        """A bucket whose delete fails, as a GCS outage would."""

        async def read_prefix(self, name: str, max_bytes: int) -> bytes:
            """The result never arrived before this deletion attempt."""
            raise FileNotFoundError(name)

        async def delete_prefix(self, prefix: str) -> int:
            """Fail every delete."""
            raise OSError("bucket unavailable")

    with pytest.raises(OSError):
        await delete_analysis(session, row, principal, token, FailingStore())
    await session.rollback()

    for analysis_id in ids:
        assert await _exists(session, analysis_id)


async def test_a_cancelled_launch_becomes_deletable(client, session, users) -> None:
    """A queued analysis offers no delete; once cancelled, the cancel's own read says
    it may be deleted and the delete goes through."""
    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id, status="queued")
    await session.commit()

    cancelled = await client.post(
        f"/analyses/{row.analysis_id}/cancel", headers=as_user(OWNER)
    )
    preview = await _preview(client, row.analysis_id)
    confirm = await _confirm(client, row.analysis_id, preview.json()["preview_token"])

    assert cancelled.status_code == 202, cancelled.text
    assert cancelled.json()["can_delete"] is True
    assert preview.status_code == 200, preview.text
    assert confirm.status_code == 200, confirm.text
    assert not await _exists(session, row.analysis_id)


async def test_deleting_a_shared_report_renews_its_cleanup_marker(
    client, session, users
) -> None:
    """A second delete cannot be forgotten by a sweep holding the first marker."""
    from datetime import UTC, datetime

    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id, status="ready")
    before = datetime(2020, 1, 1, tzinfo=UTC)
    session.add(DeletedAnalysisTree(manifest_digest=TREE, deleted_at=before))
    await session.commit()

    preview = await _preview(client, row.analysis_id)
    confirm = await _confirm(client, row.analysis_id, preview.json()["preview_token"])

    assert confirm.status_code == 200, confirm.text
    renewed = await session.scalar(sa.select(DeletedAnalysisTree.deleted_at))
    assert renewed is not None and renewed > before


async def test_delete_retains_run_attribution_and_usage(client, session, users) -> None:
    """Report deletion keeps immutable attribution without report content."""
    from ge_api.db.tables import DeletedAnalysisRun

    group = await _custom_run_group(session, OWNER)
    row = await _analysis(
        session,
        group.group_id,
        execution="execution",
        input_tokens=12,
        output_tokens=34,
    )
    await session.commit()
    preview = await _preview(client, row.analysis_id)
    response = await _confirm(client, row.analysis_id, preview.json()["preview_token"])
    assert response.status_code == 200
    audit = await session.get(DeletedAnalysisRun, row.analysis_id)
    assert audit is not None
    assert (audit.submitted_by, audit.deleted_by, audit.execution, audit.status) == (
        OWNER,
        OWNER,
        "execution",
        "failed",
    )
    assert (audit.input_tokens, audit.output_tokens) == (12, 34)
    assert audit.agent == "codex"
    with pytest.raises(sa.exc.DBAPIError, match="immutable"):
        async with session.begin_nested():
            await session.execute(
                sa.update(DeletedAnalysisRun).values(deleted_by="someone else")
            )


async def test_preview_ignores_a_comparison_deleted_between_plan_reads(
    session, users, monkeypatch
) -> None:
    """A dependent disappearing after its link was read does not break the preview."""
    from ge_api.services.analysis_deletion import preview_analysis_deletion
    from ge_core.adapters import DEFAULT_FIXTURES

    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    comparison = await _comparison(session, row)
    original = session.scalars
    deleted = False

    async def remove_before_fetch(statement, *args, **kwargs):
        """Remove the linked comparison just before the planner reads its row."""
        nonlocal deleted
        if not deleted and statement.column_descriptions[0].get("entity") is Analysis:
            deleted = True
            await session.execute(
                sa.delete(Analysis).where(
                    Analysis.analysis_id == comparison.analysis_id
                )
            )
        return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "scalars", remove_before_fetch)
    principal = next(p for p in DEFAULT_FIXTURES if p.user_id == OWNER)
    preview = await preview_analysis_deletion(session, row, principal)
    assert preview.analysis_ids == [row.analysis_id] and preview.comparisons == 0


async def test_deleted_run_only_accepts_one_late_execution_handle(
    session, users
) -> None:
    """Audit fields stay fixed, while an unknown shutdown handle can be filled once."""
    from uuid import uuid4

    from ge_api.db.tables import DeletedAnalysisRun

    audit = DeletedAnalysisRun(
        analysis_id=uuid4(), deleted_by=OWNER, status="cancelled"
    )
    session.add(audit)
    await session.flush()
    assert audit.input_tokens is None and audit.output_tokens is None
    await session.execute(
        sa.update(DeletedAnalysisRun).values(execution="late-execution")
    )
    with pytest.raises(sa.exc.DBAPIError, match="immutable"):
        async with session.begin_nested():
            await session.execute(
                sa.update(DeletedAnalysisRun).values(execution="replacement")
            )
    with pytest.raises(sa.exc.DBAPIError, match="immutable"):
        async with session.begin_nested():
            await session.execute(sa.delete(DeletedAnalysisRun))


@pytest.mark.parametrize("report", [TREE, None])
async def test_delete_keeps_unfiled_result_tree_for_manual_cleanup(
    client, session, users, run_files, report
) -> None:
    """Deleting a cancelled run retains the report root before removing result.json."""
    from ge_core.plugin_exec import PluginResult, result_name

    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id, status="cancelled")
    await session.commit()
    await run_files.write(
        result_name(row.analysis_id),
        PluginResult(exit_code=0, report=report, usage={"output_tokens": 7})
        .model_dump_json()
        .encode(),
    )
    preview = await _preview(client, row.analysis_id)
    response = await _confirm(client, row.analysis_id, preview.json()["preview_token"])
    assert response.status_code == 200, response.text
    assert (await session.get(DeletedAnalysisTree, TREE) is not None) == bool(report)
    usage = await session.get(AnalysisUsageFinalization, row.analysis_id)
    assert usage is not None and usage.output_tokens == 7
    assert not await run_files.exists(result_name(row.analysis_id))


@pytest.mark.parametrize("failure", ["prefix", "commit"])
async def test_result_roots_survive_a_later_prefix_failure(
    isolated_engine, tmp_path, monkeypatch, failure
):
    """Known roots remain durable when a cascading file deletion rolls back its rows."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.analysis_deletion import (
        delete_analysis,
        preview_analysis_deletion,
    )
    from ge_core.gcp_batch.objects import LocalNamedObjectStore
    from ge_core.models.user import Role
    from ge_core.plugin_exec import PluginResult, result_name
    from ge_core.ports.identity import Principal

    class FailSecondDelete(LocalNamedObjectStore):
        """Delete one result document, then fail the next prefix removal."""

        calls = 0

        async def delete_prefix(self, prefix: str) -> int:
            """Preserve the later result while removing the first one."""
            self.calls += 1
            if failure == "prefix" and self.calls == 2:
                raise OSError("later prefix failed")
            return await super().delete_prefix(prefix)

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    store = FailSecondDelete(tmp_path / "results")
    principal = Principal(user_id="operator", role=Role.ADMIN)
    roots = {"sha256:" + digit * 64 for digit in ("a", "b")}
    async with factory() as session:
        root = Analysis(
            target_kind="jobs", producer="run-analysis@0.4.0", status="cancelled"
        )
        session.add(root)
        await session.flush()
        comparison = await _comparison(session, root, by=None)
        comparison_id, root_id = comparison.analysis_id, root.analysis_id
        await session.commit()
        counts = {root_id: 8, comparison_id: 9}
        for analysis_id, digest in zip(
            (root_id, comparison_id), sorted(roots), strict=True
        ):
            await store.write(
                result_name(analysis_id),
                PluginResult(
                    exit_code=0,
                    report=digest,
                    usage={"output_tokens": counts[analysis_id]},
                )
                .model_dump_json()
                .encode(),
            )
        token = (
            await preview_analysis_deletion(session, root, principal)
        ).preview_token
        if failure == "commit":
            commit = session.commit
            commits = 0

            async def fail_deletion_commit():
                """Allow durable markers, then fail the transaction deleting rows."""
                nonlocal commits
                commits += 1
                if commits == 2:
                    raise OSError("commit failed")
                await commit()

            monkeypatch.setattr(session, "commit", fail_deletion_commit)
        with pytest.raises(OSError, match="failed"):
            await delete_analysis(session, root, principal, token, store)
        await session.rollback()
    assert not await store.exists(result_name(comparison_id))
    async with factory() as session:
        assert (
            set(await session.scalars(sa.select(DeletedAnalysisTree.manifest_digest)))
            == roots
        )
        usage = await session.get(AnalysisUsageFinalization, root_id)
        assert usage is not None and usage.output_tokens == 8
        assert usage.input_tokens is None
        comparison_usage = await session.get(AnalysisUsageFinalization, comparison_id)
        assert comparison_usage is not None and comparison_usage.output_tokens == 9
        assert await _exists(session, root_id)
        assert await _exists(session, comparison_id)
        root = await session.get(Analysis, root_id)
        token = (
            await preview_analysis_deletion(session, root, principal)
        ).preview_token
        await delete_analysis(session, root, principal, token, store)
        assert not await _exists(session, root_id)
        assert not await _exists(session, comparison_id)


async def test_result_capture_deletes_with_one_pool_connection(
    isolated_engine, tmp_path
):
    """Marker durability never needs a second checkout while deletion holds one."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ge_api.services.analysis_deletion import (
        delete_analysis,
        preview_analysis_deletion,
    )
    from ge_core.gcp_batch.objects import LocalNamedObjectStore
    from ge_core.models.user import Role
    from ge_core.plugin_exec import PluginResult, result_name
    from ge_core.ports.identity import Principal

    engine = create_async_engine(
        isolated_engine.url, pool_size=1, max_overflow=0, pool_timeout=0.2
    )
    factory = async_sessionmaker(engine, expire_on_commit=True)
    store = LocalNamedObjectStore(tmp_path / "results")
    principal = Principal(user_id="operator", role=Role.ADMIN)
    try:
        async with factory() as session:
            root = Analysis(
                target_kind="jobs", producer="run-analysis@0.4.0", status="cancelled"
            )
            session.add(root)
            await session.flush()
            root_id = root.analysis_id
            await session.commit()
            root = await session.get(Analysis, root_id)
            await store.write(
                result_name(root_id),
                PluginResult(exit_code=0, report=TREE).model_dump_json().encode(),
            )
            token = (
                await preview_analysis_deletion(session, root, principal)
            ).preview_token
            assert await delete_analysis(session, root, principal, token, store) == [
                root_id
            ]
        async with factory() as session:
            assert not await _exists(session, root_id)
            assert await session.get(DeletedAnalysisTree, TREE) is not None
        assert not await store.exists(result_name(root_id))
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "change,code",
    [("deleted", "stale"), ("queued", "running"), ("comparison", "stale")],
)
async def test_marker_commit_revalidates_the_analysis(
    isolated_engine, tmp_path, monkeypatch, change, code
):
    """A committed marker does not authorize deletion against a stale plan or row."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.analysis_deletion import (
        delete_analysis,
        preview_analysis_deletion,
    )
    from ge_api.services.plugin_runs import PluginRunRefused
    from ge_core.gcp_batch.objects import LocalNamedObjectStore
    from ge_core.models.user import Role
    from ge_core.plugin_exec import PluginResult, result_name
    from ge_core.ports.identity import Principal

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    store = LocalNamedObjectStore(tmp_path / "results")
    principal = Principal(user_id="operator", role=Role.ADMIN)
    async with factory() as session:
        root = Analysis(
            target_kind="jobs", producer="run-analysis@0.4.0", status="cancelled"
        )
        session.add(root)
        await session.commit()
        root_id = root.analysis_id
        await store.write(
            result_name(root_id),
            PluginResult(exit_code=0, report=TREE).model_dump_json().encode(),
        )
        token = (
            await preview_analysis_deletion(session, root, principal)
        ).preview_token
        commit = session.commit

        async def change_after_marker_commit():
            """Change the durable row after markers commit and before it is reloaded."""
            await commit()
            async with factory() as other, other.begin():
                row = await other.get(Analysis, root_id)
                if change == "deleted":
                    await other.delete(row)
                elif change == "queued":
                    row.status = "queued"
                else:
                    await _comparison(other, row, by=None)

        monkeypatch.setattr(session, "commit", change_after_marker_commit)
        with pytest.raises(PluginRunRefused) as refused:
            await delete_analysis(session, root, principal, token, store)
        assert refused.value.code == code
        await session.rollback()
    assert await store.exists(result_name(root_id))
    async with factory() as session:
        assert await session.get(DeletedAnalysisTree, TREE) is not None


@pytest.mark.parametrize("shape", ["fanout", "dense", "followups"])
async def test_deletion_preview_bounds_dependency_graph(
    client, session, users, monkeypatch, shape
):
    """A bounded preview refuses the whole graph instead of returning a partial set."""
    from ge_api.services import analysis_deletion

    group = await _custom_run_group(session, OWNER)
    row = await _analysis(session, group.group_id)
    limit = 2
    if shape == "followups":
        await _analysis(session, group.group_id, previous_analysis_id=row.analysis_id)
        await _analysis(session, group.group_id, previous_analysis_id=row.analysis_id)
    elif shape == "dense":
        first = await _comparison(session, row)
        second = await _comparison(session, row, first)
        await _comparison(session, first, second)
        limit = 4
    else:
        await _comparison(session, row)
        await _comparison(session, row)
    await session.commit()
    monkeypatch.setattr(analysis_deletion, "_MAX_PLAN_ITEMS", limit, raising=False)
    response = await _preview(client, row.analysis_id)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "too_large"
    assert await _exists(session, row.analysis_id)


def test_deletion_order_refuses_cycles():
    """A corrupt cyclic graph cannot yield a partial deletion order."""
    from uuid import uuid4

    from ge_api.services.analysis_deletion import _dependents_first
    from ge_api.services.plugin_runs import PluginRunRefused

    first, second = uuid4(), uuid4()
    rows = {key: Analysis(analysis_id=key) for key in (first, second)}
    with pytest.raises(PluginRunRefused):
        _dependents_first(rows, {first: {second}, second: {first}})


def test_deletion_order_visits_wide_graph_once():
    """Wide fan-out visits the edge registry once and preserves depth/UUID ordering."""
    from ge_api.services.analysis_deletion import _dependents_first

    class CountedParents(dict):
        """Count traversals without a timing-dependent performance assertion."""

        visits = 0

        def items(self):
            """Record each complete edge-registry traversal."""
            self.visits += 1
            return super().items()

    root = UUID(int=1)
    keys = [UUID(int=i) for i in range(1, 5002)]
    rows = {key: Analysis(analysis_id=key) for key in keys}
    parents = CountedParents({key: {root} for key in reversed(keys[1:])})
    result = _dependents_first(rows, parents)
    assert [row.analysis_id for row in result] == keys[1:] + [root]
    assert parents.visits == 1
