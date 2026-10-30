"""A finished plugin run becomes a revision with no browser involved."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from test_plugin_runs_api import ADMIN
from test_plugin_runs_api import run_files as run_files  # noqa: F401
from test_skill_refinement_api import install_candidate
from test_skill_refinement_api import refinement as refinement  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables import Analysis, JobSubmission, SkillOverlay
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.db.tables.task_qa import TaskQaEvent
from ge_api.services import skill_refinement as service
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.ports.identity import Principal, Role


async def _finished(session, storage, record) -> SkillRefinement:
    """The revision with its run ended and its report kept, as `finish` files it."""
    await install_candidate(session, storage, record["refinement_id"])
    return await session.get(
        SkillRefinement, UUID(record["refinement_id"]), populate_existing=True
    )


async def _without_report(session, row, status: str) -> None:
    """Leave the run with no report, as `file_plugin_result` files a failure."""
    analysis = await session.get(Analysis, row.analysis_id)
    analysis.status = status
    analysis.manifest_digest = None
    analysis.file_count = None
    analysis.unpacked_bytes = None
    analysis.deployment = "here"
    await session.commit()


async def _announced(session, row) -> list[str]:
    """The revisions the conversation's stream was told about, oldest first."""
    rows = await session.scalars(
        sa.select(TaskQaEvent)
        .where(
            TaskQaEvent.session_id == row.session_id,
            TaskQaEvent.kind == "refinement",
        )
        .order_by(TaskQaEvent.sequence)
    )
    return [event.payload["refinement_id"] for event in rows]


async def test_collecting_a_run_proposes_and_tells_the_page(
    session, bundle_storage, refinement
):
    """The owner's run turns into a proposal, and an open page hears about it once."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)

    assert await service.collect_run(session, bundle_storage, row.analysis_id)

    await session.refresh(row)
    assert row.status == "proposed"
    assert row.candidate_overlay_id is not None
    assert await _announced(session, row) == [record["refinement_id"]]


async def test_a_second_collection_changes_nothing(session, bundle_storage, refinement):
    """`finish` and the reconcile can both reach a row, so the second is a no-op."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)
    await service.collect_run(session, bundle_storage, row.analysis_id)
    await session.refresh(row)
    overlay = row.candidate_overlay_id

    assert await service.collect_run(session, bundle_storage, row.analysis_id)

    await session.refresh(row)
    assert row.candidate_overlay_id == overlay
    assert await _announced(session, row) == [record["refinement_id"]]
    owned = await session.scalar(
        sa.select(sa.func.count())
        .select_from(SkillOverlay)
        .where(SkillOverlay.label == f"Skill candidate {row.refinement_id}")
    )
    assert owned == 1


@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_a_run_that_did_not_finish_is_recorded_and_announced(
    session, bundle_storage, refinement, status
):
    """A failed or cancelled run settles the revision, and the page learns it ended."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)
    await _without_report(session, row, status)

    assert await service.collect_run(session, bundle_storage, row.analysis_id)

    await session.refresh(row)
    assert row.status == status
    assert await _announced(session, row) == [record["refinement_id"]]


async def test_a_rejected_candidate_is_recorded_as_invalid(
    session, bundle_storage, refinement, monkeypatch
):
    """A candidate failing validation settles as invalid, with the reason kept."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)

    def refuse(_packet, _candidate):
        """Refuse the candidate as `validate_candidate` does."""
        raise ValueError("Candidate cites an unknown source")

    monkeypatch.setattr(service, "validate_candidate", refuse)

    assert await service.collect_run(session, bundle_storage, row.analysis_id)

    await session.refresh(row)
    assert row.status == "invalid"
    assert row.feedback[-1] == {
        "outcome": "Candidate cites an unknown source",
        "decision": "validation_failed",
    }
    assert await _announced(session, row) == [record["refinement_id"]]


