"""Writes the compute usage books from the launch paths (KTD2-KTD4).

Every write is idempotent on the attempt's provider key, so a retried activity or an
adopted Batch job never records an attempt twice. Nothing here refuses a launch.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Container, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    ComputeMonthClose,
    ComputePrice,
    ComputeUsageActive,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageClose,
    ComputeUsageMeasurement,
    ComputeUsageStart,
    JobSubmission,
    LedgerEntry,
    Organization,
    StripeUsageDelivery,
)
from ge_api.services.compute_usage import current_markup
from ge_api.services.transfer_metering import (
    DEFAULT_TRANSFER_REGION,
    TransferMeta,
    record_transfer_event,
)
from ge_api.services.worker_wakes import QUEUE_CHANNEL, STRIPE_USAGE_SUBJECT
from ge_core.adapters.batch_plugin_jobs import JOB_PREFIX as BATCH_JOB_PREFIX
from ge_core.adapters.cloud_run_jobs import (
    ExecutionState,
    ExecutionView,
    JobShape,
    LaunchRecorder,
)
from ge_core.bundle import task_reference_digest
from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.gpus import GpuUnavailable, gpu_of
from ge_core.gcp_batch.registry import registry_region_for
from ge_core.gcp_batch.usage import PhaseUsage
from ge_core.metering.charges import charge_cents
from ge_core.metering.payer import (
    PAYER_RULE_VERSION,
    AttemptOutcome,
    Payer,
    payer_for,
)
from ge_core.metering.pricing import (
    CLOUD_RUN_LANE,
    GCS_ZONE_PAIR_KIND,
    GLOBAL_REGION,
    AttemptShape,
    PriceRow,
    TransferKind,
    estimate_from_rate,
    has_priced_parts,
    rate_micros,
)
from ge_core.metering.shapes import machine_shape
from ge_core.metering.usage import (
    BILL_DAY,
    PLATFORM_COMPUTE_ACCOUNT,
    AmountKind,
    UsageSource,
    account_for,
    month_of,
    open_month,
)
from ge_core.models.market import LedgerEntryKind
from ge_core.ports.runner import LaunchRecord, PhaseEnding, RunStatus
from ge_core.retry_policy import SystemErrorKind

logger = logging.getLogger(__name__)

#: Why the runner re-created a phase's Batch job: its placement loop moved on.
REPLACED_REASON = SystemErrorKind.CAPACITY_UNAVAILABLE.value


@dataclass(frozen=True, slots=True)
class VmTransferContext:
    """Home regions for classifying Batch VM inter-region transfer bytes."""

    cas_region: str = DEFAULT_TRANSFER_REGION
    registry_region: str = DEFAULT_TRANSFER_REGION
    #: Member regions of a configurable GCS dual-region (`customPlacementConfig`).
    cas_data_locations: frozenset[str] = frozenset()
    #: False when a GCS bucket's metadata reload failed and settings cannot
    #: prove whether the bucket is a plain multi-region or configurable dual-region.
    cas_placement_known: bool = True


def vm_transfer_context_from_settings(
    settings: GcpBatchSettings,
    *,
    cas_region: str | None = None,
    cas_data_locations: Iterable[str] = (),
    cas_placement_known: bool = True,
) -> VmTransferContext:
    """Build `VmTransferContext` from Batch *settings* and CAS bucket placement."""
    resolved_cas = (
        (cas_region or "").strip().lower() or settings.region or DEFAULT_TRANSFER_REGION
    )
    registry_region = (
        registry_region_for(settings.registry_host, settings.runner_image)
        or settings.region
        or resolved_cas
    )
    normalized_data_locations = frozenset(
        loc.strip().lower()
        for loc in cas_data_locations
        if isinstance(loc, str) and loc.strip()
    )
    return VmTransferContext(
        cas_region=resolved_cas,
        registry_region=registry_region,
        cas_data_locations=normalized_data_locations,
        cas_placement_known=cas_placement_known,
    )


def _vm_transfer_for_record(
    base: VmTransferContext | None,
    *,
    cas_region: str | None = None,
    cas_data_locations: Iterable[str] | None = None,
    cas_placement_known: bool | None = None,
) -> VmTransferContext | None:
    """Override live *base* CAS placement with launch-time values when persisted."""
    if (
        cas_region is None
        and cas_data_locations is None
        and cas_placement_known is None
    ):
        return base
    resolved_cas = (cas_region or "").strip().lower() or (
        base.cas_region if base is not None else DEFAULT_TRANSFER_REGION
    )
    resolved_locs = (
        frozenset(
            loc.strip().lower()
            for loc in cas_data_locations
            if isinstance(loc, str) and loc.strip()
        )
        if cas_data_locations is not None
        else (base.cas_data_locations if base is not None else frozenset())
    )
    resolved_known = (
        cas_placement_known
        if cas_placement_known is not None
        else (base.cas_placement_known if base is not None else True)
    )
    return VmTransferContext(
        cas_region=resolved_cas,
        registry_region=(
            base.registry_region if base is not None else DEFAULT_TRANSFER_REGION
        ),
        cas_data_locations=resolved_locs,
        cas_placement_known=resolved_known,
    )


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


async def _launch_rates(
    session: AsyncSession, shape: AttemptShape, started_at: datetime
) -> tuple[Decimal | None, Decimal | None]:
    """Cost and marked-up charge in micro-dollars per second for *shape* at launch."""
    if not has_priced_parts(shape):
        return None, None
    on = started_at.astimezone(BILL_DAY).date()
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


def estimate_amount_row(
    attempt_id: UUID,
    *,
    account: str,
    cents: int,
    started_at: datetime,
    closed_months: Container[str],
    price_ids: list[UUID] | None = None,
) -> dict[str, Any]:
    """One `estimate` row for `compute_usage_amounts`, booked to an open month."""
    start_month = month_of(started_at.astimezone(BILL_DAY))
    return {
        "attempt_id": attempt_id,
        "kind": AmountKind.ESTIMATE,
        "account": account,
        "cents": cents,
        "booked_month": open_month(start_month, closed_months),
        "price_ids": price_ids,
    }


async def insert_estimate_amounts(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]]
) -> int:
    """Insert `estimate` rows on the partial unique index; returns count inserted."""
    if not rows:
        return 0
    added = await session.scalars(
        pg_insert(ComputeUsageAmount)
        .on_conflict_do_nothing(
            index_elements=["attempt_id"],
            index_where=sa.text("kind = 'estimate'"),
        )
        .returning(ComputeUsageAmount.amount_id),
        list(rows),
        execution_options={"render_nulls": True},
    )
    return len(added.all())


async def load_closed_months(
    session: AsyncSession, from_month: str | None = None
) -> frozenset[str]:
    """Invoice months already closed, optionally filtered from *from_month* onward."""
    stmt = sa.select(ComputeMonthClose.invoice_month)
    if from_month is not None:
        stmt = stmt.where(ComputeMonthClose.invoice_month >= from_month)
    return frozenset(await session.scalars(stmt))


async def _record_estimate(
    session: AsyncSession,
    attempt: ComputeUsageAttempt,
    payer: Payer,
    running_at: datetime | None,
    ended_at: datetime,
    *,
    closed_months: Container[str] | None = None,
) -> None:
    """Write *attempt*'s pre-markup cost estimate from its fixed launch rate."""
    if attempt.cost_micros_per_second is None:
        return
    seconds = (
        Decimal(0)
        if running_at is None
        else Decimal(str(max((ended_at - running_at).total_seconds(), 0.0)))
    )
    cents = estimate_from_rate(
        attempt.lane, Decimal(attempt.cost_micros_per_second), seconds
    )
    start_month = month_of(attempt.started_at.astimezone(BILL_DAY))
    # Review note (PR 3162): deliberately skips IMPORT_LOCK, which ge-billing holds up
    # to 5 min and close_month holds across BigQuery; blocking record_close would stall
    # job terminal acks behind billing. close_month and month_lines never read estimate
    # rows, and no reader filters kind='estimate' by booked_month.
    closed = (
        await load_closed_months(session, start_month)
        if closed_months is None
        else closed_months
    )
    row = estimate_amount_row(
        attempt.attempt_id,
        account=account_for(
            payer, attempt.user_id or "", organization_id=attempt.organization_id
        ),
        cents=cents,
        started_at=attempt.started_at,
        closed_months=closed,
    )
    await insert_estimate_amounts(session, [row])


