"""Unit tests for Batch VM inter-region/NAT transfer metering on `record_close`."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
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
from ge_core.config import GcpBatchSettings, StorageSettings
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.pricing import TransferKind
from ge_core.metering.usage import UsageSource
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import SystemErrorKind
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

    def scalar_one_or_none(self) -> Any:
        """Return single scalar value or None."""
        return next(iter(self._items), None)


@dataclass
class _Session:
    """Mock `AsyncSession` capturing closes, measurements, and transfer legs."""

    attempt: ComputeUsageAttempt
    closed: dict[UUID, tuple[Payer, datetime]] = field(default_factory=dict)
    measured_ids: set[UUID] = field(default_factory=set)
    measurements: list[dict[str, Any]] = field(default_factory=list)
    transfer_legs: list[tuple[TransferKind | str, int]] = field(default_factory=list)
    savepoints: int = 0

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        """Track nested savepoints and roll back all fake writes on error."""
        self.savepoints += 1
        saved_closed = dict(self.closed)
        saved_measured_ids = set(self.measured_ids)
        saved_measurements = list(self.measurements)
        saved_transfer_legs = list(self.transfer_legs)
        try:
            yield
        except BaseException:
            self.closed = saved_closed
            self.measured_ids = saved_measured_ids
            self.measurements = saved_measurements
            self.transfer_legs = saved_transfer_legs
            raise

    async def commit(self) -> None:
        """Accept transaction commit from `JobUsageMeter._ended`."""

    async def get(self, _model: Any, _pk: Any) -> Any:
        """Return no job row for measurement identity lookup."""
        return None

    async def scalar(self, stmt: Any) -> Any:
        """Serve attempt lookup, close insert, and measurement insert idempotency."""
        compiled = stmt.compile(dialect=PG)
        sql, bound = str(compiled), dict(compiled.params)
        if "FROM compute_usage_attempts" in sql:
            return self.attempt
        if sql.startswith("INSERT INTO compute_usage_closes"):
            if bound["attempt_id"] in self.closed:
                return None
            self.closed[bound["attempt_id"]] = (bound["payer"], bound["ended_at"])
            return bound["attempt_id"]
        raise AssertionError(sql)

    async def scalars(self, stmt: Any, params: Any = None, **_: Any) -> _Rows:
        """Return open attempts, empty closed-month list, or fake estimate IDs."""
        if isinstance(params, list):
            return _Rows([uuid4() for _ in params])
        sql = str(stmt.compile(dialect=PG))
        if (
            "FROM compute_usage_attempts" in sql
            and self.attempt.attempt_id not in self.closed
        ):
            return _Rows([self.attempt])
        return _Rows([])

    async def execute(self, stmt: Any, *_args: Any, **_kw: Any) -> Any:
        """Serve org, measurement insert, and existing close lookups."""
        compiled = stmt.compile(dialect=PG)
        sql, bound = str(compiled), dict(compiled.params)
        if "FROM organizations" in sql:
            return _Rows([])
        if sql.startswith("INSERT INTO compute_usage_measurements"):
            if bound["attempt_id"] in self.measured_ids:
                return _Rows([])
            self.measured_ids.add(bound["attempt_id"])
            self.measurements.append(bound)
            return _Rows([bound["attempt_id"]])
        if "FROM compute_usage_closes" in sql:
            aid = next(iter(bound.values()))
            row = self.closed.get(aid)
            return _Rows([row] if row is not None else [])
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


def test_vm_transfer_context_from_settings_parses_regions() -> None:
    """Derive CAS and registry home regions from `GcpBatchSettings`."""
    settings = GcpBatchSettings(
        region="us-east1",
        registry_host="us-west1-docker.pkg.dev",
    )
    assert vm_transfer_context_from_settings(settings) == VmTransferContext(
        cas_region="us-east1",
        registry_region="us-west1",
    )
    fallback = GcpBatchSettings(
        region="us-east4",
        runner_image="us-central1-docker.pkg.dev/p/ge/runner:main",
    )
    assert vm_transfer_context_from_settings(fallback) == VmTransferContext(
        cas_region="us-east4",
        registry_region="us-central1",
    )


async def test_record_close_persists_bytes_and_emits_inter_region_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Winning user close records all 4 byte cols and 2 inter-region transfer legs."""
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
    ctx = VmTransferContext(cas_region="us-east1", registry_region="us-east1")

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

    assert len(recorded) == 2
    by_kind = {meta.transfer_kind: (meta, n, when) for meta, n, when in recorded}
    assert set(by_kind) == {
        TransferKind.GCS_INTER_REGION_NA,
        TransferKind.AR_INTER_REGION_US,
    }
    for kind, expected_dir, expected_bytes in (
        (TransferKind.GCS_INTER_REGION_NA, "egress", 50_000),
        (TransferKind.AR_INTER_REGION_US, "egress", 120_000),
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
    ("region", "outcome", "usage"),
    [
        pytest.param(
            "us-east1",
            AttemptOutcome.COMPLETED,
            {
                "cas_read_bytes": 100,
                "registry_pull_bytes": 200,
                "net_rx_bytes": 300,
                "net_tx_bytes": 400,
            },
            id="same-region",
        ),
        pytest.param(
            "us-central1",
            AttemptOutcome.PREEMPTED,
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
            {"cas_read_bytes": 100, "registry_pull_bytes": 200},
            id="unknown-region",
        ),
        pytest.param(
            "us-central1",
            AttemptOutcome.COMPLETED,
            {
                "cas_read_bytes": 0,
                "registry_pull_bytes": 0,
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
    usage: dict[str, int],
) -> None:
    """Same-region, platform-paid, unknown-region, or 0-byte skip."""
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
        ),
    )
    spy.assert_not_awaited()


async def test_multi_region_home_scopes_distinguish_gcs_and_ar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GCS multi-region `us` -> `us-central1` bills inter-region CAS (per GCP
    pricing); AR multi-region `us` -> `us-central1` stays 0."""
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
        vm_transfer=VmTransferContext(cas_region="us", registry_region="us"),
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
    fail_second_leg = [True]

    async def flaky_record(
        s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        if fail_second_leg[0] and meta.transfer_kind is TransferKind.AR_INTER_REGION_US:
            fail_second_leg[0] = False
            raise RuntimeError("transient watermark lock timeout")
        cast(_Session, s).transfer_legs.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", flaky_record)
    usage = {
        "cas_read_bytes": 100_000,
        "registry_pull_bytes": 200_000,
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
                }
            }
        }

    ctx = VmTransferContext(cas_region="us-east1", registry_region="us-east1")

    # First pass fails on 2nd transfer leg: savepoint rolls back both close and
    # the 1st transfer leg, leaving transfer_legs empty and usage_close_pending True.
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
    assert session.transfer_legs == []
    assert job.usage_close_pending is True

    # Sweep retry (without clearing transfer_legs) writes close + both legs once.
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
    assert session.transfer_legs == [
        (TransferKind.GCS_INTER_REGION_NA, 100_000),
        (TransferKind.AR_INTER_REGION_US, 200_000),
    ]


async def test_late_usage_after_final_close_emits_transfers_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late readable phase report arriving after a `usage=None` final close
    inserts the measurement and emits VM transfer events exactly once."""
    attempt = _attempt(region="us-central1")
    session = _Session(attempt)
    recorded: list[tuple[TransferKind | str, int, datetime | None]] = []

    async def capture(
        _s: AsyncSession,
        meta: TransferMeta,
        n: int,
        *,
        occurred_at: datetime | None = None,
    ) -> RecordedTransfer:
        recorded.append((meta.transfer_kind, n, occurred_at))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)
    ctx = VmTransferContext(cas_region="us-east1", registry_region="us-east1")

    # 1. Final close with unreadable report (`usage=None`) closes the attempt.
    await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage=None,
        vm_transfer=ctx,
    )
    assert attempt.attempt_id in session.closed
    assert recorded == []

    # 2. Late usage arrives on conflict path with a platform-paid outcome/reason ->
    # inserts measurement + emits transfers using the committed close's payer (USER)
    # and ended_at (NOT the retry's PLATFORM payer or timestamp).
    late_usage = {"cas_read_bytes": 100_000, "registry_pull_bytes": 200_000}
    await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT + timedelta(minutes=5),
        outcome=AttemptOutcome.FAILED,
        failure_reason=SystemErrorKind.PLATFORM_FAILURE.value,
        usage=late_usage,
        vm_transfer=ctx,
    )
    assert recorded == [
        (TransferKind.GCS_INTER_REGION_NA, 100_000, ENDED_AT),
        (TransferKind.AR_INTER_REGION_US, 200_000, ENDED_AT),
    ]

    # 3. Duplicate close after measurement exists emits 0 additional events.
    await record_close(
        cast(AsyncSession, session),
        attempt.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT + timedelta(minutes=10),
        outcome=AttemptOutcome.FAILED,
        failure_reason=SystemErrorKind.PLATFORM_FAILURE.value,
        usage=late_usage,
        vm_transfer=ctx,
    )
    assert len(recorded) == 2


