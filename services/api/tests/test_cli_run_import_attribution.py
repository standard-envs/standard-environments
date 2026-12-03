"""Canonical task attribution and prior-publication replay coverage."""

from __future__ import annotations

from dataclasses import replace
from typing import cast
from uuid import UUID, uuid4

import pytest
from cli_run_import_test_support import (
    _canonical_artifact,
    _canonical_attribution_rows,
    _cli_run_import_record,
    _digest,
    _Rows,
    _Values,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CliJobImport,
    Task,
)
from ge_api.services import cli_run_import
from ge_api.services.cli_run_import import CliRunImportConflict


class _CanonicalSession:
    """Answer canonical reads from transient publication and task rows."""

    def __init__(
        self,
        publication: CanonicalDatasetPublication,
        memberships: list[CanonicalDatasetTask],
        tasks: list[Task],
        artifact,
        imported_elsewhere: list[tuple[CliJobImport, str]] | None = None,
    ) -> None:
        """Keep domain rows for keyed responses at the session boundary."""
        self.publication = publication
        self.memberships = memberships
        self.tasks = tasks
        self.artifact = artifact
        self.imported_elsewhere = imported_elsewhere or []

    async def scalar(self, statement):
        """Return a publication or matching membership field by its key."""
        description = statement.column_descriptions[0]
        values = tuple(statement.compile().params.values())
        if description["entity"] is CanonicalDatasetPublication:
            pinned = next((value for value in values if isinstance(value, UUID)), None)
            if pinned is not None and pinned != self.publication.dataset_id:
                return None
            return self.publication
        name = description["name"]
        if name == "harbor_name":
            return next(
                (
                    membership.harbor_name
                    for membership in self.memberships
                    if membership.dataset_id == self.publication.dataset_id
                    and membership.task_digest == self.artifact.executed_task_digest
                ),
                None,
            )
        if name == "source_task_id":
            return next(
                (
                    membership.source_task_id
                    for membership in self.memberships
                    if membership.dataset_id in values
                    and (
                        membership.task_id in values
                        or membership.source_task_id in values
                    )
                ),
                None,
            )
        return None

    async def scalars(self, statement):
        """Return source ids for the artifact's named canonical membership."""
        values = tuple(statement.compile().params.values())
        if self.artifact.task_name not in values:
            return _Values([])
        return _Values(
            [
                membership.source_task_id
                for membership in self.memberships
                if membership.dataset_id == self.publication.dataset_id
                and membership.harbor_name == self.artifact.task_name
            ]
        )

    async def execute(self, statement):
        """Return external imports or rows matching the artifact's canonical key."""
        entities = tuple(
            description["entity"] for description in statement.column_descriptions
        )
        values = tuple(statement.compile().params.values())
        if entities[0] is CliJobImport:
            return _Rows(
                [
                    (record, name)
                    for record, name in self.imported_elsewhere
                    if record.source_trial_id == self.artifact.source_trial_id
                    and record.dataset_id != self.publication.dataset_id
                ]
            )
        if entities == (CanonicalDatasetTask, Task):
            exact_digest = self.artifact.executed_task_digest in values
            rows = []
            for membership in self.memberships:
                identity_matches = (
                    membership.harbor_name == self.artifact.task_name
                    or self.artifact.source_task_id_hint in values
                    and membership.source_task_id == self.artifact.source_task_id_hint
                )
                if (
                    membership.dataset_id != self.publication.dataset_id
                    or not identity_matches
                    or exact_digest
                    and membership.task_digest != self.artifact.executed_task_digest
                ):
                    continue
                task = next(
                    (
                        task
                        for task in self.tasks
                        if task.task_id == membership.task_id
                        and task.digest == membership.task_digest
                    ),
                    None,
                )
                if task is not None:
                    rows.append((membership, task))
            return _Rows(rows)
        return _Rows([])


def _prior_publication_membership(
    membership: CanonicalDatasetTask, dataset_id: UUID
) -> CanonicalDatasetTask:
    """Copy a complete production membership row onto an earlier publication."""
    return CanonicalDatasetTask(
        dataset_id=dataset_id,
        ordinal=membership.ordinal,
        source_task_id=membership.source_task_id,
        harbor_name=membership.harbor_name,
        bundle_path=membership.bundle_path,
        task_id=membership.task_id,
        task_digest=membership.task_digest,
        bundle_manifest_digest=membership.bundle_manifest_digest,
        step_count=membership.step_count,
        verifier_environment_mode=membership.verifier_environment_mode,
        environment_type=membership.environment_type,
        criterion_count=membership.criterion_count,
        dimensions=membership.dimensions,
        app_identities=membership.app_identities,
    )


async def test_name_fallback_refuses_digest_owned_by_another_published_task() -> None:
    """Do not attach a name fallback when its digest belongs to task-b."""
    publication, named_membership, named_task, digest_membership, digest_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(digest_task.digest)
    session = _CanonicalSession(
        publication,
        [named_membership, digest_membership],
        [named_task, digest_task],
        artifact,
    )

    with pytest.raises(
        CliRunImportConflict,
        match="executed task digest belongs to another published task",
    ):
        await cli_run_import.resolve_canonical_target(
            cast(AsyncSession, session),
            artifact,
        )


async def test_canonical_target_uses_matching_task_digest() -> None:
    """Resolve a run to the published membership with its executed digest."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(named_task.digest)
    target = await cli_run_import.resolve_canonical_target(
        cast(
            AsyncSession,
            _CanonicalSession(
                publication,
                [named_membership, other_membership],
                [named_task, other_task],
                artifact,
            ),
        ),
        artifact,
    )

    assert target.task.task_id == named_task.task_id
    assert target.matched_by_name is False


async def test_canonical_target_uses_same_name_for_unpublished_digest() -> None:
    """Attach by name when the publication has no owner for the digest."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(_digest("old-unpublished-task"))
    target = await cli_run_import.resolve_canonical_target(
        cast(
            AsyncSession,
            _CanonicalSession(
                publication,
                [named_membership, other_membership],
                [named_task, other_task],
                artifact,
            ),
        ),
        artifact,
    )

    assert target.task.task_id == named_task.task_id
    assert target.matched_by_name is True


async def test_existing_publication_refuses_name_fallback() -> None:
    """Require exact digest membership when repairing an existing publication."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(_digest("old-unpublished-task"))

    with pytest.raises(
        CliRunImportConflict, match="canonical task attribution is missing"
    ):
        await cli_run_import.resolve_canonical_target(
            cast(
                AsyncSession,
                _CanonicalSession(
                    publication,
                    [named_membership, other_membership],
                    [named_task, other_task],
                    artifact,
                ),
            ),
            artifact,
            attach_by_name=False,
        )


async def test_canonical_target_refuses_mismatched_verification_task_id() -> None:
    """Reject a published name paired with a distinct hinted task identity."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = replace(
        _canonical_artifact(other_task.digest), source_task_id_hint="task-b"
    )

    with pytest.raises(
        CliRunImportConflict,
        match="verification task id disagrees with canonical membership",
    ):
        await cli_run_import.resolve_canonical_target(
            cast(
                AsyncSession,
                _CanonicalSession(
                    publication,
                    [named_membership, other_membership],
                    [named_task, other_task],
                    artifact,
                ),
            ),
            artifact,
        )


async def test_canonical_target_reports_unpublished_task() -> None:
    """Report a not-published issue when neither digest nor name is a member."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = replace(
        _canonical_artifact(_digest("unpublished")),
        task_name="example/not-published",
        source_task_id_hint=None,
    )

    with pytest.raises(
        cli_run_import.CliRunTaskNotPublished,
        match="task example/not-published is not published in this dataset",
    ):
        await cli_run_import.resolve_canonical_target(
            cast(
                AsyncSession,
                _CanonicalSession(
                    publication,
                    [named_membership, other_membership],
                    [named_task, other_task],
                    artifact,
                ),
            ),
            artifact,
        )


async def test_unpublished_name_with_published_hint_is_conflict() -> None:
    """Reject an unpublished name when its verification hint names another task."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = replace(
        _canonical_artifact(_digest("unpublished")),
        task_name="example/not-published",
        source_task_id_hint="task-b",
    )

    with pytest.raises(
        CliRunImportConflict,
        match="verification task id disagrees with canonical membership",
    ):
        await cli_run_import.resolve_canonical_target(
            cast(
                AsyncSession,
                _CanonicalSession(
                    publication,
                    [named_membership, other_membership],
                    [named_task, other_task],
                    artifact,
                ),
            ),
            artifact,
        )