async def _record_charge(
    session: AsyncSession,
    attempt: ComputeUsageAttempt,
    payer: Payer,
    running_at: datetime | None,
    ended_at: datetime,
) -> None:
    """Post *attempt*'s charge to the ledger when its organization was enrolled at
    launch; the charge is the one Settings → Charges shows (ADR-0039)."""
    cents = charge_cents(
        lane=attempt.lane,
        charge_micros_per_second=attempt.charge_micros_per_second,
        payer=payer,
        started_at=attempt.started_at,
        running_at=running_at,
        ended_at=ended_at,
    )
    if not cents or attempt.organization_id is None:
        return
    organization_id = UUID(attempt.organization_id)
    enrollment = (
        await session.execute(
            sa.select(Organization.charges_from, Organization.stripe_usage_from).where(
                Organization.organization_id == organization_id
            )
        )
    ).one_or_none()
    if enrollment is None:
        return
    charges_from, stripe_usage_from = enrollment
    if charges_from is None or attempt.started_at < charges_from:
        return
    entry_id = await session.scalar(
        sa.insert(LedgerEntry)
        .values(
            kind=LedgerEntryKind.COMPUTE_CHARGE,
            amount_usd_cents=cents,
            debit_account=account_for(
                payer, attempt.user_id or "", organization_id=attempt.organization_id
            ),
            credit_account=PLATFORM_COMPUTE_ACCOUNT,
            transaction_id=attempt.attempt_id,
            ref_type="compute_usage_attempt",
            ref_id=attempt.attempt_id,
        )
        .returning(LedgerEntry.entry_id)
    )
    if stripe_usage_from is None or attempt.started_at < stripe_usage_from:
        return
    await session.execute(
        pg_insert(StripeUsageDelivery)
        .values(
            entry_id=entry_id,
            attempt_id=attempt.attempt_id,
            organization_id=organization_id,
            amount_usd_cents=cents,
            identifier=f"ge:attempt:{attempt.attempt_id}",
            event_occurred_at=min(ended_at, datetime.now(UTC)),
        )
        .on_conflict_do_nothing(index_elements=[StripeUsageDelivery.entry_id])
    )
    await session.execute(
        sa.select(sa.func.pg_notify(QUEUE_CHANNEL, STRIPE_USAGE_SUBJECT))
    )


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
        session, attempt_shape, launch.started_at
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


async def record_missing_starts(
    session: AsyncSession, starts: Mapping[str, datetime]
) -> int:
    """Bulk-record *running_at* for open attempts in `compute_usage_active` whose
    `running_at` is still NULL, skipping already-started and closed attempts."""
    if not starts:
        return 0
    rows = (
        await session.execute(
            sa.select(ComputeUsageAttempt.attempt_id, ComputeUsageAttempt.attempt_key)
            .join(
                ComputeUsageActive,
                ComputeUsageActive.attempt_id == ComputeUsageAttempt.attempt_id,
            )
            .where(
                ComputeUsageAttempt.attempt_key.in_(starts.keys()),
                ComputeUsageActive.running_at.is_(None),
            )
        )
    ).all()
    if not rows:
        return 0
    await session.execute(
        pg_insert(ComputeUsageStart)
        .values([{"attempt_id": aid, "running_at": starts[key]} for aid, key in rows])
        .on_conflict_do_nothing(index_elements=["attempt_id"])
    )
    return len(rows)


async def record_start(
    session: AsyncSession, attempt_key: str, running_at: datetime
) -> bool:
    """Record *running_at* once for *attempt_key*; False if closed, unknown, or set."""
    return bool(await record_missing_starts(session, {attempt_key: running_at}))


#: GCS multi-region location codes (`eu` is Cloud Storage's documented European
#: multi-region code; `europe` is accepted for legacy config compatibility).
GCS_MULTI_REGIONS = frozenset({"us", "eu", "europe", "asia"})
#: Artifact Registry multi-region codes (AR uses `europe`, not `eu`).
_AR_MULTI_REGIONS = frozenset({"us", "europe", "asia"})
#: GCS predefined dual-region locations mapped to their member single regions.
_DUAL_REGIONS: dict[str, frozenset[str]] = {
    "nam4": frozenset({"us-central1", "us-east1"}),
    "eur4": frozenset({"europe-north1", "europe-west4"}),
    "eur5": frozenset({"europe-west1", "europe-west2"}),
    "eur7": frozenset({"europe-west2", "europe-west3"}),
    "eur8": frozenset({"europe-west3", "europe-west6"}),
    "asia1": frozenset({"asia-northeast1", "asia-northeast2"}),
}


def _same_gcs_location(
    attempt_region: str,
    cas_region: str,
    cas_data_locations: Container[str] = (),
) -> bool:
    """Whether *attempt_region* is same-location as GCS *cas_region*.

    Per GCP Cloud Storage network pricing, a single region is NOT same-location
    as a multi-region (`us`, `eu`, `asia`); exact single-region matches,
    configurable dual-region members (*cas_data_locations*), and predefined
    dual-region members (`nam4`, `eur4`, `eur5`, `eur7`, `eur8`, `asia1`) are
    exempt.
    """
    if attempt_region == cas_region:
        return True
    if attempt_region in cas_data_locations:
        return True
    members = _DUAL_REGIONS.get(cas_region)
    return members is not None and attempt_region in members


def _same_region_scope(attempt_region: str, home_region: str) -> bool:
    """Whether *attempt_region* sits within AR *home_region* (exact or multi-region)."""
    if attempt_region == home_region:
        return True
    if home_region not in _AR_MULTI_REGIONS:
        return False
    home_zone = _region_continent(home_region)
    return home_zone is not None and _region_continent(attempt_region) == home_zone


def _region_continent(
    region: str,
    data_locations: Container[str] = (),
    *,
    gcs: bool = False,
) -> str | None:
    """Map a GCP region, multi-region, or dual-region to its billing zone."""
    loc = region.strip().lower()
    if loc == "us" or loc.startswith(("us-", "northamerica-")) or loc == "nam4":
        return "na"
    if (
        (gcs and loc == "eu")
        or loc == "europe"
        or loc.startswith("europe-")
        or loc in {"eur4", "eur5", "eur7", "eur8"}
    ):
        return "eu"
    if gcs and loc == "asia-southeast2":
        return "id"
    if loc == "asia" or loc.startswith("asia-") or loc == "asia1":
        return "asia"
    if loc.startswith("southamerica-"):
        return "sa"
    if loc.startswith("australia-"):
        return "au"
    if loc.startswith("me-"):
        return "me"
    if loc.startswith("africa-"):
        return "af"
    if isinstance(data_locations, Iterable):
        member_zones = {
            z
            for member in data_locations
            if isinstance(member, str)
            and (z := _region_continent(member, gcs=gcs)) is not None
        }
        if len(member_zones) == 1:
            return next(iter(member_zones))
    return None


_GCS_SAME_ZONE_KIND: dict[str, TransferKind] = {
    "na": TransferKind.GCS_INTER_REGION_NA,
    "eu": TransferKind.GCS_INTER_REGION_EU,
    "asia": TransferKind.GCS_INTER_REGION_ASIA,
    "au": TransferKind.GCS_INTER_REGION_OCEANIA,
    "sa": TransferKind.GCS_INTER_REGION_LATAM,
    "me": TransferKind.GCS_INTER_REGION_ME,
}


def _gcs_transfer_kind(
    cas_region: str,
    dst_region: str,
    cas_data_locations: Container[str] = (),
) -> TransferKind:
    """Classify a non-exempt GCS CAS pull by exact source/destination pricing class."""
    src = _region_continent(cas_region, cas_data_locations, gcs=True)
    dst = _region_continent(dst_region, gcs=True)
    if src is not None and dst is not None:
        if src == dst and src in _GCS_SAME_ZONE_KIND:
            return _GCS_SAME_ZONE_KIND[src]
        if (pair := GCS_ZONE_PAIR_KIND.get((src, dst))) is not None:
            return pair
        if (pair := GCS_ZONE_PAIR_KIND.get((dst, src))) is not None:
            return pair
    return TransferKind.GCS_INTER_CONTINENTAL


def _ar_transfer_kind(src_region: str, dst_region: str) -> TransferKind:
    """Classify an inter-region AR pull by exact source/destination pricing class."""
    src = _region_continent(src_region)
    dst = _region_continent(dst_region)
    if src == "au" or dst == "au":
        return TransferKind.AR_INTER_CONTINENTAL_OCEANIA
    if src == "na" and dst == "na":
        return TransferKind.AR_INTER_REGION_US
    if src == "eu" and dst == "eu":
        return TransferKind.AR_INTER_REGION_EU
    if src == "asia" and dst == "asia":
        return TransferKind.AR_INTER_REGION_ASIA
    if src == "me" and dst == "me":
        return TransferKind.AR_INTER_REGION_ME
    if src == "af" or dst == "af":
        return TransferKind.AR_INTER_CONTINENTAL_AFRICA
    if src == "me" or dst == "me":
        return TransferKind.AR_INTER_CONTINENTAL_ME
    return TransferKind.AR_INTER_CONTINENTAL