async def test_unreadable_storage_leaves_the_row_for_the_reconcile(
    session, bundle_storage, refinement, monkeypatch
):
    """A storage failure changes nothing, and the same call works once it recovers."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)
    packet = row.packet_digest
    analysis_id = row.analysis_id
    original = bundle_storage.get_prefix

    async def unavailable(key, limit):
        """Fail the one retained object the collection needs."""
        if key == packet:
            raise FileNotFoundError(key)
        return await original(key, limit)

    monkeypatch.setattr(bundle_storage, "get_prefix", unavailable)

    assert not await service.collect_run(session, bundle_storage, analysis_id)

    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    assert row.candidate_overlay_id is None
    assert await _announced(session, row) == []
    monkeypatch.setattr(bundle_storage, "get_prefix", original)

    assert await service.collect_run(session, bundle_storage, analysis_id)

    await session.refresh(row)
    assert row.status == "proposed"


async def test_a_report_that_cannot_be_read_settles_as_invalid(
    session, bundle_storage, refinement
):
    """A broken file never recovers, so the row settles instead of retrying forever."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)
    payload = b"\xff\xfe not text"
    blob = await bundle_storage.put_bytes(payload)
    manifest = await bundle_storage.put_bytes(
        encode_layer_manifest([LayerEntry("candidate.json", blob.digest, len(payload))])
    )
    analysis = await session.get(Analysis, row.analysis_id)
    analysis.manifest_digest = manifest.digest
    analysis.unpacked_bytes = len(payload)
    await session.commit()

    assert await service.collect_run(session, bundle_storage, row.analysis_id)

    await session.refresh(row)
    assert row.status == "invalid"
    assert row.feedback[-1]["decision"] == "validation_failed"
    assert await _announced(session, row) == [record["refinement_id"]]


async def test_a_revoked_source_stays_uncollected(session, bundle_storage, refinement):
    """Collecting re-checks the owner's access, exactly as reading the revision does."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)
    job = await session.get(JobSubmission, UUID(row.context["job_ids"][0]))
    job.task_id = None
    await session.commit()

    assert not await service.collect_run(session, bundle_storage, row.analysis_id)

    await session.refresh(row)
    assert row.candidate_overlay_id is None
    assert await _announced(session, row) == []


async def test_a_run_with_no_revision_collects_nothing(session, bundle_storage):
    """Most plugin runs are plain analyses, and `finish` calls this for all of them."""
    assert not await service.collect_run(
        session, bundle_storage, UUID("00000000-0000-0000-0000-000000000001")
    )


async def test_the_reconcile_finds_only_this_deployments_ended_runs(
    session, bundle_storage, refinement
):
    """A row is listed until it is collected, and never by another deployment."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)
    analysis = await session.get(Analysis, row.analysis_id)
    analysis.deployment = "here"
    await session.commit()

    assert await service.uncollected_refinements(session, "here") == [row.refinement_id]
    assert await service.uncollected_refinements(session, "elsewhere") == []

    await service.collect_finished(session, bundle_storage, row.refinement_id)

    assert await service.uncollected_refinements(session, "here") == []


async def test_a_running_analysis_is_not_listed(session, bundle_storage, refinement):
    """The reconcile leaves a run that has not ended to its own workflow."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)
    await _without_report(session, row, "queued")

    assert await service.uncollected_refinements(session, "here") == []


async def test_announcing_a_run_tells_the_conversation(
    session, bundle_storage, refinement
):
    """A launch reaches the page the same way a result does."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)

    await service.announce_run(session, row.analysis_id)
    await session.commit()

    assert await _announced(session, row) == [record["refinement_id"]]


async def test_listing_checks_each_distinct_context_once(
    session, bundle_storage, refinement, monkeypatch
):
    """Revisions sharing a frozen context pay for one check per list, not one each."""
    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    calls = []
    original = service.authorize_context

    async def counted(db, who, benchmark_id, context):
        """Record each check before running the real one."""
        calls.append(context)
        return await original(db, who, benchmark_id, context)

    monkeypatch.setattr(service, "authorize_context", counted)
    checked: set[str] = set()

    await service.authorized_refinement(
        session, principal, row.refinement_id, checked=checked
    )
    await service.authorized_refinement(
        session, principal, row.refinement_id, checked=checked
    )

    assert len(calls) == 1


async def test_a_context_that_fails_is_checked_again(
    session, bundle_storage, refinement
):
    """A refused context is never remembered as allowed for the next revision."""
    from fastapi import HTTPException

    _, record, _ = refinement
    row = await _finished(session, bundle_storage, record)
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    job = await session.get(JobSubmission, UUID(row.context["job_ids"][0]))
    job.task_id = None
    await session.commit()
    checked: set[str] = set()

    for _ in range(2):
        with pytest.raises(HTTPException):
            await service.authorized_refinement(
                session, principal, row.refinement_id, checked=checked
            )

    assert checked == set()
