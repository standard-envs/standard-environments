"""Refresh published datasets' licence columns from their bundle READMEs, no pipeline.
A licence describes the benchmark, so every published version of a dataset takes it."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetPublication
from ge_api.db.tables.dataset_pipelines import DatasetPipelineDefinition
from ge_api.services.harbor_dataset_curate import (
    BundleLicense,
    CurationRefused,
    read_bundle_license,
)
from ge_api.services.harbor_dataset_import import ImportLimits
from ge_api.services.harbor_dataset_publish import lock_publication_identity

#: `update` is the only action that writes, and only `--apply` lets it.
RefreshAction = Literal[
    "update",
    "unchanged",
    "not_found",
    "kept",
    "relicense_refused",
    "unreadable",
    "ambiguous",
    "unregistered",
]


class PublicationNotFound(LookupError):
    """A requested dataset name has no publication; nothing was written."""

    def __init__(self, names: Sequence[str]) -> None:
        """Keep the missing names for the operator's message."""
        self.names = tuple(names)
        super().__init__(", ".join(names))


@dataclass(frozen=True, slots=True)
class LicenseRefreshRow:
    """One publication: the licence it holds, what its bundle states, what was done."""

    name: str
    version: str
    current: str
    found: str
    source: str | None
    action: RefreshAction
    evidence: tuple[tuple[str, str], ...] = ()


def _read_definition_license(
    catalog_root: Path, definition: DatasetPipelineDefinition, limits: ImportLimits
) -> BundleLicense | None:
    """The licence one registered bundle states, or None when it cannot be read."""
    # Review note: a README the receipt never pinned does not break a later pipeline
    # run. Curation emits UNKNOWN again, that manifest is the stored one byte for
    # byte, and publish answers `duplicate` on the digest before it compares licences.
    root = catalog_root.resolve()
    source_root = (root / definition.dataset_root).resolve()
    try:
        tasks_path = PurePosixPath(definition.tasks_path).relative_to(
            definition.dataset_root
        )
        if not source_root.is_relative_to(root):
            return None
        bundle = read_bundle_license(
            source_root, definition.catalog_dataset_id, tasks_path, limits
        )
    except (CurationRefused, ValueError):
        return None
    # Reported by catalog path, so two bundles of one dataset stay distinguishable.
    return replace(
        bundle,
        evidence=tuple(
            (f"{definition.dataset_root}/{path}", digest)
            for path, digest in bundle.evidence
        ),
    )


def _action(current: str, bundle: BundleLicense) -> RefreshAction:
    """Never trade a known licence for UNKNOWN, and never for a different one."""
    if bundle.expression == "UNKNOWN":
        return "not_found" if current == "UNKNOWN" else "kept"
    if current == "UNKNOWN":
        return "update"
    return "unchanged" if current == bundle.expression else "relicense_refused"


async def _lock_rows_to_write(
    session: AsyncSession,
    publications: Sequence[CanonicalDatasetPublication],
    bundles: dict[str, BundleLicense | RefreshAction],
) -> None:
    """Lock and re-read only the rows about to change, once the bundles are read, so
    a licence a publish filled meanwhile is judged and no other row is held."""
    stale: dict[tuple[str, str, str, str], UUID] = {}
    for publication in publications:
        bundle = bundles.get(publication.name)
        if isinstance(bundle, BundleLicense) and (
            _action(publication.license_expression, bundle) == "update"
        ):
            stale[
                publication.name,
                publication.version,
                publication.source_revision_kind,
                publication.source_revision_value,
            ] = publication.dataset_id
    # The publisher classifies under this lock with a plain read, so share it.
    for identity in sorted(stale):
        await lock_publication_identity(session, *identity)
    if stale:
        locked = await session.scalars(
            sa.select(CanonicalDatasetPublication)
            .where(CanonicalDatasetPublication.dataset_id.in_(stale.values()))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        locked.all()


async def refresh_licenses(
    session: AsyncSession,
    catalog_root: Path,
    *,
    names: Sequence[str] = (),
    apply: bool = False,
    limits: ImportLimits | None = None,
) -> list[LicenseRefreshRow]:
    """Report each publication's licence against its bundle README and, with `apply`,
    write `license_expression` and `license_source` on the rows marked `update`."""
    limits = limits or ImportLimits()
    publications = (
        await session.scalars(
            sa.select(CanonicalDatasetPublication)
            .where(CanonicalDatasetPublication.name.in_(names) if names else sa.true())
            .order_by(
                CanonicalDatasetPublication.name,
                CanonicalDatasetPublication.created_at,
                CanonicalDatasetPublication.version,
            )
        )
    ).all()
    missing = sorted(set(names) - {publication.name for publication in publications})
    if missing:
        raise PublicationNotFound(missing)
    # Review note: a catalog sync that commits after this read needs no re-check.
    # Sync flips its rows in one transaction, so this read is one whole snapshot, and
    # the outcome equals running the refresh first: the README read was registered.
    definitions: dict[str, list[DatasetPipelineDefinition]] = {}
    for definition in await session.scalars(
        sa.select(DatasetPipelineDefinition)
        .where(
            # Review note: a blocked definition is read too. A block means the
            # pipeline may not start a run, often because the bundle drifted, and
            # drift must not stop a licence fill. A `pass` vouches for no README
            # either: no receipt is read here, the operator checks the digests.
            DatasetPipelineDefinition.active.is_(True),
            DatasetPipelineDefinition.catalog_dataset_id.in_(
                {publication.name for publication in publications}
            ),
        )
        .order_by(DatasetPipelineDefinition.manifest_path)
    ):
        definitions.setdefault(definition.catalog_dataset_id, []).append(definition)
    bundles: dict[str, BundleLicense | RefreshAction] = {}
    for name, registered in definitions.items():
        # One at a time, so the evidence byte limit bounds the whole command.
        read = [
            await asyncio.to_thread(_read_definition_license, catalog_root, row, limits)
            for row in registered
        ]
        known = [item for item in read if item is not None]
        if len(known) < len(read):
            bundles[name] = "unreadable"
        elif len({(item.expression, item.source) for item in known}) > 1:
            bundles[name] = "ambiguous"
        else:
            # Every agreeing bundle's files are the evidence, not just the first's.
            evidence = tuple(pair for item in known for pair in item.evidence)
            bundles[name] = replace(known[0], evidence=evidence)
    if apply:
        await _lock_rows_to_write(session, publications, bundles)
    rows: list[LicenseRefreshRow] = []
    for publication in publications:
        bundle = bundles.get(publication.name, "unregistered")
        current = publication.license_expression
        if isinstance(bundle, str):
            rows.append(
                LicenseRefreshRow(
                    publication.name,
                    publication.version,
                    current,
                    "UNKNOWN",
                    None,
                    bundle,
                )
            )
            continue
        action = _action(current, bundle)
        # Review note: every published version takes the current README's licence,
        # older ones included. The line describes the benchmark, not one revision
        # (principal ruling, 2026-10-04), and the report names each `name@version`.
        if apply and action == "update":
            publication.license_expression = bundle.expression
            publication.license_source = bundle.source
        rows.append(
            LicenseRefreshRow(
                publication.name,
                publication.version,
                current,
                bundle.expression,
                bundle.source,
                action,
                bundle.evidence,
            )
        )
    if apply:
        await session.flush()
    return rows