async def _record_vm_transfers(
    session: AsyncSession,
    attempt: ComputeUsageAttempt,
    used: PhaseUsage,
    ended_at: datetime,
    ctx: VmTransferContext,
) -> None:
    """Emit idempotent `vm_transfer` events atomically with the attempt close.

    Runs in the caller's transaction alongside `_record_estimate` and `_record_charge`:
    `close_job_attempts` isolates all metering writes in a savepoint (leaving
    `usage_close_pending=True` for `close_terminal_attempts` to retry) and
    `JobUsageMeter.ended` rolls back and defers to the terminal sweep on fault.
    """
    legs: list[tuple[TransferKind, str, str, str, int]] = []
    if (
        attempt.region is not None
        and used.cas_read_bytes is not None
        and used.cas_read_bytes > 0
    ):
        if not ctx.cas_placement_known:
            logger.warning(
                "Skipping inter-region CAS transfer charge for attempt %s: "
                "CAS bucket placement/data_locations unknown (cas_region=%s)",
                attempt.attempt_id,
                ctx.cas_region,
            )
        elif not _same_gcs_location(
            attempt.region, ctx.cas_region, ctx.cas_data_locations
        ):
            gcs_kind = _gcs_transfer_kind(
                ctx.cas_region, attempt.region, ctx.cas_data_locations
            )
            if gcs_kind is TransferKind.GCS_INTER_REGION_NA:
                gcs_event_region = attempt.region
                gcs_event_key = f"vm:{attempt.attempt_id}:{gcs_kind.value}"
            else:
                gcs_event_region = ctx.cas_region
                gcs_event_key = (
                    f"vm:{attempt.attempt_id}:{gcs_kind.value}:{ctx.cas_region}"
                )
            legs.append(
                (
                    gcs_kind,
                    "egress",
                    gcs_event_region,
                    gcs_event_key,
                    used.cas_read_bytes,
                )
            )
    if attempt.region is not None:
        if used.registry_pull_bytes_by_region is not None:
            ar_us_bytes = 0
            ar_by_route: dict[tuple[TransferKind, str], int] = {}
            for raw_src, n in used.registry_pull_bytes_by_region.items():
                src_region = raw_src.strip().lower()
                if (
                    n <= 0
                    or not src_region
                    or _same_region_scope(attempt.region, src_region)
                ):
                    continue
                ar_kind = _ar_transfer_kind(src_region, attempt.region)
                if ar_kind is TransferKind.AR_INTER_REGION_US:
                    ar_us_bytes += n
                else:
                    route_key = (ar_kind, src_region)
                    ar_by_route[route_key] = ar_by_route.get(route_key, 0) + n
            if ar_us_bytes > 0:
                legs.append(
                    (
                        TransferKind.AR_INTER_REGION_US,
                        "egress",
                        attempt.region,
                        f"vm:{attempt.attempt_id}:{TransferKind.AR_INTER_REGION_US.value}",
                        ar_us_bytes,
                    )
                )
            for (ar_kind, src_region), route_bytes in sorted(
                ar_by_route.items(), key=lambda item: (item[0][0].value, item[0][1])
            ):
                legs.append(
                    (
                        ar_kind,
                        "egress",
                        src_region,
                        f"vm:{attempt.attempt_id}:{ar_kind.value}:{src_region}",
                        route_bytes,
                    )
                )
        elif (
            not _same_region_scope(attempt.region, ctx.registry_region)
            and used.registry_pull_bytes is not None
            and used.registry_pull_bytes > 0
        ):
            ar_kind = _ar_transfer_kind(ctx.registry_region, attempt.region)
            if ar_kind is TransferKind.AR_INTER_REGION_US:
                event_region = attempt.region
                event_key = f"vm:{attempt.attempt_id}:{ar_kind.value}"
            else:
                event_region = ctx.registry_region
                event_key = (
                    f"vm:{attempt.attempt_id}:{ar_kind.value}:{ctx.registry_region}"
                )
            legs.append(
                (ar_kind, "egress", event_region, event_key, used.registry_pull_bytes)
            )
    for kind, direction, event_region, event_key, n_bytes in legs:
        await record_transfer_event(
            session,
            TransferMeta(
                user_id=attempt.user_id,
                organization_id=attempt.organization_id,
                feature="vm_transfer",
                subject_kind="attempt",
                subject_id=str(attempt.attempt_id),
                transfer_kind=kind,
                direction=direction,
                region=event_region,
                payer=Payer.USER,
                event_key=event_key,
            ),
            n_bytes,
            occurred_at=ended_at,
        )


async def record_close(
    session: AsyncSession,
    attempt_key: str,
    *,
    running_at: datetime | None,
    ended_at: datetime,
    outcome: AttemptOutcome,
    failure_reason: str | None = None,
    machine_type: str | None = None,
    execution_name: str | None = None,
    approximations: tuple[str, ...] = (),
    usage: Mapping[str, Any] | None = None,
    closed_months: Container[str] | None = None,
    vm_transfer: VmTransferContext | None = None,
) -> bool:
    """Close *attempt_key* once and write its estimate and any ledger charge from its
    launch rate; False when the attempt was never recorded."""
    attempt = await session.scalar(
        sa.select(ComputeUsageAttempt).where(
            ComputeUsageAttempt.attempt_key == attempt_key
        )
    )
    if attempt is None:
        return False
    payer = payer_for(outcome, failure_reason)
    if attempt.user_id is None:
        payer = payer_for(AttemptOutcome.NEVER_STARTED)
    if running_at is not None and running_at > ended_at:
        running_at = ended_at
    closed_id = await session.scalar(
        pg_insert(ComputeUsageClose)
        .values(
            attempt_id=attempt.attempt_id,
            running_at=running_at,
            ended_at=ended_at,
            outcome=outcome,
            reason=failure_reason,
            payer=payer,
            payer_rule_version=PAYER_RULE_VERSION,
            machine_type=machine_type,
            execution_name=execution_name,
            approximations=list(approximations),
        )
        .on_conflict_do_nothing(index_elements=["attempt_id"])
        .returning(ComputeUsageClose.attempt_id)
    )
    used = PhaseUsage.model_validate(usage) if usage else None
    # Review note (PR 3162): live close estimate writes are covered by mock unit tests
    # in test_metering_shadow_charges.py; DB-backed tests are barred by Tests rule 9.
    if closed_id is not None:
        await _record_estimate(
            session,
            attempt,
            payer,
            running_at,
            ended_at,
            closed_months=closed_months,
        )
        await _record_charge(session, attempt, payer, running_at, ended_at)
        if used is not None and payer is Payer.USER:
            await _record_vm_transfers(
                session,
                attempt,
                used,
                ended_at,
                vm_transfer or VmTransferContext(),
            )
        if used is not None:
            await _record_measurement(session, attempt, used)
    elif used is not None:
        # Late usage arriving after a `final=True` close with `usage=None`: write
        # the measurement once and, on that first insertion, emit any missing
        # idempotent VM transfer legs using the committed close's payer & ended_at.
        inserted_measurement = await _record_measurement(session, attempt, used)
        if inserted_measurement:
            existing_close = (
                await session.execute(
                    sa.select(
                        ComputeUsageClose.payer, ComputeUsageClose.ended_at
                    ).where(ComputeUsageClose.attempt_id == attempt.attempt_id)
                )
            ).one_or_none()
            if existing_close is not None and existing_close[0] == Payer.USER:
                await _record_vm_transfers(
                    session,
                    attempt,
                    used,
                    existing_close[1],
                    vm_transfer or VmTransferContext(),
                )
    return True


