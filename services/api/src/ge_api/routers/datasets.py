"""Canonical dataset publications, read-only (SPEC 7.1, ticket 116 M2).

Three routes, one idea: **a dataset is addressable by its own id.** Before
these, the curated corpus could only be named by `?provenance=
benchmark_reference` on `GET /tasks`, which is the same filter for every
publication -- correct while exactly one exists and wrong the moment a second
lands, with no error anywhere to say so.

Read-only on purpose. Publication is `harbor-dataset import`'s job and runs in
one transaction with the membership and component triggers that validate it;
there is no partial write here that a route could usefully expose.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from ge_api.deps import ApiConfig, CurrentUser, DbSession
from ge_api.schemas import (
    DatasetComponentRead,
    DatasetDetail,
    DatasetPage,
    DatasetRead,
    DatasetTaskRead,
    Page,
    TaskRead,
)
from ge_api.services.dataset_reads import (
    PublicationRow,
    get_publication,
    list_publication_tasks,
    list_publications,
    publication_exists,
)

router = APIRouter(prefix="/datasets", tags=["datasets"])


def _summary(row: PublicationRow) -> DatasetRead:
    """Publication fields, with `org` from the legacy row it projects.

    `version` is the publication's, not the legacy row's: `datasets.version` is
    nullable and the publication's is `NOT NULL`, and they cannot disagree --
    the FK is on `(dataset_id, name, version)`.
    """
    publication = row.publication
    return DatasetRead(
        dataset_id=publication.dataset_id,
        org=row.dataset.org,
        name=publication.name,
        version=publication.version,
        task_count=row.dataset.task_count,
        scored_run_count=row.scored_run_count,
        description=row.dataset.description,
        license_expression=publication.license_expression,
        source_revision_kind=publication.source_revision_kind,
        source_revision_value=publication.source_revision_value,
        source_published_at=publication.source_published_at,
        created_at=publication.created_at,
    )


@router.get(
    "",
    response_model=DatasetPage,
    summary="List canonical dataset publications",
)
async def list_datasets(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DatasetPage:
    """Every canonical publication in benchmark-library order.

    Unfiltered by principal, and that is the rule rather than an omission: a
    publication is provenance for the curated corpus, which `visible_to` makes
    public to every authenticated principal (R25). What *is* principal-scoped
    is membership -- see `GET /datasets/{dataset_id}/tasks`.

    `principal` is therefore taken and not read. It is the dependency that
    makes the route require authentication at all, which is the access rule
    this endpoint actually has.
    """
    limit = min(limit, settings.max_page_size)
    rows, total, revision = await list_publications(
        session, principal, limit=limit, offset=offset
    )
    return DatasetPage(
        items=[_summary(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
        revision=revision,
    )


@router.get(
    "/{dataset_id}",
    response_model=DatasetDetail,
    summary="One publication, with its provenance",
)
async def get_dataset(
    principal: CurrentUser,
    session: DbSession,
    dataset_id: UUID,
) -> DatasetDetail:
    """The whole provenance record: upstream, converter, Harbor, licence.

    Every field is a column that the import wrote. Nothing is derived, so a
    provenance panel rendered from this cannot claim something the import never
    recorded -- which is the entire value of the record.

    The private component bindings are deliberately absent; see
    `services.dataset_reads`.
    """
    found = await get_publication(session, principal, dataset_id)
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no dataset {dataset_id}"
        )
    publication = found.publication
    return DatasetDetail(
        **_summary(
            PublicationRow(
                publication=publication,
                dataset=found.dataset,
                scored_run_count=found.scored_run_count,
            )
        ).model_dump(),
        manifest_digest=publication.manifest_digest,
        manifest_format=publication.manifest_format,
        converter_name=publication.converter_name,
        converter_version=publication.converter_version,
        converter_source_commit=publication.converter_source_commit,
        converter_mapping_digest=publication.converter_mapping_digest,
        harbor_version=publication.harbor_version,
        harbor_source_commit=publication.harbor_source_commit,
        source_upstream=publication.source_upstream,
        source_digest=publication.source_digest,
        license_source=publication.license_source,
        notices=list(publication.notices),
        created_by=publication.created_by,
        components=[
            DatasetComponentRead.model_validate(component)
            for component in found.components
        ],
    )


@router.get(
    "/{dataset_id}/tasks",
    response_model=Page[DatasetTaskRead],
    summary="A publication's membership, in corpus order",
)
async def list_dataset_tasks(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    dataset_id: UUID,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[DatasetTaskRead]:
    """Membership in `ordinal` order, joined to the task rows.

    The per-membership facts -- `harbor_name`, `bundle_path`, `step_count`,
    `criterion_count`, `dimensions`, `app_identities` -- live only on
    `canonical_dataset_tasks`. They are what the converter observed about this
    task *as a member of this dataset*, and the task row has no column for any
    of them.

    Filtered by `visible_to`, so `total` here and the publication's
    `task_count` may differ. That is the truthful pair: one says what was
    published, the other says what this caller may see.

    404 for an unknown dataset rather than an empty page, so "no such dataset"
    stays distinguishable from "a dataset none of whose tasks you can see".
    """
    if not await publication_exists(session, dataset_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no dataset {dataset_id}"
        )
    limit = min(limit, settings.max_page_size)
    rows, total = await list_publication_tasks(
        session, principal, dataset_id, limit=limit, offset=offset
    )
    return Page(
        items=[
            DatasetTaskRead(
                ordinal=row.membership.ordinal,
                source_task_id=row.membership.source_task_id,
                harbor_name=row.membership.harbor_name,
                bundle_path=row.membership.bundle_path,
                bundle_manifest_digest=row.membership.bundle_manifest_digest,
                step_count=row.membership.step_count,
                criterion_count=row.membership.criterion_count,
                dimensions=list(row.membership.dimensions),
                app_identities=list(row.membership.app_identities),
                environment_type=row.membership.environment_type,
                verifier_environment_mode=row.membership.verifier_environment_mode,
                run_count=row.run_count,
                task=TaskRead.model_validate(row.task),
            )
            for row in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )
