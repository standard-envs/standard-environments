"""Unit tests for Batch VM inter-region/NAT transfer metering on `record_close`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ComputeUsageAttempt
from ge_api.services.transfer_metering import RecordedTransfer, TransferMeta
from ge_core.config import GcpBatchSettings
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.pricing import TransferKind
from ge_core.metering.usage import UsageSource
from ge_core.ports.runner import RunStatus
from ge_worker.metering import (
    VmTransferContext,
    close_job_attempts,
    record_close,
    vm_transfer_context_from_settings,
)

PG = postgresql.dialect()
ORG_ID = str(uuid4())
LAUNCH_AT = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)
RUNNING_AT = LAUNCH_AT + timedelta(seconds=30)
ENDED_AT = RUNNING_AT + timedelta(seconds=300)


class _Rows:
    """Minimal stand-in for `sqlalchemy.Result`."""

    def __init__(self, items: list[Any]) -> None:
        """Store *items*."""
        self._items = items

    def __iter__(self) -> Any:
        """Iterate stored items."""
        return iter(self._items)

    def all(self) -> list[Any]:
        """Return all stored items."""
        return list(self._items)

    def one_or_none(self) -> Any:
        """Return first item or None."""
        return next(iter(self._items), None)


@dataclass
class _Session:
    """Mock `AsyncSession` capturing closes and measurements."""

    attempt: ComputeUsageAttempt
    closed: set[UUID] = field(default_factory=set)
    measurements: list[dict[str, Any]] = field(default_factory=list)
    savepoints: int = 0

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        """Track nested savepoints and roll back closed/measurement state on error."""
        self.savepoints += 1
        saved_closed = set(self.closed)
        saved_measurements = list(self.measurements)
        try:
            yield
        except BaseException:
            self.closed = saved_closed
            self.measurements = saved_measurements
            raise

    async def get(self, _model: Any, _pk: Any) -> Any:
        """Return no job row for measurement identity lookup."""
        return None

    async def scalar(self, stmt: Any) -> Any:
        """Serve attempt lookup and close insert idempotency."""
        compiled = stmt.compile(dialect=PG)
        sql, bound = str(compiled), dict(compiled.params)
        if "FROM compute_usage_attempts" in sql:
            return self.attempt
        if sql.startswith("INSERT INTO compute_usage_closes"):
            if bound["attempt_id"] in self.closed:
                return None
            self.closed.add(bound["attempt_id"])
            return bound["attempt_id"]
        raise AssertionError(sql)

    async def scalars(self, _stmt: Any, params: Any = None, **_: Any) -> _Rows:
        """Return empty closed-month list or fake estimate IDs."""
        return _Rows([uuid4() for _ in params] if isinstance(params, list) else [])

    async def execute(self, stmt: Any, *_args: Any, **_kw: Any) -> Any:
        """Record measurement inserts and return no org enrollment."""
        compiled = stmt.compile(dialect=PG)
        sql, bound = str(compiled), dict(compiled.params)
        if "FROM organizations" in sql:
            return _Rows([])
        if sql.startswith("INSERT INTO compute_usage_measurements"):
            self.measurements.append(bound)
            return None
        raise AssertionError(sql)


def _attempt(**overrides: Any) -> ComputeUsageAttempt:
    """Build a user-paid Batch attempt in a non-home region."""
    data: dict[str, Any] = {
        "attempt_id": uuid4(),
        "attempt_key": "ge-job-agent",
        "source": UsageSource.LIVE,
        "user_id": "alice",
        "organization_id": ORG_ID,
        "feature": "harbor_run",
        "lane": "gcpbatch",
        "subject_kind": "job",
        "subject_id": str(uuid4()),
        "machine_type": "n2-standard-4",
        "vcpus": Decimal(4),
        "memory_mib": 16384,
        "region": "us-central1",
        "provisioning_model": "STANDARD",
        "cost_micros_per_second": Decimal(560),
        "charge_micros_per_second": Decimal(700),
        "started_at": LAUNCH_AT,
    } | overrides
    return ComputeUsageAttempt(**data)


def test_vm_transfer_context_from_settings_parses_regions_and_external_ip() -> None:
    """Derive CAS/registry regions and NAT flag from `GcpBatchSettings`."""
    settings = GcpBatchSettings(
        region="us-east1",
        registry_host="us-west1-docker.pkg.dev",
        external_ip=False,
    )
    assert vm_transfer_context_from_settings(settings) == VmTransferContext(
        cas_region="us-east1",
        registry_region="us-west1",
        external_ip=False,
    )
    fallback = GcpBatchSettings(
        region="us-east4",
        runner_image="us-central1-docker.pkg.dev/p/ge/runner:main",
        external_ip=True,
    )
    assert vm_transfer_context_from_settings(fallback) == VmTransferContext(
        cas_region="us-east4",
        registry_region="us-central1",
        external_ip=True,
    )


async def test_record_close_persists_bytes_and_emits_inter_region_and_nat_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Winning user close records all 4 byte cols and 3 idempotent transfer legs."""
    attempt = _attempt(region="us-central1")
    session = _Session(attempt)
    recorded: list[tuple[TransferMeta, int, datetime | None]] = []

    async def fake_record(
        _session: AsyncSession,
        meta: TransferMeta,
        n_bytes: int,
        *,
        occurred_at: datetime | None = None,
    ) -> RecordedTransfer:
        """Capture emitted VM transfer calls."""
        recorded.append((meta, n_bytes, occurred_at))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", fake_record)
    usage = {
        "samples": 2,
        "cas_read_bytes": 50_000,
        "registry_pull_bytes": 120_000,
        "nat_bytes": 100_000,
        "net_rx_bytes": 240_000,
        "net_tx_bytes": 30_000,
    }
    ctx = VmTransferContext(
        cas_region="us-east1", registry_region="us-east1", external_ip=False
    )

    assert await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage=usage,
        vm_transfer=ctx,
    )
    # Repeat close is a no-op for transfer events.
    assert await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage=usage,
        vm_transfer=ctx,
    )

    assert session.measurements[0]["cas_read_bytes"] == 50_000
    assert session.measurements[0]["registry_pull_bytes"] == 120_000
    assert session.measurements[0]["net_rx_bytes"] == 240_000
    assert session.measurements[0]["net_tx_bytes"] == 30_000

    assert len(recorded) == 3
    by_kind = {meta.transfer_kind: (meta, n, when) for meta, n, when in recorded}
    assert set(by_kind) == {
        TransferKind.GCS_INTER_REGION_NA,
        TransferKind.AR_INTER_REGION_US,
        TransferKind.CLOUD_NAT_PROCESSING,
    }
    # CLOUD_NAT_PROCESSING bills directly from `nat_bytes`, not `/proc/net/dev`.
    for kind, expected_dir, expected_bytes in (
        (TransferKind.GCS_INTER_REGION_NA, "egress", 50_000),
        (TransferKind.AR_INTER_REGION_US, "egress", 120_000),
        (TransferKind.CLOUD_NAT_PROCESSING, "nat", 100_000),
    ):
        meta, n_bytes, when = by_kind[kind]
        assert meta.feature == "vm_transfer"
        assert meta.subject_kind == "attempt"
        assert meta.subject_id == str(attempt.attempt_id)
        assert meta.event_key == f"vm:{attempt.attempt_id}:{kind.value}"
        assert meta.direction == expected_dir
        assert meta.region == "us-central1"
        assert meta.payer is Payer.USER
        assert meta.user_id == "alice"
        assert meta.organization_id == ORG_ID
        assert n_bytes == expected_bytes
        assert when == ENDED_AT