async def _record_measurement(
    session: AsyncSession, attempt: ComputeUsageAttempt, used: PhaseUsage
) -> bool:
    """Append *used* for *attempt*, returning True iff a new row was inserted."""
    task = agent = model = None
    if attempt.subject_kind == "job":
        job = await session.get(JobSubmission, UUID(attempt.subject_id))
        if job is not None:
            task, agent, model = await graded_identity(
                session, job.harbor_job_config, job.source_agent_job_id
            )
    cores = used.trial_cpu_peak_cores
    columns = frozenset(ComputeUsageMeasurement.__table__.columns.keys())
    measured = {
        key: value
        for key, value in used.model_dump(
            exclude={"trial_cpu_peak_cores", "interval_seconds"}
        ).items()
        if key in columns
    }
    result = await session.execute(
        pg_insert(ComputeUsageMeasurement)
        .values(
            attempt_id=attempt.attempt_id,
            task_digest=task,
            agent=agent,
            model=model,
            **measured,
            trial_cpu_peak_cores=None if cores is None else Decimal(str(cores)),
            interval_seconds=Decimal(str(used.interval_seconds)),
        )
        .on_conflict_do_nothing(index_elements=["attempt_id"])
        .returning(ComputeUsageMeasurement.attempt_id)
    )
    return result.scalar_one_or_none() is not None


async def graded_identity(
    session: AsyncSession,
    config: Mapping[str, Any] | None,
    source_agent_job_id: UUID | None,
) -> tuple[str | None, str | None, str | None]:
    """(task, agent, model) whose output this job grades: its own one agent, else a
    regrade's source agent job's, since a regrade carries no agent of its own."""
    task, agent, model = job_task_and_agent(config)
    if agent is None and source_agent_job_id is not None:
        source = await session.get(JobSubmission, source_agent_job_id)
        if source is not None:
            _, agent, model = job_task_and_agent(source.harbor_job_config)
    return task, agent, model


async def measured_grader_peak(
    session: AsyncSession,
    config: Mapping[str, Any] | None,
    source_agent_job_id: UUID | None = None,
    *,
    owner: str | None,
) -> dict[str, float | int] | None:
    """The largest cores and memory *owner*'s graders of this task, agent and model used
    at declared limits; None unmeasured, or after a kill, timeout or unwatched run."""
    task, agent, model = await graded_identity(session, config, source_agent_job_id)
    # Without one known agent the key would match every agent-less row of the task.
    if task is None or agent is None:
        return None
    m, a, j = ComputeUsageMeasurement, ComputeUsageAttempt, JobSubmission
    # A run under lowered limits peaks below them, so it never sizes the next one; a
    # failed job's grader may have stopped early, so only succeeded jobs count.
    succeeded = sa.exists().where(
        j.job_id == sa.cast(a.subject_id, sa.Uuid), j.status == RunStatus.SUCCEEDED
    )
    declared = m.limit_cpus.is_(None) & m.limit_memory_mib.is_(None) & succeeded
    cores, memory, killed = (
        await session.execute(
            sa.select(
                sa.func.max(m.trial_cpu_peak_cores).filter(declared),
                sa.func.max(m.trial_memory_peak_mib).filter(declared),
                # A kill, a timeout, or a lowered run that could not watch for one
                # keeps the declaration. Review note (PR 1374): one tenant's veto only
                # restores the size graders had before 2026-11-01; it lowers nothing.
                sa.func.bool_or(
                    (m.oom_kills > 0)
                    | (m.verifier_timeouts > 0)
                    | (
                        ~m.oom_watched
                        & ~(m.limit_cpus.is_(None) & m.limit_memory_mib.is_(None))
                    )
                ),
            )
            .join(a, a.attempt_id == m.attempt_id)
            .where(
                m.task_digest == task,
                m.agent.is_not_distinct_from(agent),
                m.model.is_not_distinct_from(model),
                a.phase == "grader",
                a.user_id.is_not_distinct_from(owner),
            )
        )
    ).one()
    if killed or cores is None or memory is None:
        return None
    return {"cores": float(cores), "memory_mib": int(memory)}


async def measured_agent_disk(
    session: AsyncSession, config: Mapping[str, Any] | None, *, owner: str | None
) -> int | None:
    """The most boot disk, in GiB, *owner*'s agent phases of this one task used over
    every agent and model; None for a job of several tasks or one never measured."""
    task, _, _ = job_task_and_agent(config)
    if task is None:
        return None
    m, a = ComputeUsageMeasurement, ComputeUsageAttempt
    # Review finding shown invalid: every agent run counts, failed or censored, as a
    # censored peak is still disk the task used. Only the paying account's runs count,
    # so a run that filled its disk raises only its own account's next disk.
    return await session.scalar(
        sa.select(sa.func.max(m.disk_peak_gib))
        .join(a, a.attempt_id == m.attempt_id)
        .where(
            m.task_digest == task,
            a.phase == "agent",
            a.user_id.is_not_distinct_from(owner),
        )
    )


