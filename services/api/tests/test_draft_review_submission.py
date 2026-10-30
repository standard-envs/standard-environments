"""Public review seam for immutable authoring revisions."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from taxonomy_support import label_task, task_labels

from ge_api.db.tables import Task
from ge_api.main import create_app
from ge_api.schemas import SubmissionCreate
from ge_api.testing import as_user


def test_submission_create_accepts_exactly_one_draft_revision_selector() -> None:
    revision_id = uuid4()
    draft_id = uuid4()

    draft = SubmissionCreate(draft_id=draft_id, expected_revision_id=revision_id)

    assert draft.task_id is None
    assert draft.expected_revision_id == revision_id
    with pytest.raises(ValidationError):
        SubmissionCreate()
    with pytest.raises(ValidationError):
        SubmissionCreate(
            task_id=uuid4(), draft_id=draft_id, expected_revision_id=revision_id
        )


def test_submission_detail_exposes_the_pinned_authoring_revision() -> None:
    """Review clients need the immutable draft identity before promotion."""
    from ge_api.schemas import SubmissionDetail

    assert "draft_revision" in SubmissionDetail.model_fields


def test_pinned_submission_asset_routes_have_frozen_openapi_shapes() -> None:
    paths = create_app().openapi()["paths"]

    assert paths["/review/submissions/{submission_id}/tree"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AuthoringTreeRead"
    }
    assert paths["/review/submissions/{submission_id}/files/{path}"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AuthoringFileRead"
    }
    for path in (
        "/review/submissions/{submission_id}/tree",
        "/review/submissions/{submission_id}/files/{path}",
    ):
        assert set(paths[path]["get"]["responses"]) == {
            "200",
            "401",
            "404",
            "422",
            "503",
        }
        assert paths[path]["get"]["responses"]["401"]["headers"] == {
            "WWW-Authenticate": {"schema": {"type": "string"}}
        }


async def test_missing_pinned_submission_assets_are_private_no_store(
    client, users
) -> None:
    response = await client.get(
        f"/review/submissions/{uuid4()}/tree", headers=as_user(users["contributor"])
    )

    assert response.status_code == 404
    assert response.json() == {
        "code": "authoring_not_found",
        "detail": "authoring resource not found",
        "current_revision_id": None,
    }
    assert response.headers["Cache-Control"] == "private, no-store"

    invalid = await client.get(
        "/review/submissions/not-a-uuid/tree?limit=0",
        headers=as_user(users["contributor"]),
    )
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "request_validation"


async def test_opening_an_unpassed_draft_submission_never_mints_a_task(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A draft of a public task reaches review, so its unpassed gate is the refusal
    (#908 review: a base-less draft is now refused before the gate is read)."""
    from ge_api.services.bundles import ingest_bundle
    from ge_api.testing import write_bundle
    from ge_core.models.task import TaskVisibility
    from ge_core.ports.identity import Principal, Role

    base = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "public-base", name="review/unpassed-draft"),
            layered=True,
        )
    ).task
    assert base.visibility is TaskVisibility.BENCHMARK
    await session.flush()
    draft = await client.post(
        f"/tasks/{base.task_id}/drafts", headers=as_user(users["contributor"])
    )
    assert draft.status_code == 200, draft.text

    response = await client.post(
        "/review/submissions",
        headers=as_user(users["contributor"]),
        json={
            "draft_id": draft.json()["draft_id"],
            "expected_revision_id": draft.json()["current"]["revision_id"],
        },
    )

    assert response.status_code == 409
    assert "validity gate" in response.text
    assert not await session.scalar(
        sa.select(Task.task_id).where(
            Task.source_draft_revision_id == draft.json()["current"]["revision_id"]
        )
    )