async def test_raw_nic_counters_persist_as_telemetry_without_emitting_nat_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw `/proc/net/dev` bytes are persisted as telemetry only and never billed."""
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
            "cas_read_bytes": 0,
            "registry_pull_bytes": 0,
            "net_rx_bytes": gib,
            "net_tx_bytes": 50_000_000,
        },
        vm_transfer=VmTransferContext(
            cas_region="us-east1", registry_region="us-east1"
        ),
    )
    spy.assert_not_awaited()
    assert session.measurements[0]["net_rx_bytes"] == gib
    assert session.measurements[0]["net_tx_bytes"] == 50_000_000


async def test_per_region_ar_classification(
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
            cas_region="us-east1", registry_region="us-east1"
        ),
    )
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
            cas_region="us-east1", registry_region="us-east1"
        ),
    )
    assert recorded == []

    # Case 3: VM in us-central1, multi-region `us` (500) + `europe-west1` (200) ->
    # `us` is exempt; `europe-west1` emits `AR_INTER_CONTINENTAL` (200).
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
            cas_region="us-east1", registry_region="us-east1"
        ),
    )
    assert recorded == [(TransferKind.AR_INTER_CONTINENTAL, 200)]

    # Case 4: Mixed US (`us-west1`) + European (`europe-west1`) pulls to a `us-east1`
    # VM preserve distinct pricing classes, source regions, and event keys.
    detailed: list[tuple[TransferKind | str, str | None, str | None, int]] = []

    async def capture_detailed(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        detailed.append((meta.transfer_kind, meta.region, meta.event_key, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture_detailed)
    gib = 1024**3
    attempt_mixed = _attempt(region="us-east1")
    await record_close(
        cast(AsyncSession, _Session(attempt_mixed)),
        attempt_mixed.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "registry_pull_bytes": 2 * gib,
            "registry_pull_bytes_by_region": {
                "us-west1": gib,
                "europe-west1": gib,
            },
        },
        vm_transfer=VmTransferContext(
            cas_region="us-east1", registry_region="us-east1"
        ),
    )
    assert detailed == [
        (
            TransferKind.AR_INTER_REGION_US,
            "us-east1",
            f"vm:{attempt_mixed.attempt_id}:ar_inter_region_us",
            gib,
        ),
        (
            TransferKind.AR_INTER_CONTINENTAL,
            "europe-west1",
            f"vm:{attempt_mixed.attempt_id}:ar_inter_continental:europe-west1",
            gib,
        ),
    ]

    # Case 5: Same-continent non-US inter-region routes map to EU / ASIA / NA kinds.
    detailed.clear()
    attempt_eu = _attempt(region="europe-west4")
    await record_close(
        cast(AsyncSession, _Session(attempt_eu)),
        attempt_eu.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "registry_pull_bytes": 300,
            "registry_pull_bytes_by_region": {"europe-west1": 300},
        },
        vm_transfer=VmTransferContext(
            cas_region="europe-west4", registry_region="europe-west4"
        ),
    )
    assert detailed == [
        (
            TransferKind.AR_INTER_REGION_EU,
            "europe-west1",
            f"vm:{attempt_eu.attempt_id}:ar_inter_region_eu:europe-west1",
            300,
        )
    ]


async def test_cas_bucket_location_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CAS bucket location overrides Batch region for inter-region CAS."""
    settings = GcpBatchSettings(
        region="us-west1",
        registry_host="us-west1-docker.pkg.dev",
    )
    ctx = vm_transfer_context_from_settings(settings, cas_region="US-EAST1")
    assert ctx == VmTransferContext(cas_region="us-east1", registry_region="us-west1")

    recorded: list[tuple[TransferKind | str, int]] = []

    async def capture(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        recorded.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)

    # VM in us-west1 (same as Batch home, different from CAS us-east1) -> bills CAS!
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
    )
    assert recorded == [(TransferKind.GCS_INTER_REGION_NA, 500)]

    # VM in us-east1 (same as CAS us-east1) -> 0 CAS.
    recorded.clear()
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
        vm_transfer=ctx,
    )
    assert recorded == []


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
                cas_region=cas_loc, registry_region=vm_region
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
                cas_region=cas_loc, registry_region=vm_region
            ),
        )
    assert recorded == [
        (TransferKind.GCS_INTER_REGION_NA, 500),
        (TransferKind.GCS_INTER_REGION_EU, 500),
        (TransferKind.GCS_INTER_REGION_EU, 500),
        (TransferKind.GCS_INTER_REGION_EU, 500),
        (TransferKind.GCS_INTER_REGION_EU, 500),
    ]

    # Source/destination CAS pricing classes: NA->NA, EU->EU, Asia->Asia, and
    # cross-continent (asia-east1 -> us-east1) preserve distinct kinds & regions.
    cas_detailed: list[tuple[TransferKind | str, str | None, str | None, int]] = []

    async def capture_cas_detailed(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        cas_detailed.append((meta.transfer_kind, meta.region, meta.event_key, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr(
        "ge_worker.metering.record_transfer_event", capture_cas_detailed
    )
    for cas_src, vm_dst, want_kind, want_region in (
        ("us-west1", "us-east1", TransferKind.GCS_INTER_REGION_NA, "us-east1"),
        (
            "europe-west1",
            "europe-west4",
            TransferKind.GCS_INTER_REGION_EU,
            "europe-west1",
        ),
        (
            "eu",
            "europe-west4",
            TransferKind.GCS_INTER_REGION_EU,
            "eu",
        ),
        (
            "eu",
            "us-east1",
            TransferKind.GCS_INTER_NA_EU,
            "eu",
        ),
        (
            "asia-east1",
            "asia-northeast1",
            TransferKind.GCS_INTER_REGION_ASIA,
            "asia-east1",
        ),
        (
            "asia-east1",
            "us-east1",
            TransferKind.GCS_INTER_NA_ASIA,
            "asia-east1",
        ),
        (
            "asia-southeast2",
            "us-east1",
            TransferKind.GCS_INTER_NA_ID,
            "asia-southeast2",
        ),
        (
            "australia-southeast1",
            "us-east1",
            TransferKind.GCS_INTER_NA_OCEANIA,
            "australia-southeast1",
        ),
        (
            "southamerica-east1",
            "southamerica-west1",
            TransferKind.GCS_INTER_REGION_LATAM,
            "southamerica-east1",
        ),
    ):
        cas_detailed.clear()
        att = _attempt(region=vm_dst)
        await record_close(
            cast(AsyncSession, _Session(att)),
            att.attempt_key,
            running_at=RUNNING_AT,
            ended_at=ENDED_AT,
            outcome=AttemptOutcome.COMPLETED,
            usage={"cas_read_bytes": 500},
            vm_transfer=VmTransferContext(cas_region=cas_src, registry_region=vm_dst),
        )
        want_key = (
            f"vm:{att.attempt_id}:{want_kind.value}"
            if want_kind is TransferKind.GCS_INTER_REGION_NA
            else f"vm:{att.attempt_id}:{want_kind.value}:{cas_src}"
        )
        assert cas_detailed == [(want_kind, want_region, want_key, 500)]
    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)

    # GCS multi-region `EU` preserves unknown-placement withholding when
    # `placement_known=False`, while AR keeps `europe` (not `eu`) and gives
    # Oceania/Africa/Middle East their own distinct AR pricing classes.
    from ge_worker.metering import (
        GCS_MULTI_REGIONS,
        _ar_transfer_kind,
        _same_region_scope,
    )

    assert "eu" in GCS_MULTI_REGIONS
    assert _same_region_scope("europe-west4", "europe") is True
    assert _same_region_scope("europe-west4", "eu") is False
    # AR multi-region `us` covers all North American regions (including Canada/Mexico),
    # while cross-continent pulls stay billed.
    assert _same_region_scope("northamerica-northeast1", "us") is True
    assert _same_region_scope("northamerica-northeast2", "us") is True
    assert _same_region_scope("northamerica-south1", "us") is True
    assert _same_region_scope("europe-west1", "us") is False
    assert _same_region_scope("australia-southeast1", "asia") is False
    assert (
        _ar_transfer_kind("europe-west1", "europe-west4")
        is TransferKind.AR_INTER_REGION_EU
    )
    assert _ar_transfer_kind("eu", "europe-west4") is TransferKind.AR_INTER_CONTINENTAL
    assert (
        _ar_transfer_kind("australia-southeast1", "us-east1")
        is TransferKind.AR_INTER_CONTINENTAL_OCEANIA
    )
    assert (
        _ar_transfer_kind("australia-southeast1", "australia-southeast2")
        is TransferKind.AR_INTER_CONTINENTAL_OCEANIA
    )
    assert (
        _ar_transfer_kind("africa-south1", "us-east1")
        is TransferKind.AR_INTER_CONTINENTAL_AFRICA
    )
    assert (
        _ar_transfer_kind("me-west1", "us-east1")
        is TransferKind.AR_INTER_CONTINENTAL_ME
    )
    assert (
        _ar_transfer_kind("me-west1", "me-central1") is TransferKind.AR_INTER_REGION_ME
    )
    assert (
        _ar_transfer_kind("europe-west1", "us-east1")
        is TransferKind.AR_INTER_CONTINENTAL
    )

    # Configurable US dual-region (`location="us"` + `data_locations`): member
    # regions (`us-central1` + `us-east4`) are exempt; nonmembers and plain `us`
    # multi-region remain chargeable.
    recorded.clear()
    cfg_ctx = vm_transfer_context_from_settings(
        GcpBatchSettings(region="us-east1"),
        cas_region="US",
        cas_data_locations=["US-CENTRAL1", "US-EAST4"],
    )
    assert cfg_ctx.cas_data_locations == frozenset({"us-central1", "us-east4"})
    for vm_region in ("us-central1", "us-east4"):
        attempt_cfg = _attempt(region=vm_region)
        await record_close(
            cast(AsyncSession, _Session(attempt_cfg)),
            attempt_cfg.attempt_key,
            running_at=RUNNING_AT,
            ended_at=ENDED_AT,
            outcome=AttemptOutcome.COMPLETED,
            usage={"cas_read_bytes": 500},
            vm_transfer=cfg_ctx,
        )
    assert recorded == []

    for cas_ctx, vm_region in (
        (cfg_ctx, "us-west1"),
        (
            VmTransferContext(cas_region="us", registry_region="us-central1"),
            "us-central1",
        ),
    ):
        attempt_bill = _attempt(region=vm_region)
        await record_close(
            cast(AsyncSession, _Session(attempt_bill)),
            attempt_bill.attempt_key,
            running_at=RUNNING_AT,
            ended_at=ENDED_AT,
            outcome=AttemptOutcome.COMPLETED,
            usage={"cas_read_bytes": 500},
            vm_transfer=cas_ctx,
        )
    assert recorded == [(TransferKind.GCS_INTER_REGION_NA, 500)] * 2

    # Unknown GCS placement (failed bucket.reload on multi-region/unset settings
    # without explicit `data_locations`) must NOT bill potentially exempt
    # dual-region member reads as inter-region CAS transfer; explicit
    # `StorageSettings.data_locations` or single-region settings stay billable.
    from types import SimpleNamespace

    from ge_worker.service import JobService

    def _ctx_for(
        storage_cfg: StorageSettings,
        *,
        location: str | None = None,
        data_locations: frozenset[str] = frozenset(),
        placement_known: bool = False,
    ) -> VmTransferContext:
        fake_svc = SimpleNamespace(
            _services=SimpleNamespace(
                settings=SimpleNamespace(
                    storage=storage_cfg,
                    gcpbatch=GcpBatchSettings(region="us-east1"),
                ),
                storage=SimpleNamespace(
                    location=location,
                    data_locations=data_locations,
                    placement_known=placement_known,
                ),
            )
        )
        ctx = JobService._vm_transfer_context(cast(JobService, fake_svc))
        assert ctx is not None
        return ctx

    unknown_us = _ctx_for(StorageSettings(region="US"), placement_known=False)
    assert unknown_us.cas_placement_known is False
    unknown_eu = _ctx_for(StorageSettings(region="EU"), placement_known=False)
    assert unknown_eu.cas_placement_known is False
    recorded.clear()
    attempt_unknown = _attempt(region="us-east4")
    await record_close(
        cast(AsyncSession, _Session(attempt_unknown)),
        attempt_unknown.attempt_key,
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        outcome=AttemptOutcome.COMPLETED,
        usage={"cas_read_bytes": 500, "registry_pull_bytes": 700},
        vm_transfer=unknown_us,
    )
    # CAS skipped because placement unknown; AR inter-region still billed.
    assert recorded == [(TransferKind.AR_INTER_REGION_US, 700)]

    explicit_dual = _ctx_for(
        StorageSettings(region="US", data_locations=["US-CENTRAL1", "US-EAST4"]),
        placement_known=False,
    )
    assert explicit_dual.cas_placement_known is True
    assert explicit_dual.cas_data_locations == frozenset({"us-central1", "us-east4"})

    explicit_single = _ctx_for(
        StorageSettings(region="us-east1"), placement_known=False
    )
    assert explicit_single.cas_placement_known is True


async def test_launch_time_cas_placement_overrides_live_settings_on_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persisted launch-time CAS placement on `PhaseRecord`/`PhaseEnding` overrides
    live worker settings after a CAS bucket cutover, while legacy handles fall back."""
    from types import SimpleNamespace

    from ge_core.adapters.gcp_batch_runner import _ending
    from ge_core.gcp_batch.handle import PhaseRecord
    from ge_core.gcp_batch.usage import PhaseUsage
    from ge_worker.metering import JobUsageMeter

    recorded: list[tuple[TransferKind | str, int]] = []

    async def capture(
        _s: AsyncSession, meta: TransferMeta, n: int, **_kw: Any
    ) -> RecordedTransfer:
        recorded.append((meta.transfer_kind, n))
        return RecordedTransfer(uuid4(), Decimal(1), Decimal(2), 0)

    monkeypatch.setattr("ge_worker.metering.record_transfer_event", capture)

    # 1. PhaseRecord -> _ending -> JobUsageMeter._ended uses launch-time cas_region
    # (`us-central1`, same as VM) even though worker's live ctx moved to `us-east1`.
    attempt_live = _attempt(region="us-central1")
    session_live = _Session(attempt_live)

    @asynccontextmanager
    async def _sm() -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, session_live)

    live_ctx = VmTransferContext(cas_region="us-east1", registry_region="us-central1")
    meter = JobUsageMeter(cast(Any, _sm), vm_transfer=live_ctx)
    assert meter.vm_transfer == live_ctx
    phase_rec = PhaseRecord(
        job_name=f"projects/p/locations/us-central1/jobs/{attempt_live.attempt_key}",
        running_at=RUNNING_AT,
        ended_at=ENDED_AT,
        usage=PhaseUsage(cas_read_bytes=100_000, registry_pull_bytes=0),
        cas_region="us-central1",
        cas_data_locations=[],
        cas_placement_known=True,
    )
    ending = _ending(phase_rec, ENDED_AT, completed=True)
    assert ending.cas_region == "us-central1"
    await meter.ended(ending)
    assert attempt_live.attempt_id in session_live.closed
    assert recorded == []

    # 2. `close_job_attempts` reads persisted launch-time configurable dual-region
    # placement from the phase report so a late close after bucket cutover still
    # exempts `us-central1` reads; legacy handle without cas_* fields uses live ctx.
    attempt_late = _attempt(region="us-central1")
    session_late = _Session(attempt_late)
    job_late = SimpleNamespace(
        job_id=UUID(attempt_late.subject_id),
        failure_reason=None,
        usage_close_pending=True,
    )

    late_job_name = f"projects/p/locations/us-central1/jobs/{attempt_late.attempt_key}"

    async def _report_with_placement() -> Mapping[str, Any]:
        return {
            "phases": {
                "agent": {
                    "job_name": late_job_name,
                    "state": "SUCCEEDED",
                    "running_at": RUNNING_AT.isoformat(),
                    "ended_at": ENDED_AT.isoformat(),
                    "usage": {"cas_read_bytes": 250_000},
                    "cas_region": "us",
                    "cas_data_locations": ["us-central1", "us-east4"],
                    "cas_placement_known": True,
                }
            }
        }

    await close_job_attempts(
        cast(AsyncSession, session_late),
        cast(Any, job_late),
        RunStatus.SUCCEEDED,
        _report_with_placement,
        ENDED_AT,
        vm_transfer=live_ctx,
    )
    assert attempt_late.attempt_id in session_late.closed
    assert recorded == []

    # Legacy handle without cas_* falls back to live ctx (us-east1 != us-central1).
    attempt_legacy = _attempt(region="us-central1")
    session_legacy = _Session(attempt_legacy)
    job_legacy = SimpleNamespace(
        job_id=UUID(attempt_legacy.subject_id),
        failure_reason=None,
        usage_close_pending=True,
    )
    legacy_job_name = (
        f"projects/p/locations/us-central1/jobs/{attempt_legacy.attempt_key}"
    )

    async def _legacy_report() -> Mapping[str, Any]:
        return {
            "phases": {
                "agent": {
                    "job_name": legacy_job_name,
                    "state": "SUCCEEDED",
                    "running_at": RUNNING_AT.isoformat(),
                    "ended_at": ENDED_AT.isoformat(),
                    "usage": {"cas_read_bytes": 250_000},
                }
            }
        }

    await close_job_attempts(
        cast(AsyncSession, session_legacy),
        cast(Any, job_legacy),
        RunStatus.SUCCEEDED,
        _legacy_report,
        ENDED_AT,
        vm_transfer=live_ctx,
    )
    assert recorded == [(TransferKind.GCS_INTER_REGION_NA, 250_000)]