async def test_canonical_publication_missing_is_conflict() -> None:
    """Refuse an import whose catalog dataset has no canonical publication."""

    class MissingPublicationSession:
        """Return no row for the canonical publication read."""

        async def scalar(self, statement):
            """Model an absent canonical publication."""
            return None

    with pytest.raises(CliRunImportConflict, match="canonical publication is missing"):
        await cli_run_import._resolve_canonical_publication(
            cast(AsyncSession, MissingPublicationSession()), "example/benchmark"
        )


async def test_run_imported_against_same_dataset_name_is_attached_elsewhere() -> None:
    """Keep an identical prior run attached to its earlier publication."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(named_task.digest)
    other_dataset_id = uuid4()
    old_membership = _prior_publication_membership(named_membership, other_dataset_id)
    record = _cli_run_import_record(artifact, named_task, other_dataset_id)
    session = _CanonicalSession(
        publication,
        [named_membership, other_membership, old_membership],
        [named_task, other_task],
        artifact,
        [(record, publication.name)],
    )

    with pytest.raises(
        cli_run_import.CliRunAttachedElsewhere,
        match="already imported against another publication of this dataset",
    ):
        await cli_run_import._refuse_run_imported_elsewhere(
            cast(AsyncSession, session),
            publication,
            artifact,
        )


async def test_run_imported_under_different_dataset_name_is_conflict() -> None:
    """Refuse a source trial already owned by an unrelated dataset import."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(named_task.digest)
    record = _cli_run_import_record(artifact, named_task, uuid4())
    session = _CanonicalSession(
        publication,
        [named_membership, other_membership],
        [named_task, other_task],
        artifact,
        [(record, "example/another-dataset")],
    )

    with pytest.raises(
        CliRunImportConflict, match="source trial identity is already occupied"
    ):
        await cli_run_import._refuse_run_imported_elsewhere(
            cast(AsyncSession, session),
            publication,
            artifact,
        )


async def test_run_imported_elsewhere_refuses_changed_source() -> None:
    """Refuse prior provenance when its source trial digest has changed."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = _canonical_artifact(named_task.digest)
    record = _cli_run_import_record(artifact, named_task, uuid4())
    record.source_trial_digest = _digest("changed-source-trial")
    session = _CanonicalSession(
        publication,
        [named_membership, other_membership],
        [named_task, other_task],
        artifact,
        [(record, publication.name)],
    )

    with pytest.raises(
        CliRunImportConflict, match="source trial changed or attribution differs"
    ):
        await cli_run_import._refuse_run_imported_elsewhere(
            cast(AsyncSession, session),
            publication,
            artifact,
        )


async def test_run_imported_elsewhere_refuses_mismatched_task_hint() -> None:
    """Refuse an otherwise matching prior import with a different task hint."""
    publication, named_membership, named_task, other_membership, other_task = (
        _canonical_attribution_rows()
    )
    artifact = replace(
        _canonical_artifact(named_task.digest), source_task_id_hint="task-b"
    )
    other_dataset_id = uuid4()
    old_membership = _prior_publication_membership(named_membership, other_dataset_id)
    record = _cli_run_import_record(artifact, named_task, other_dataset_id)
    session = _CanonicalSession(
        publication,
        [named_membership, other_membership, old_membership],
        [named_task, other_task],
        artifact,
        [(record, publication.name)],
    )

    with pytest.raises(
        CliRunImportConflict,
        match="verification task id disagrees with canonical membership",
    ):
        await cli_run_import._refuse_run_imported_elsewhere(
            cast(AsyncSession, session),
            publication,
            artifact,
        )