async def approved_draft(session, tmp_path, users, base=None):
    """A source draft approved through `review.decide`, as production writes one: gate
    evidence, a promoted history, a validity result and the accepted task."""
    from datetime import UTC, datetime

    from ge_api.db.tables import (
        DraftQualityCheckRun,
        DraftRevision,
        DraftRevisionGateResult,
        GateHistory,
        JobSubmission,
        Submission,
        TaskDraft,
        ValidityGateRun,
    )
    from ge_api.services.bundles import harbor_content_digest
    from ge_api.services.review import decide
    from ge_api.testing import WholeBundleGuard, write_bundle
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.models.review import ReviewDecision, ReviewState
    from ge_core.models.task import GateOutcome, GateRung
    from ge_core.ports.identity import Capability, Principal, Role
    from ge_core.ports.runner import RunStatus

    storage = LocalFileStorage(tmp_path / "cas")
    root = write_bundle(tmp_path / "source-draft", name="review/source-draft")
    toml = root / "task.toml"
    toml.write_text(toml.read_text() + '\n[metadata.ge]\nimage_policy = "on_demand"\n')
    (root / "environment" / "Dockerfile").write_text("FROM scratch\n")
    digest = harbor_content_digest(root)
    archive_digest = (await storage.put_dir_layered(root)).digest
    draft_id, revision_id = uuid4(), uuid4()
    session.add_all(
        [
            TaskDraft(
                draft_id=draft_id,
                contributor_id=users["contributor"],
                org="review",
                name="source-draft",
                base_task_id=base.task_id if base else None,
                current_revision_id=revision_id,
            ),
            DraftRevision(
                revision_id=revision_id,
                draft_id=draft_id,
                sequence=1,
                manifest_digest=archive_digest,
                harbor_digest=digest,
                created_by=users["contributor"],
            ),
        ]
    )
    await session.flush()
    history = GateHistory(
        digest=digest,
        draft_revision_id=revision_id,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.PASSING,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=2,
    )
    # Finished, as they are once the gate has passed and the draft can be approved.
    oracle, quality = (
        JobSubmission(harbor_job_config={}, status=RunStatus.SUCCEEDED),
        JobSubmission(harbor_job_config={}, status=RunStatus.SUCCEEDED),
    )
    session.add_all([history, oracle, quality])
    await session.flush()
    session.add(
        ValidityGateRun(
            job_id=oracle.job_id,
            draft_revision_id=revision_id,
            digest=digest,
            rung=GateRung.ORACLE,
        )
    )
    await session.flush()
    session.add(
        DraftQualityCheckRun(
            job_id=quality.job_id,
            revision_id=revision_id,
            digest=digest,
            predecessor_oracle_job_id=oracle.job_id,
            harbor_version="fixture",
            agent="fixture",
            model="fixture",
            rubric_digest=digest,
            prompt_digest=digest,
            output_digest=digest,
            evidence_history_id=history.history_id,
        )
    )
    await session.flush()
    session.add(
        DraftRevisionGateResult(
            revision_id=revision_id,
            digest=digest,
            nop_reward=0.0,
            oracle_reward=1.0,
            canary_present=True,
            schema_valid=True,
            quality_check_passed=True,
            quality_check_job_id=quality.job_id,
            evidence_history_id=history.history_id,
            checked_at=datetime.now(UTC),
        )
    )
    submission = Submission(
        draft_revision_id=revision_id,
        contributor_id=users["contributor"],
        state=ReviewState.IN_REVIEW,
        assigned_reviewer_id=users["reviewer"],
        evidence_history_id=history.history_id,
    )
    session.add(submission)
    await session.flush()
    await decide(
        session,
        submission,
        Principal(
            user_id=users["reviewer"],
            role=Role.CONTRIBUTOR,
            capabilities=frozenset({Capability.CAN_REVIEW}),
        ),
        ReviewDecision.APPROVE,
        storage=WholeBundleGuard(storage),  # sealing reads parse files only
    )
    return draft_id, revision_id, archive_digest


async def test_approved_source_draft_preserves_runtime_image_policy(
    session, tmp_path, users
):
    from ge_core.models.review import ReviewState

    _, revision_id, archive_digest = await approved_draft(session, tmp_path, users)
    task = await session.scalar(
        sa.select(Task).where(Task.source_draft_revision_id == revision_id)
    )
    assert task is not None
    assert task.state is ReviewState.ACCEPTED
    assert task.archive_digest == archive_digest
    assert task.runtime_image_policy == "on_demand"
    assert task.runtime_image_references == []
    assert await task_labels(session, task.task_id) == set()


async def test_approving_an_edit_keeps_its_bases_labels(
    session, bundle_storage, tmp_path, users
) -> None:
    """Approval mints as a save does, so a reviewed version inherits the same way."""
    from ge_api.services.bundles import ingest_bundle
    from ge_api.testing import write_bundle
    from ge_core.ports.identity import Principal, Role

    base = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "base", name="review/source-draft"),
            layered=True,
        )
    ).task
    await label_task(session, base)

    _, revision_id, _ = await approved_draft(session, tmp_path, users, base=base)

    task = await session.scalar(
        sa.select(Task).where(Task.source_draft_revision_id == revision_id)
    )
    assert task is not None
    assert await task_labels(session, task.task_id) == await task_labels(
        session, base.task_id
    )


async def test_approving_a_new_task_draft_locks_its_identity_before_the_draft(
    session, tmp_path, users
):
    """Review (#908): a new draft's private save locks the identity, then the draft, so
    approval takes them in that order too and the two never deadlock."""
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        """Every statement the approval sends, in order."""
        statements.append(statement)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record)
    try:
        await approved_draft(session, tmp_path, users)
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", record)

    def first(test) -> int:
        """Where the first statement matching `test` was sent."""
        return next(index for index, sql in enumerate(statements) if test(sql))

    identity = first(lambda sql: "pg_advisory_xact_lock" in sql)
    draft = first(lambda sql: "FROM task_drafts" in sql and "FOR UPDATE" in sql)
    assert identity < draft