@pytest.mark.parametrize(
    ("region", "outcome", "external_ip", "usage"),
    [
        pytest.param(
            "us-east1",
            AttemptOutcome.COMPLETED,
            True,
            {
                "cas_read_bytes": 100,
                "registry_pull_bytes": 200,
                "nat_bytes": 300,
                "net_rx_bytes": 300,
                "net_tx_bytes": 400,
            },
            id="same-region-and-external-ip",
        ),
        pytest.param(
            "us-central1",
            AttemptOutcome.PREEMPTED,
            False,
            {
                "cas_read_bytes": 100,
                "registry_pull_bytes": 200,
                "nat_bytes": 300,
                "net_rx_bytes": 300,
                "net_tx_bytes": 400,
            },
            id="platform-paid",
        ),
        pytest.param(
            None,
            AttemptOutcome.COMPLETED,
            True,
            {"cas_read_bytes": 100, "registry_pull_bytes": 200},
            id="unknown-region",
        ),
        pytest.param(
            "us-central1",
            AttemptOutcome.COMPLETED,
            False,
            {
                "cas_read_bytes": 0,
                "registry_pull_bytes": 0,
                "nat_bytes": 0,
                "net_rx_bytes": 1_000_000,
                "net_tx_bytes": 500_000,
            },
            id="zero-bytes",
        ),
    ],
)
async def test_record_close_skips_vm_transfer_when_inapplicable(
    monkeypatch: pytest.MonkeyPatch,
    region: str | None,
    outcome: AttemptOutcome,
    external_ip: bool,
    usage: dict[str, int],
) -> None:
    """Same-region, external-IP, platform-paid, unknown-region, or 0-byte skip."""
    attempt = _attempt(region=region)
    session = _Session(attempt)
    spy = AsyncMock()
    monkeypatch.setattr("ge_worker.metering.record_transfer_event", spy)

    await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=outcome,
        usage=usage,
        vm_transfer=VmTransferContext(
            cas_region="us-east1",
            registry_region="us-east1",
            external_ip=external_ip,
        ),
    )
    spy.assert_not_awaited()


