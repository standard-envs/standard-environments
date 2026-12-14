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
from ge_worker.metering import (
    VmTransferContext,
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
        """Track nested savepoint calls for transfer isolation tests."""
        self.savepoints += 1
        yield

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
    assert session.savepoints == 1

    assert len(recorded) == 3
    by_kind = {meta.transfer_kind: (meta, n, when) for meta, n, when in recorded}
    assert set(by_kind) == {
        TransferKind.GCS_INTER_REGION_NA,
        TransferKind.AR_INTER_REGION_US,
        TransferKind.CLOUD_NAT_PROCESSING,
    }
    # NAT subtracts PGA rx (50k CAS + 120k AR = 170k) from 240k rx -> 70k + 30k tx.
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
                "net_rx_bytes": 0,
                "net_tx_bytes": 0,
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
    assert session.savepoints == 1


async def test_vm_transfer_error_is_isolated_in_savepoint_and_keeps_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transfer metering failure logs and rolls back only its nested savepoint."""
    attempt = _attempt(region="us-central1")
    session = _Session(attempt)

    async def broken_record(*_args: Any, **_kwargs: Any) -> Any:
        """Simulate a DB error inside `record_transfer_event`."""
        raise RuntimeError("watermark failure")

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", broken_record)
    closed = await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={"cas_read_bytes": 100_000},
        vm_transfer=VmTransferContext(
            cas_region="us-east1", registry_region="us-east1", external_ip=True
        ),
    )
    assert closed is True
    assert session.savepoints == 1
    assert attempt.attempt_id in session.closed
    assert len(session.measurements) == 1


async def test_pga_uploads_are_excluded_from_cloud_nat_processing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same-region 1 GiB PGA upload yields 0 NAT; excess tx above PGA bills NAT."""
    gib = 1024**3
    attempt = _attempt(region="us-east1")
    session = _Session(attempt)
    spy = AsyncMock()
    monkeypatch.setattr("ge_worker.metering.record_transfer_event", spy)

    await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "cas_read_bytes": 100_000,
            "cas_write_bytes": gib,
            "net_rx_bytes": 100_000,
            "net_tx_bytes": gib,
        },
        vm_transfer=VmTransferContext(
            cas_region="us-east1", registry_region="us-east1", external_ip=False
        ),
    )
    spy.assert_not_awaited()

    # Excess tx beyond PGA upload bills only the non-PGA remainder.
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
            "cas_write_bytes": gib,
            "net_rx_bytes": 0,
            "net_tx_bytes": gib + 500_000,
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

    # Case 3: VM in us-central1, multi-region `us` (500) + `europe-west1` (200) -> 200.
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


async def test_incomplete_ar_measurement_skips_nat_rx_but_keeps_nat_tx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Incomplete or unmeasured AR pulls never bill unmeasured rx bytes as NAT."""
    recorded: list[tuple[TransferKind | str, int]] = []

    async def capture(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        recorded.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)
    ctx = VmTransferContext(
        cas_region="us-east1", registry_region="us-east1", external_ip=False
    )

    # Case 1: registry_pull_incomplete=True -> skip nat_rx, bill only nat_tx (30).
    attempt1 = _attempt(region="us-east1")
    await record_close(
        cast(AsyncSession, _Session(attempt1)),
        attempt1.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "cas_read_bytes": 10,
            "registry_pull_bytes": 20,
            "registry_pull_bytes_by_region": {"us-east1": 20},
            "registry_pull_incomplete": True,
            "net_rx_bytes": 100,
            "net_tx_bytes": 30,
        },
        vm_transfer=ctx,
    )
    assert recorded == [(TransferKind.CLOUD_NAT_PROCESSING, 30)]

    # Case 2: AR pulls unmeasured (both None) -> skip nat_rx, 0 NAT when tx == 0.
    recorded.clear()
    attempt2 = _attempt(region="us-east1")
    await record_close(
        cast(AsyncSession, _Session(attempt2)),
        attempt2.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "cas_read_bytes": 10,
            "net_rx_bytes": 100,
            "net_tx_bytes": 0,
        },
        vm_transfer=ctx,
    )
    assert recorded == []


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
            "net_rx_bytes": 1500,
            "net_tx_bytes": 200,
        },
        vm_transfer=ctx,
        external_ip=True,
    )
    assert recorded == [(TransferKind.GCS_INTER_REGION_NA, 500)]

    # VM in us-east1 (same as CAS us-east1) -> 0 CAS; live ctx.external_ip=True,
    # but launch-time external_ip=False -> bills NAT!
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
    """Dual-region CAS buckets (`nam4`, `eur4`, `asia1`) cover member single regions."""
    recorded: list[tuple[TransferKind | str, int]] = []

    async def capture(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        recorded.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)

    # Member regions inside nam4/eur4/asia1 -> 0 inter-region CAS.
    for cas_loc, vm_region in (
        ("nam4", "us-central1"),
        ("nam4", "us-east1"),
        ("eur4", "europe-west4"),
        ("asia1", "asia-northeast1"),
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

    # Outside nam4 (`us-west1`) -> bills inter-region CAS.
    attempt_out = _attempt(region="us-west1")
    await record_close(
        cast(AsyncSession, _Session(attempt_out)),
        attempt_out.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={"cas_read_bytes": 500},
        vm_transfer=VmTransferContext(
            cas_region="nam4", registry_region="us-west1", external_ip=True
        ),
    )
    assert recorded == [(TransferKind.GCS_INTER_REGION_NA, 500)]
