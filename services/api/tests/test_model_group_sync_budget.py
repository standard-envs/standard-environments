"""Model setup page grants follow the parent benchmark's and the dataset audience's
read policies, and a marked page on a screen asks its owner's rebuild."""

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from dataset_reads_api_support import _publication
from sqlalchemy.exc import IntegrityError

from ge_api.db.background import drain_beside
from ge_api.db.tables import (
    AnalyzeDatasetModelStats,
    AnalyzeModelStats,
    CustomBenchmark,
    LeaderboardModelSettings,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.schemas import BenchmarkLeaderboardPage
from ge_api.services import analyze_rebuild
from ge_api.services.analyze_parts import mark_boards
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.sync_reads import ModelPageSelection, readable_pages
from ge_core.ports.identity import Capability, Principal, Role

OWNER = "dev-contributor"
READER = "dev-reviewer"


def _record_starts(monkeypatch) -> list[tuple[str, UUID]]:
    """The (kind, owner) of each rebuild start the process makes, kept instead of sent
    to Temporal."""
    starts: list[tuple[str, UUID]] = []

    async def start(kind, owner_id, _run_finished) -> None:
        """Keep the start."""
        starts.append((kind, owner_id))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    return starts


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


async def _stored(session, row):
    """A built stored row for the setup that covers nothing, so only its parent's and
    audience's rules decide who may read it."""
    owner_id = row.custom_benchmark_id or row.dataset_id
    # An empty page as `store_model_setup` serializes it, so the fixture is a real row.
    page = BenchmarkLeaderboardPage(
        items=[],
        total=0,
        limit=50,
        offset=0,
        benchmark_id=owner_id,
        revision=f"sha256:{'0' * 64}",
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
    )
    common = {
        "settings_id": row.id,
        "trial_ids": [],
        "run_group_ids": [],
        "page": json.loads(page.model_dump_json()),
        "page_id": uuid4(),
        "task_ids": [],
        "named_run_group_ids": [],
        "page_trial_ids": [],
    }
    stored = (
        AnalyzeModelStats(benchmark_id=row.custom_benchmark_id, **common)
        if row.custom_benchmark_id is not None
        else AnalyzeDatasetModelStats(dataset_id=row.dataset_id, **common)
    )
    session.add(stored)
    await session.flush()
    return stored


def _selection(row):
    """The page selection a Model groups table sends for this setup."""
    owner = "benchmark" if row.custom_benchmark_id is not None else "dataset"
    return ModelPageSelection(settings_id=row.id, owner=owner)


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
    stored = {name: await _stored(session, row) for name, row in rows.items()}
    # A setup marked for its owner's rebuild has its board marked too.
    await mark_boards(
        session, [stored[name].board_id for name, row in rows.items() if row.dirty]
    )
    starts = _record_starts(monkeypatch)
    # A read that asked would record its owner here, which no start shows uncommitted.
    session.sync_session.info.pop(REBUILD_KEY, None)
    selections = [_selection(row) for row in rows.values()]
    selections.append(ModelPageSelection(settings_id=uuid4(), owner="benchmark"))
    # The owner kind a page names must be the one storing it.
    selections.append(
        ModelPageSelection(settings_id=rows["public"].id, owner="benchmark")
    )
    allowed = await readable_pages(session, principal, selections)
    assert allowed == [
        {**_selection(rows[name]).key(), "page_id": str(stored[name].page_id)}
        for name in rows
        if name in expected
    ]
    # Zero's access check of a marked page asks for no rebuild: its write did.
    await drain_beside()
    assert (starts, REBUILD_KEY in session.sync_session.info) == ([], False)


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
    stored = await _stored(session, row)
    selection = _selection(row)
    page = [{**selection.key(), "page_id": str(stored.page_id)}]
    principal = Principal(user_id=READER, role=Role.CONTRIBUTOR)
    assert await readable_pages(session, principal, [selection]) == page
    await session.delete(grant)
    await session.flush()
    assert await readable_pages(session, principal, [selection]) == []
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    assert await readable_pages(session, owner, [selection]) == page
    await session.delete(benchmark)
    await session.flush()
    assert await readable_pages(session, owner, [selection]) == []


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