async def test_multi_region_home_and_pga_only_nat_do_not_overcharge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GCS multi-region `us` -> `us-central1` bills inter-region CAS (per GCP
    pricing); AR multi-region `us` -> `us-central1` stays 0; PGA-only NIC rx
    yields 0 NAT bytes."""
    attempt = _attempt(region="us-central1")
    session = _Session(attempt)
    recorded: list[tuple[TransferKind | str, int]] = []

    async def capture(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        recorded.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)

    await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "cas_read_bytes": 500_000,
            "registry_pull_bytes": 300_000,
            "net_rx_bytes": 800_000,
            "net_tx_bytes": 0,
        },
        vm_transfer=VmTransferContext(
            cas_region="us", registry_region="us", external_ip=False
        ),
    )
    assert recorded == [(TransferKind.GCS_INTER_REGION_NA, 500_000)]


async def test_vm_transfer_failure_rolls_back_close_savepoint_and_retries_durably(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient VM transfer write failure rolls back `close_job_attempts`'s
    savepoint, keeps `usage_close_pending=True`, never fails the job, and succeeds
    on the next sweep retry without dropping any transfer leg."""
    from types import SimpleNamespace

    attempt = _attempt(region="us-central1")
    job = SimpleNamespace(
        job_id=UUID(attempt.subject_id),
        status=RunStatus.SUCCEEDED,
        failure_reason=None,
        usage_close_pending=True,
    )

    class _SweepSession(_Session):
        async def scalars(self, stmt: Any, params: Any = None, **_: Any) -> _Rows:
            sql = str(stmt.compile(dialect=PG))
            if "FROM compute_usage_attempts" in sql:
                return _Rows(
                    [] if self.attempt.attempt_id in self.closed else [self.attempt]
                )
            return await super().scalars(stmt, params)

    session = _SweepSession(attempt)
    committed_legs: list[tuple[TransferKind | str, int]] = []
    fail_second_leg = [True]

    async def flaky_record(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        if fail_second_leg[0] and meta.transfer_kind is TransferKind.AR_INTER_REGION_US:
            fail_second_leg[0] = False
            raise RuntimeError("transient watermark lock timeout")
        committed_legs.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", flaky_record)
    usage = {
        "cas_read_bytes": 100_000,
        "registry_pull_bytes": 200_000,
        "nat_bytes": 50_000,
    }

    async def report() -> dict[str, Any]:
        job_name = f"projects/p/locations/us-central1/jobs/{attempt.attempt_key}"
        return {
            "phases": {
                "agent": {
                    "job_name": job_name,
                    "state": "SUCCEEDED",
                    "running_at": RUNNING_AT.isoformat(),
                    "ended_at": ENDED_AT.isoformat(),
                    "usage": usage,
                    "external_ip": False,
                }
            }
        }

    ctx = VmTransferContext(
        cas_region="us-east1", registry_region="us-east1", external_ip=False
    )

    # First pass fails on 2nd transfer leg: job stays healthy, savepoint rolls back,
    # attempt remains unclosed, and usage_close_pending stays True for sweep retry.
    await close_job_attempts(
        cast(AsyncSession, session),
        cast(Any, job),
        RunStatus.SUCCEEDED,
        report,
        ENDED_AT,
        final=True,
        closed_months=frozenset(),
        vm_transfer=ctx,
    )
    assert session.savepoints == 1
    assert attempt.attempt_id not in session.closed
    assert job.usage_close_pending is True

    # Sweep retry succeeds atomically, writing compute close + all 3 transfer legs.
    committed_legs.clear()
    await close_job_attempts(
        cast(AsyncSession, session),
        cast(Any, job),
        RunStatus.SUCCEEDED,
        report,
        ENDED_AT,
        final=True,
        closed_months=frozenset(),
        vm_transfer=ctx,
    )
    assert session.savepoints == 2
    assert attempt.attempt_id in session.closed
    assert job.usage_close_pending is False
    assert committed_legs == [
        (TransferKind.GCS_INTER_REGION_NA, 100_000),
        (TransferKind.AR_INTER_REGION_US, 200_000),
        (TransferKind.CLOUD_NAT_PROCESSING, 50_000),
    ]


async def test_raw_nic_counters_never_bill_cloud_nat_without_direct_nat_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw `/proc/net/dev` bytes (including workload Google API downloads or PGA TX
    ACKs) are telemetry only; `CLOUD_NAT_PROCESSING` bills solely from `nat_bytes`."""
    gib = 1024**3
    attempt = _attempt(region="us-east1")
    session = _Session(attempt)
    spy = AsyncMock()
    monkeypatch.setattr("ge_worker.metering.record_transfer_event", spy)

    # Workload downloads 1 GiB from storage.googleapis.com and sends 50 MiB PGA TX ACKs
    # with zero CAS/AR counters and no direct `nat_bytes` -> 0 NAT events.
    await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "cas_read_bytes": 0,
            "registry_pull_bytes": 0,
            "net_rx_bytes": gib,
            "net_tx_bytes": 50_000_000,
        },
        vm_transfer=VmTransferContext(
            cas_region="us-east1", registry_region="us-east1", external_ip=False
        ),
    )
    spy.assert_not_awaited()
    assert session.measurements[0]["net_rx_bytes"] == gib
    assert session.measurements[0]["net_tx_bytes"] == 50_000_000

    # Direct `nat_bytes` bills exact Cloud NAT processing when no external IP.
    attempt2 = _attempt(region="us-east1")
    session2 = _Session(attempt2)
    recorded: list[tuple[TransferKind | str, int]] = []

    async def capture(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        """Capture transfer kind and byte count."""
        recorded.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)
    await record_close(
        cast(AsyncSession, session2),
        attempt2.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "nat_bytes": 500_000,
            "net_rx_bytes": gib,
            "net_tx_bytes": gib,
        },
        vm_transfer=VmTransferContext(
            cas_region="us-east1", registry_region="us-east1", external_ip=False
        ),
    )
    assert recorded == [(TransferKind.CLOUD_NAT_PROCESSING, 500_000)]


async def test_per_region_ar_classification_and_all_region_pga_nat_subtraction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-image AR regions classify independently of runner registry_region."""
    recorded: list[tuple[TransferKind | str, int]] = []

    async def capture(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        """Capture transfer kind and byte count."""
        recorded.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)

    # Case 1: VM & runner in us-east1, workload image pulled from us-west1 -> bills 500.
    attempt_east = _attempt(region="us-east1")
    await record_close(
        cast(AsyncSession, _Session(attempt_east)),
        attempt_east.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "registry_pull_bytes": 600,
            "registry_pull_bytes_by_region": {"us-east1": 100, "us-west1": 500},
            "net_rx_bytes": 600,
            "net_tx_bytes": 0,
        },
        vm_transfer=VmTransferContext(
            cas_region="us-east1", registry_region="us-east1", external_ip=False
        ),
    )
    # Only us-west1 (500) is inter-region AR; all 600 AR rx bytes are excluded from NAT.
    assert recorded == [(TransferKind.AR_INTER_REGION_US, 500)]

    # Case 2: VM in us-west1, runner in us-east1, image in us-west1 -> 0 inter-region.
    recorded.clear()
    attempt_west = _attempt(region="us-west1")
    await record_close(
        cast(AsyncSession, _Session(attempt_west)),
        attempt_west.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "registry_pull_bytes": 500,
            "registry_pull_bytes_by_region": {"us-west1": 500},
        },
        vm_transfer=VmTransferContext(
            cas_region="us-east1", registry_region="us-east1", external_ip=True
        ),
    )
    assert recorded == []

    # Case 3: VM in us-central1, multi-region `us` (500) + `europe-west1` (200) -> 200;
    # direct `nat_bytes` (60) bills 60 NAT bytes.
    recorded.clear()
    attempt_central = _attempt(region="us-central1")
    await record_close(
        cast(AsyncSession, _Session(attempt_central)),
        attempt_central.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "registry_pull_bytes": 700,
            "registry_pull_bytes_by_region": {"us": 500, "europe-west1": 200},
            "nat_bytes": 60,
            "net_rx_bytes": 750,
            "net_tx_bytes": 10,
        },
        vm_transfer=VmTransferContext(
            cas_region="us-east1", registry_region="us-east1", external_ip=False
        ),
    )
    assert recorded == [
        (TransferKind.AR_INTER_REGION_US, 200),
        (TransferKind.CLOUD_NAT_PROCESSING, 60),
    ]