def job_task_and_agent(
    config: Mapping[str, Any] | None,
) -> tuple[str | None, str | None, str | None]:
    """(task digest, agent, model) of a job running one task with one agent; each is
    None where the job names several or none."""
    tasks, agents = (
        (config or {}).get("tasks") or [],
        (config or {}).get("agents") or [],
    )
    task = (
        task_reference_digest(str(tasks[0].get("path", "")))
        if len(tasks) == 1 and isinstance(tasks[0], Mapping)
        else None
    )
    if len(agents) != 1 or not isinstance(agents[0], Mapping):
        return task, None, None
    name, model = agents[0].get("name"), agents[0].get("model_name")
    return task, str(name) if name else None, str(model) if model else None


def feature_of(job: JobSubmission) -> str:
    """The feature a job's compute is reported under: its kind."""
    return job.kind


class JobUsageMeter:
    """The `LaunchMeter` VM runners report to; it reads each job's owner by id."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        *,
        vm_transfer: VmTransferContext | None = None,
    ) -> None:
        """Write through *sessionmaker*, committing each record itself."""
        self._sessionmaker = sessionmaker
        self._clock = clock
        self._vm_transfer = vm_transfer

    @property
    def vm_transfer(self) -> VmTransferContext | None:
        """Current worker-level VM transfer context for launch-time capture."""
        return self._vm_transfer

    async def launched(self, record: LaunchRecord) -> None:
        """Write the attempt before the runner's create call; a failure is logged."""
        try:
            await self._launched(record)
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            logger.warning(
                "usage record failed for %s", record.attempt_key, exc_info=True
            )

    async def started(self, attempt_key: str, running_at: datetime) -> None:
        """Record when *attempt_key* entered RUNNING; a failure is logged."""
        try:
            await self._started(attempt_key, running_at)
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            logger.warning("usage start failed for %s", attempt_key, exc_info=True)

    async def ended(self, ending: PhaseEnding) -> None:
        """Close a phase that succeeded, or an attempt the runner replaced; a failure
        is logged and the terminal sweep closes it."""
        try:
            await self._ended(ending)
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            logger.warning(
                "usage close failed for %s", ending.attempt_key, exc_info=True
            )

    async def _launched(self, record: LaunchRecord) -> None:
        """Write *record*'s attempt with its job's owner and feature."""
        async with self._sessionmaker() as session:
            job = await session.get(JobSubmission, record.job_id)
            if job is None:
                return
            await record_launch(
                session,
                Launch(
                    attempt_key=record.attempt_key,
                    user_id=job.submitted_by,
                    organization_id=(
                        str(job.organization_id)
                        if job.organization_id is not None
                        else None
                    ),
                    feature=feature_of(job),
                    lane=job.environment,
                    subject_kind="job",
                    subject_id=str(record.job_id),
                    phase=record.phase,
                    attempt_number=record.attempt,
                    machine_type=record.machine_type,
                    region=record.region,
                    provisioning_model=record.provisioning_model,
                    boot_disk_gib=record.boot_disk_gib,
                    gpu_type=record.gpu_type,
                    gpu_count=record.gpu_count,
                    external_ip=record.external_ip,
                    started_at=self._clock(),
                ),
            )
            await session.commit()

    async def _started(self, attempt_key: str, running_at: datetime) -> None:
        """Persist *running_at* for *attempt_key*."""
        async with self._sessionmaker() as session:
            if await record_start(session, attempt_key, running_at):
                await session.commit()

    async def _ended(self, ending: PhaseEnding) -> None:
        """Close *ending*'s attempt."""
        async with self._sessionmaker() as session:
            await record_close(
                session,
                ending.attempt_key,
                running_at=ending.running_at,
                ended_at=ending.ended_at,
                outcome=AttemptOutcome.COMPLETED
                if ending.completed
                else AttemptOutcome.FAILED,
                failure_reason=None if ending.completed else REPLACED_REASON,
                machine_type=ending.machine_type,
                usage=ending.usage,
                vm_transfer=_vm_transfer_for_record(
                    self._vm_transfer,
                    cas_region=ending.cas_region,
                    cas_data_locations=ending.cas_data_locations,
                    cas_placement_known=ending.cas_placement_known,
                ),
            )
            await session.commit()


#: How a terminal job's attempts end, for live closes and the backfill alike.
JOB_OUTCOMES = {
    RunStatus.SUCCEEDED: AttemptOutcome.COMPLETED,
    RunStatus.CANCELLED: AttemptOutcome.CANCELLED,
    RunStatus.FAILED: AttemptOutcome.FAILED,
}

#: A phase the lane reports SUCCEEDED completed, whatever the job did later; any other
#: phase state takes the job's outcome and reason, so a platform failure stays ours.
PHASE_SUCCEEDED = "SUCCEEDED"


async def close_job_attempts(
    session: AsyncSession,
    job: JobSubmission,
    status: RunStatus,
    metadata: Callable[[], Awaitable[Mapping[str, Any] | None]],
    now: datetime,
    *,
    final: bool = False,
    closed_months: Container[str] | None = None,
    vm_transfer: VmTransferContext | None = None,
) -> None:
    """`_close_job_attempts` in a savepoint; a failure is logged and rolled back to it,
    never raised into the job's terminal ack (the books never fail a job)."""
    try:
        async with session.begin_nested():
            await _close_job_attempts(
                session,
                job,
                status,
                metadata,
                now,
                final=final,
                closed_months=closed_months,
                vm_transfer=vm_transfer,
            )
            if final:
                job.usage_close_pending = False
    except Exception:  # noqa: BLE001 -- the sweep retries what this pass could not close
        logger.warning("usage close failed for %s", job.job_id, exc_info=True)


