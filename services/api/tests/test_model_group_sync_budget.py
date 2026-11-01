"""Model setup sync batches the existing parent policy within a fixed SQL budget."""

from datetime import UTC, datetime
from time import perf_counter
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from test_dataset_reads_api import _publication

from ge_api.db.tables import CustomBenchmark, LeaderboardModelSettings
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import sync_reads
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.sync_reads import SyncResource, readable_resources
from ge_api.testing import statement_log
from ge_core.ports.identity import Capability, Principal, Role

OWNER = "dev-contributor"
READER = "dev-reviewer"


def _ignore_rebuilds(_owners) -> None:
    """Keep sync authorization checks independent of workflow startup."""


def _benchmark(**changes):
    """An empty benchmark with the same required fields as an application write."""
    return CustomBenchmark(
        owner_id=OWNER,
        name=f"sync-model-{uuid4()}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        **changes,
    )


def _settings(**changes):
    """An empty independent setup in the representation saved by the editor."""
    return LeaderboardModelSettings(
        created_by=OWNER,
        definition={"task_ids": [], "task_families": {}},
        **changes,
    )


async def test_one_hundred_model_sync_resources_use_two_queries(
    session, users, monkeypatch
):
    """A maximum-size permission request has a fixed SQL count."""
    benchmarks = [_benchmark() for _ in range(100)]
    session.add_all(benchmarks)
    await session.flush()
    rows = [
        _settings(custom_benchmark_id=b.benchmark_id, kind="benchmark", dirty=False)
        for b in benchmarks
    ]
    session.add_all(rows)
    await session.flush()
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    resources = [SyncResource(kind="model_group_settings", id=row.id) for row in rows]
    monkeypatch.setattr(sync_reads, "start_rebuilds", _ignore_rebuilds)
    counts, timings = [], []
    for _ in range(5):
        with statement_log(session) as statements:
            started = perf_counter()
            allowed = await sync_reads._model_settings_loader(
                session, principal, {resource.id for resource in resources}
            )
            timings.append(round((perf_counter() - started) * 1000, 3))
        assert allowed == {"model_group_settings": {row.id for row in rows}}
        assert all(
            statement.lstrip().upper().startswith("SELECT") for statement in statements
        )
        counts.append(len(statements))
    print(f"model-sync resources=100 queries={counts} milliseconds={timings}")
    assert counts == [2] * 5


@pytest.mark.parametrize(
    ("user_id", "role", "capabilities", "readable_benchmarks"),
    [
        (OWNER, Role.CONTRIBUTOR, frozenset(), {"own", "shared", "archived"}),
        (READER, Role.CONTRIBUTOR, frozenset(), {"shared", "archived"}),
        ("dev-lab", Role.LAB, frozenset(), set()),
        ("dev-dev", Role.DEV, frozenset(), {"own", "shared", "archived", "foreign"}),
        (
            "dev-admin",
            Role.ADMIN,
            frozenset(),
            {"own", "shared", "archived", "foreign"},
        ),
        ("dev-lab", Role.CONTRIBUTOR, frozenset(Capability), set()),
    ],
)
async def test_sync_model_grants_match_parent_and_dataset_policies(
    session, users, monkeypatch, user_id, role, capabilities, readable_benchmarks
):
    """Sharing, operators and retained parents preserve existing read decisions."""
    now = datetime.now(UTC)
    benchmarks = {
        "own": _benchmark(),
        "shared": _benchmark(),
        "archived": _benchmark(archived_at=now),
        "deleting": _benchmark(deletion_started_at=now),
        "foreign": _benchmark(),
    }
    benchmarks["foreign"].owner_id = "dev-admin"
    session.add_all(benchmarks.values())
    await session.flush()
    session.add_all(
        CustomBenchmarkShare(
            benchmark_id=benchmarks[name].benchmark_id,
            user_id=READER,
            can_edit=False,
            granted_by=OWNER,
        )
        for name in ("shared", "archived", "deleting")
    )
    rows = {
        name: _settings(
            custom_benchmark_id=b.benchmark_id, kind="benchmark", dirty=True
        )
        for name, b in benchmarks.items()
    }
    rows["shared"].created_by = None
    session.add_all(rows.values())
    dataset = await _publication(
        session, name="sync-model-pool", seed="sm", task_count=0
    )
    rows["public"] = _settings(dataset_id=dataset, kind="public", dirty=True)
    rows["public"].created_by = None
    rows["personal"] = _settings(dataset_id=dataset, kind="custom", dirty=True)
    rows["reader_personal"] = _settings(dataset_id=dataset, kind="custom", dirty=False)
    rows["reader_personal"].created_by = READER
    session.add_all([rows["public"], rows["personal"], rows["reader_personal"]])
    await session.flush()
    principal = Principal(user_id=user_id, role=role, capabilities=capabilities)
    expected = set(readable_benchmarks) | {"public"}
    if user_id in (OWNER, READER):
        expected.add("personal" if user_id == OWNER else "reader_personal")
    # Parent parity uses the original REST loader, including its archived read rule.
    for name, benchmark in benchmarks.items():
        try:
            parent = await load_owned(
                session, principal, benchmark.benchmark_id, edit=False
            )
        except CustomBenchmarkNotFound:
            assert name not in readable_benchmarks
        else:
            assert (parent.deletion_started_at is None) == (name in readable_benchmarks)
    rebuilding: set[tuple[str, UUID]] = set()
    monkeypatch.setattr(sync_reads, "start_rebuilds", rebuilding.update)
    resources = [
        SyncResource(kind="model_group_settings", id=row.id) for row in rows.values()
    ]
    resources.append(SyncResource(kind="model_group_settings", id=uuid4()))
    with statement_log(session) as statements:
        allowed = await sync_reads._model_settings_loader(
            session, principal, {resource.id for resource in resources}
        )
    assert allowed == {"model_group_settings": {rows[name].id for name in expected}}
    assert len(statements) <= 2
    assert rebuilding == {
        ("benchmark", benchmarks[name].benchmark_id) for name in readable_benchmarks
    } | {("dataset", dataset)}


async def test_sync_model_grants_recheck_share_and_parent_removal(
    session, users, monkeypatch
):
    """Revocation and cascading parent removal affect the next sync authorization."""
    benchmark = _benchmark()
    session.add(benchmark)
    await session.flush()
    row = _settings(
        custom_benchmark_id=benchmark.benchmark_id, kind="benchmark", dirty=False
    )
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id, user_id=READER, granted_by=OWNER
    )
    session.add_all([row, grant])
    await session.flush()
    resource = SyncResource(kind="model_group_settings", id=row.id)
    principal = Principal(user_id=READER, role=Role.CONTRIBUTOR)
    monkeypatch.setattr(sync_reads, "start_rebuilds", _ignore_rebuilds)
    assert await readable_resources(session, principal, [resource]) == [resource]
    await session.delete(grant)
    await session.flush()
    assert await readable_resources(session, principal, [resource]) == []
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    assert await readable_resources(session, owner, [resource]) == [resource]
    await session.delete(benchmark)
    await session.flush()
    assert await readable_resources(session, owner, [resource]) == []


async def test_personal_dataset_setup_cannot_have_no_creator(session, users):
    """The database rejects nullable personal ownership rather than widening access."""
    dataset = await _publication(
        session, name="sync-personal-pool", seed="sp", task_count=0
    )
    with pytest.raises(IntegrityError, match="custom_creator"):
        async with session.begin_nested():
            row = _settings(dataset_id=dataset, kind="custom")
            row.created_by = None
            session.add(row)
            await session.flush()