async def test_cas_bucket_location_override_and_launch_time_external_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CAS location overrides Batch region; launch-time external_ip wins on close."""
    settings = GcpBatchSettings(
        region="us-west1",
        registry_host="us-west1-docker.pkg.dev",
        external_ip=False,
    )
    ctx = vm_transfer_context_from_settings(settings, cas_region="US-EAST1")
    assert ctx == VmTransferContext(
        cas_region="us-east1", registry_region="us-west1", external_ip=False
    )

    recorded: list[tuple[TransferKind | str, int]] = []

    async def capture(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        recorded.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)

    # VM in us-west1 (same as Batch home, different from CAS us-east1) -> bills CAS!
    # Live ctx.external_ip=False, but launch-time external_ip=True -> skips NAT!
    attempt_west = _attempt(region="us-west1")
    await record_close(
        cast(AsyncSession, _Session(attempt_west)),
        attempt_west.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "cas_read_bytes": 500,
            "registry_pull_bytes": 0,
            "registry_pull_bytes_by_region": {},
            "nat_bytes": 500,
            "net_rx_bytes": 1500,
            "net_tx_bytes": 200,
        },
        vm_transfer=ctx,
        external_ip=True,
    )
    assert recorded == [(TransferKind.GCS_INTER_REGION_NA, 500)]

    # VM in us-east1 (same as CAS us-east1) -> 0 CAS; live ctx.external_ip=True,
    # but launch-time external_ip=False -> bills NAT from `nat_bytes`!
    recorded.clear()
    ctx_live_ext = VmTransferContext(
        cas_region="us-east1", registry_region="us-west1", external_ip=True
    )
    attempt_east = _attempt(region="us-east1")
    await record_close(
        cast(AsyncSession, _Session(attempt_east)),
        attempt_east.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "cas_read_bytes": 500,
            "registry_pull_bytes": 0,
            "registry_pull_bytes_by_region": {},
            "nat_bytes": 500,
            "net_rx_bytes": 900,
            "net_tx_bytes": 100,
        },
        vm_transfer=ctx_live_ext,
        external_ip=False,
    )
    assert recorded == [(TransferKind.CLOUD_NAT_PROCESSING, 500)]


async def test_gcs_dual_region_cas_scopes_match_member_regions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All predefined GCS dual-regions (`nam4`, `eur4`, `eur5`, `eur7`, `eur8`,
    `asia1`) exempt member single regions while nonmembers and multi-regions bill."""
    recorded: list[tuple[TransferKind | str, int]] = []

    async def capture(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        recorded.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)

    # Member regions inside all 6 predefined dual-regions -> 0 inter-region CAS.
    for cas_loc, vm_region in (
        ("nam4", "us-central1"),
        ("nam4", "us-east1"),
        ("eur4", "europe-north1"),
        ("eur4", "europe-west4"),
        ("eur5", "europe-west1"),
        ("eur5", "europe-west2"),
        ("eur7", "europe-west2"),
        ("eur7", "europe-west3"),
        ("eur8", "europe-west3"),
        ("eur8", "europe-west6"),
        ("asia1", "asia-northeast1"),
        ("asia1", "asia-northeast2"),
    ):
        attempt = _attempt(region=vm_region)
        await record_close(
            cast(AsyncSession, _Session(attempt)),
            attempt.attempt_key,
            running_at=RUNNING_AT,
            ended_at=ENDED_AT,
            outcome=AttemptOutcome.COMPLETED,
            usage={"cas_read_bytes": 500},
            vm_transfer=VmTransferContext(
                cas_region=cas_loc, registry_region=vm_region, external_ip=True
            ),
        )
    assert recorded == []

    # Nonmember single regions and multi-region GCS buckets -> bill inter-region CAS.
    for cas_loc, vm_region in (
        ("nam4", "us-west1"),
        ("eur5", "europe-west4"),
        ("eur7", "europe-west6"),
        ("eur8", "europe-west2"),
        ("europe", "europe-west2"),
    ):
        attempt_out = _attempt(region=vm_region)
        await record_close(
            cast(AsyncSession, _Session(attempt_out)),
            attempt_out.attempt_key,
            running_at=RUNNING_AT,
            ended_at=ENDED_AT,
            outcome=AttemptOutcome.COMPLETED,
            usage={"cas_read_bytes": 500},
            vm_transfer=VmTransferContext(
                cas_region=cas_loc, registry_region=vm_region, external_ip=True
            ),
        )
    assert recorded == [(TransferKind.GCS_INTER_REGION_NA, 500)] * 5