async def _close_job_attempts(
    session: AsyncSession,
    job: JobSubmission,
    status: RunStatus,
    metadata: Callable[[], Awaitable[Mapping[str, Any] | None]],
    now: datetime,
    *,
    final: bool = False,
    closed_months: Container[str] | None = None,
    vm_transfer: VmTransferContext | None = None,
) -> None:
    """At job terminal, close every attempt of *job* still open (KTD4).

    An attempt the runner's phase report names keeps its own times; one it does not
    name never started, unless the lane has no report (None), when its launch is the
    start. An unreadable report leaves them open for the sweep, unless *final*.
    """
    open_attempts = list(
        await session.scalars(
            sa.select(ComputeUsageAttempt)
            .outerjoin(ComputeUsageClose)
            .where(
                ComputeUsageAttempt.subject_kind == "job",
                ComputeUsageAttempt.subject_id == str(job.job_id),
                ComputeUsageClose.attempt_id.is_(None),
            )
        )
    )
    if not open_attempts:
        return
    unavailable: tuple[str, ...] = ()
    # Review note (PR 1048): no provider I/O inside the transaction; the one lane
    # with a report (Batch) builds it from its `runner_handles` row in this database.
    try:
        report = await metadata()
    except Exception:  # noqa: BLE001 -- metering must not fail a finished job
        if not final:
            logger.warning("phase report unavailable for %s; sweep closes", job.job_id)
            return
        report, unavailable = None, ("report_unavailable",)
    if closed_months is None:
        priced = [a for a in open_attempts if a.cost_micros_per_second is not None]
        if priced:
            earliest = min(month_of(a.started_at.astimezone(BILL_DAY)) for a in priced)
            closed_months = await load_closed_months(session, earliest)
    phases = _phase_records(report)
    outcome = JOB_OUTCOMES[status]
    for attempt in open_attempts:
        record = phases.get(attempt.attempt_key)
        approximations: tuple[str, ...] = ()
        if record is not None:
            running_at = _when(record.get("running_at"))
            ended_at = _when(record.get("ended_at")) or now
        elif report is None:
            running_at, ended_at = attempt.started_at, now
            approximations = ("launch_to_terminal", *unavailable)
        else:
            running_at, ended_at = None, now
        reported = (
            AttemptOutcome.COMPLETED
            if record and record.get("state") == PHASE_SUCCEEDED
            else None
        )
        ending = (
            AttemptOutcome.NEVER_STARTED if running_at is None else reported or outcome
        )
        raw_cas_region = record.get("cas_region") if record else None
        raw_cas_locs = record.get("cas_data_locations") if record else None
        raw_cas_known = record.get("cas_placement_known") if record else None
        attempt_vm_transfer = _vm_transfer_for_record(
            vm_transfer,
            cas_region=raw_cas_region if isinstance(raw_cas_region, str) else None,
            cas_data_locations=(
                raw_cas_locs
                if isinstance(raw_cas_locs, (list, tuple, set, frozenset))
                else None
            ),
            cas_placement_known=(
                raw_cas_known if isinstance(raw_cas_known, bool) else None
            ),
        )
        await record_close(
            session,
            attempt.attempt_key,
            running_at=running_at,
            ended_at=ended_at,
            outcome=ending,
            failure_reason=job.failure_reason
            if ending is AttemptOutcome.FAILED
            else None,
            machine_type=record.get("machine_type") if record else None,
            approximations=approximations,
            usage=record.get("usage") if record else None,
            closed_months=closed_months,
            vm_transfer=attempt_vm_transfer,
        )


async def close_terminal_attempts(
    session: AsyncSession,
    metadata: Callable[[JobSubmission], Awaitable[Mapping[str, Any] | None]],
    now: datetime,
    *,
    vm_transfer: VmTransferContext | None = None,
) -> int:
    """Recover marked terminal jobs, locking each against a concurrent late attempt."""
    jobs = (
        await session.scalars(
            sa.select(JobSubmission)
            .where(JobSubmission.usage_close_pending.is_(True))
            .order_by(JobSubmission.job_id)
            .with_for_update(key_share=True, skip_locked=True)
        )
    ).all()
    if not jobs:
        return 0
    closed_months = await load_closed_months(session)
    for job in jobs:
        await close_job_attempts(
            session,
            job,
            job.status,
            partial(metadata, job),
            job.finished_at or now,
            final=True,
            closed_months=closed_months,
            vm_transfer=vm_transfer,
        )
    return len(jobs)


