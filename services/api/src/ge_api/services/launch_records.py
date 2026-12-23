"""Writes a machine's usage line, with its rates: the worker's launch paths do before
the machine starts (KTD2), and its refinement check once Google names the machine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ComputePrice, ComputeUsageAttempt
from ge_api.services.compute_accounting import current_compute_accounting
from ge_api.services.compute_usage import current_markup
from ge_core.gcp_batch.gpus import GpuUnavailable, gpu_of
from ge_core.metering.pricing import (
    GLOBAL_REGION,
    AttemptShape,
    PriceRow,
    has_priced_parts,
    rate_micros,
)
from ge_core.metering.shapes import machine_shape
from ge_core.metering.usage import BILL_DAY, UsageSource


@dataclass(frozen=True, slots=True)
class Launch:
    """One attempt's usage record, as every launch path describes it."""

    attempt_key: str
    user_id: str | None
    feature: str
    lane: str
    subject_kind: str
    subject_id: str
    machine_type: str | None
    region: str | None
    provisioning_model: str
    started_at: datetime
    phase: str | None = None
    attempt_number: int | None = None
    vcpus: Decimal | None = None
    memory_mib: int | None = None
    boot_disk_gib: int | None = None
    gpu_type: str | None = None
    gpu_count: int = 0
    source: UsageSource = UsageSource.LIVE
    approximations: tuple[str, ...] = ()
    organization_id: str | None = None
    external_ip: bool = False
    rates_at: datetime | None = None


async def _launch_rates(
    session: AsyncSession, shape: AttemptShape, priced_at: datetime
) -> tuple[Decimal | None, Decimal | None]:
    """Cost and marked-up per-second rates for *shape* priced at *priced_at*."""
    policy = current_compute_accounting()
    if policy is not None:
        return await policy.launch_rates(session, shape, priced_at)
    if not has_priced_parts(shape):
        return None, None
    on = priced_at.astimezone(BILL_DAY).date()
    regions = [shape.region]
    newest_per: list[Any] = [ComputePrice.sku, ComputePrice.source]
    if shape.external_ip:
        # An address is priced globally; each region keeps its own row of a SKU.
        regions.append(GLOBAL_REGION)
        newest_per.append(ComputePrice.region)
    rows = list(
        await session.scalars(
            sa.select(ComputePrice)
            .distinct(*newest_per)
            .where(
                sa.or_(*(ComputePrice.region.is_not_distinct_from(r) for r in regions)),
                ComputePrice.effective_from <= on,
            )
            .order_by(
                *newest_per,
                ComputePrice.effective_from.desc(),
                ComputePrice.recorded_at.desc(),
                ComputePrice.price_id.desc(),
            )
        )
    )
    # Oldest recorded first (tie-broken by price_id): `_price_for` picks the later row.
    rows.sort(key=lambda row: (row.recorded_at, row.price_id))
    prices = [
        PriceRow(
            p.price_id,
            p.sku,
            p.region,
            p.unit,
            p.unit_price,
            p.effective_from,
            p.source,
        )
        for p in rows
    ]
    cost_rate = rate_micros(shape, prices, on)
    if cost_rate is None:
        return None, None
    markup = await current_markup(session, on)
    charge_rate = cost_rate * markup.multiplier if markup is not None else None
    return cost_rate, charge_rate


async def record_launch(session: AsyncSession, launch: Launch) -> None:
    """Insert *launch* with its fixed per-second rates unless already recorded."""
    if (
        await session.scalar(
            sa.select(ComputeUsageAttempt.attempt_id).where(
                ComputeUsageAttempt.attempt_key == launch.attempt_key
            )
        )
        is not None
    ):
        return
    vcpus, memory_mib = launch.vcpus, launch.memory_mib
    if vcpus is None and launch.machine_type:
        shape = machine_shape(launch.machine_type)
        if shape is not None:
            vcpus, memory_mib = Decimal(shape.vcpus), shape.memory_mib
    gpu_type, gpu_count = launch.gpu_type, launch.gpu_count
    if not gpu_count and launch.machine_type:
        try:  # a shape's spelling names its GPUs, as the live launch path reads them
            gpu = gpu_of(launch.machine_type)
        except GpuUnavailable:
            gpu = None
        if gpu is not None:
            gpu_type, gpu_count = gpu.gpu_type, gpu.gpus
    region = launch.region.rsplit("/", 1)[-1] if launch.region else None
    attempt_shape = AttemptShape(
        lane=launch.lane,
        machine_type=launch.machine_type,
        region=region,
        provisioning_model=launch.provisioning_model,
        vcpus=vcpus,
        memory_mib=memory_mib,
        boot_disk_gib=launch.boot_disk_gib,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        external_ip=launch.external_ip,
    )
    cost_rate, charge_rate = await _launch_rates(
        session, attempt_shape, launch.rates_at or launch.started_at
    )
    await session.execute(
        pg_insert(ComputeUsageAttempt)
        .values(
            attempt_key=launch.attempt_key,
            source=launch.source,
            user_id=launch.user_id,
            organization_id=launch.organization_id,
            feature=launch.feature,
            lane=launch.lane,
            subject_kind=launch.subject_kind,
            subject_id=launch.subject_id,
            phase=launch.phase,
            attempt_number=launch.attempt_number,
            machine_type=launch.machine_type,
            vcpus=vcpus,
            memory_mib=memory_mib,
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            boot_disk_gib=launch.boot_disk_gib,
            region=region,
            provisioning_model=launch.provisioning_model,
            cost_micros_per_second=cost_rate,
            charge_micros_per_second=charge_rate,
            started_at=launch.started_at,
            approximations=list(launch.approximations),
        )
        .on_conflict_do_nothing(index_elements=["attempt_key"])
    )


__all__ = ["Launch", "record_launch"]
