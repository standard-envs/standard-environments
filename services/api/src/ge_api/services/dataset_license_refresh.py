"""Refresh published datasets' licence columns from their bundle READMEs, no pipeline.
A licence describes the benchmark, so every published version of a dataset takes it."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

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
        return read_bundle_license(
            source_root, definition.catalog_dataset_id, tasks_path, limits
        )
    except (CurationRefused, ValueError):
        return None


def _action(current: str, bundle: BundleLicense) -> RefreshAction:
    """Never trade a known licence for UNKNOWN, and never for a different one."""
    if bundle.expression == "UNKNOWN":
        return "not_found" if current == "UNKNOWN" else "kept"
    if current == "UNKNOWN":
        return "update"
    return "unchanged" if current == bundle.expression else "relicense_refused"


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
    wanted = (
        sa.select(CanonicalDatasetPublication)
        .where(CanonicalDatasetPublication.name.in_(names) if names else sa.true())
        .order_by(
            CanonicalDatasetPublication.name,
            CanonicalDatasetPublication.created_at,
            CanonicalDatasetPublication.version,
        )
    )
    # Locked under `apply`, so a publish that fills a licence first is read, not lost.
    publications = (
        await session.scalars(wanted.with_for_update() if apply else wanted)
    ).all()
    missing = sorted(set(names) - {publication.name for publication in publications})
    if missing:
        raise PublicationNotFound(missing)
    definitions: dict[str, list[DatasetPipelineDefinition]] = {}
    for definition in await session.scalars(
        sa.select(DatasetPipelineDefinition).where(
            DatasetPipelineDefinition.active.is_(True),
            DatasetPipelineDefinition.catalog_dataset_id.in_(
                {publication.name for publication in publications}
            ),
        )
    ):
        definitions.setdefault(definition.catalog_dataset_id, []).append(definition)
    bundles: dict[str, BundleLicense | RefreshAction] = {}
    for name, registered in definitions.items():
        read = await asyncio.gather(
            *(
                asyncio.to_thread(_read_definition_license, catalog_root, row, limits)
                for row in registered
            )
        )
        stated = {(item.expression, item.source) for item in read if item is not None}
        if None in read:
            bundles[name] = "unreadable"
        elif len(stated) > 1:
            bundles[name] = "ambiguous"
        else:
            bundles[name] = next(item for item in read if item is not None)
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