def _phase_records(metadata: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """The runner's phase records keyed by attempt key (the job name's last part)."""
    found: dict[str, dict[str, Any]] = {}
    for record in ((metadata or {}).get("phases") or {}).values():
        if isinstance(record, dict) and record.get("job_name"):
            found[str(record["job_name"]).rsplit("/", 1)[-1]] = record
    return found


def _when(raw: object) -> datetime | None:
    """An ISO timestamp from a phase report, or None."""
    return datetime.fromisoformat(raw) if isinstance(raw, str) and raw else None


class _Executions(Protocol):
    """The part of `CloudRunJobs` a close reads."""

    async def get(self, name: str) -> ExecutionView | None:
        """One execution as it stands."""
        ...


def cloud_run_recorder(
    sessions: async_sessionmaker[AsyncSession],
    *,
    attempt_key: str,
    user_id: str | None,
    feature: str,
    subject_kind: str,
    subject_id: str,
    organization_id: str | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> LaunchRecorder:
    """The recorder a plugin or Task QA launch calls first, committing on its own; a
    shape naming a VM lane (Batch) is recorded there with its machine and disk."""

    async def record(shape: JobShape) -> str:
        """Write the attempt with the template's shape; the key it is filed under, even
        when the write raises, as a commit whose reply was lost may have succeeded."""
        # A Batch VM goes under its job id (`plugin_run_attempt_key`).
        # Reviewed 2026-11-11 (PR 1773): `shape.job` is the bare id, and
        # rpartition keeps a name with no `/jobs/` whole, so both forms give
        # one key (test_usage_backfill's keyed-by-its-batch-job params).
        key = (
            plugin_run_attempt_key("", shape.job)
            if shape.lane and shape.lane != CLOUD_RUN_LANE
            else attempt_key
        )
        try:
            async with sessions() as session:
                await record_launch(
                    session,
                    Launch(
                        attempt_key=key,
                        user_id=user_id,
                        organization_id=organization_id,
                        feature=feature,
                        lane=shape.lane or CLOUD_RUN_LANE,
                        subject_kind=subject_kind,
                        subject_id=subject_id,
                        machine_type=shape.machine_type,
                        region=shape.region,
                        provisioning_model="STANDARD",
                        vcpus=shape.vcpus,
                        memory_mib=shape.memory_mib,
                        boot_disk_gib=shape.boot_disk_gib,
                        external_ip=shape.external_ip,
                        started_at=clock(),
                    ),
                )
                await session.commit()
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            # Review (STA-505): every failure is caught, and `CloudRunJobs.run` launched
            # after one on main too; refusing a write that failed before its commit is
            # a new refusal on a run (Code 14). A key with no row is never looked up,
            # as `launched_execution` reads open rows, so that launch is not recovered.
            logger.warning("usage record failed for attempt %s", key, exc_info=True)
        return key

    return record


_EXECUTION_OUTCOMES = {
    ExecutionState.SUCCEEDED: AttemptOutcome.COMPLETED,
    ExecutionState.CANCELLED: AttemptOutcome.CANCELLED,
    ExecutionState.FAILED: AttemptOutcome.FAILED,
    ExecutionState.RUNNING: AttemptOutcome.CANCELLED,
}


async def record_cloud_run_start(
    sessions: async_sessionmaker[AsyncSession],
    attempt_key: str,
    running_at: datetime,
) -> None:
    """Record *running_at* for a Cloud Run or Batch plugin execution; errors are
    logged so a books error never holds back a launch or poll."""
    try:
        async with sessions() as session:
            if await record_start(session, attempt_key, running_at):
                await session.commit()
    except Exception:  # noqa: BLE001 -- the usage books never fail a run
        logger.warning("usage start failed for %s", attempt_key, exc_info=True)


async def close_cloud_run(
    sessions: async_sessionmaker[AsyncSession],
    jobs: _Executions,
    attempt_key: str,
    execution: str,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    subject_id: str | None = None,
) -> None:
    """Close a Cloud Run attempt from its execution's own start and completion; a
    failure is logged, so a books error never holds back a finished run."""
    try:
        await _close_cloud_run(sessions, jobs, attempt_key, execution, now, subject_id)
    except Exception:  # noqa: BLE001 -- the usage books never fail a finished run
        logger.warning("usage close failed for %s", attempt_key, exc_info=True)


async def _close_cloud_run(
    sessions: async_sessionmaker[AsyncSession],
    jobs: _Executions,
    attempt_key: str,
    execution: str,
    now: Callable[[], datetime],
    subject_id: str | None = None,
) -> None:
    """Read the execution's times and write the attempt's close; with no execution,
    every open attempt for *subject_id*'s analysis closes as never started too."""
    view = await jobs.get(execution) if execution else None
    running_at = view.start_time if view is not None else None
    outcome = (
        _EXECUTION_OUTCOMES[view.state]
        if view is not None and running_at is not None
        else AttemptOutcome.NEVER_STARTED
    )
    async with sessions() as session:
        await record_close(
            session,
            attempt_key,
            running_at=running_at,
            ended_at=(view.completion_time if view is not None else None) or now(),
            outcome=outcome,
            execution_name=execution or None,
        )
        if not execution and subject_id is not None:
            # A Batch launch records under the job id it made before the create call,
            # so a failed create leaves that key behind with no handle to name it.
            stranded = await session.scalars(
                sa.select(ComputeUsageAttempt.attempt_key).where(
                    ComputeUsageAttempt.subject_kind == "analysis",
                    ComputeUsageAttempt.subject_id == subject_id,
                    ~sa.exists().where(
                        ComputeUsageClose.attempt_id == ComputeUsageAttempt.attempt_id
                    ),
                )
            )
            stranded_keys = stranded.all()
            if stranded_keys:
                closed_months = await load_closed_months(session)
                for key in stranded_keys:
                    await record_close(
                        session,
                        key,
                        running_at=None,
                        ended_at=now(),
                        outcome=AttemptOutcome.NEVER_STARTED,
                        closed_months=closed_months,
                    )
        await session.commit()


def plugin_run_attempt_key(analysis_id: str, execution: str | None = None) -> str:
    """The attempt key of one plugin run's execution: a Batch job's id, as a trial's is,
    since Batch labels its VM `batch-job-id` with it and bill lines match on that."""
    job = (execution or "").rpartition("/jobs/")[2]
    return job if job.startswith(BATCH_JOB_PREFIX) else f"plugin_run:{analysis_id}"


def conversation_feature(plugin: str) -> str:
    """The feature a conversation's compute is reported under: its plugin."""
    return plugin.replace("-", "_")


def task_qa_attempt_key(session_id: str, generation: int) -> str:
    """The attempt key of one Task QA generation's execution."""
    return f"task_qa:{session_id}:{generation}"


def trace_conversion_attempt_key(group_id: str) -> str:
    """The attempt key of one trace group conversion's Cloud Run execution."""
    return f"trace_conversion:{group_id}"


__all__ = [
    "CLOUD_RUN_LANE",
    "GCS_MULTI_REGIONS",
    "close_cloud_run",
    "cloud_run_recorder",
    "plugin_run_attempt_key",
    "conversation_feature",
    "task_qa_attempt_key",
    "trace_conversion_attempt_key",
    "JobUsageMeter",
    "Launch",
    "VmTransferContext",
    "close_job_attempts",
    "estimate_amount_row",
    "insert_estimate_amounts",
    "load_closed_months",
    "record_close",
    "record_cloud_run_start",
    "record_launch",
    "record_missing_starts",
    "record_start",
    "vm_transfer_context_from_settings",
]
