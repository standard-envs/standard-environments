"""Private evidence batches admit all matching creators with bounded SQL work."""

import json
from time import perf_counter
from typing import Any

import pytest
import sqlalchemy as sa
from leaderboard_model_api_support import prepare_personal_model_pages
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board_public import _round
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER
from test_dataset_groups import _own_round
from test_leaderboard_model_membership import _dataset
from test_leaderboard_model_trial_scope import _catalog_trial_insert, _save_audience
from test_leaderboard_versions import _task_version

from ge_api.db.tables import LeaderboardModelSettings, TrialReward, User
from ge_api.services import analyze_rebuild, leaderboard_model_refresh
from ge_api.services import leaderboard_model_groups as groups
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("creator_count", [1, 16])
async def test_committed_many_creator_private_batch_has_constant_admission_queries(
    isolated_engine, monkeypatch, creator_count
):
    """A family transaction marks its private creators, including catalog evidence."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    creators = [OWNER, *(f"batch-creator-{i}" for i in range(creator_count - 1))]
    future_creator = "batch-future-owner"
    people = [ADMIN, STRANGER, future_creator, *creators]
    async with factory() as seed:
        seed.add_all(
            User(user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR)
            for user in people
        )
        await seed.flush()
        dataset, tasks = await _dataset(seed, count=1)
        trials = {}
        for index, user in enumerate(creators):
            if index == 0:
                sa.event.listen(
                    seed.sync_session, "before_flush", _catalog_trial_insert
                )
            trials[user] = (await _own_round(seed, dataset, tasks, user))[0].trial_id
            if index == 0:
                sa.event.remove(
                    seed.sync_session, "before_flush", _catalog_trial_insert
                )
        future = await _task_version(seed, tasks[0], 2)
        trials[future_creator] = (
            await _own_round(seed, dataset, [future], future_creator)
        )[0].trial_id
        public = (await _round(seed, tasks, rewards=(0.75,)))[0][0]
        await seed.commit()
    async with factory() as seed:
        ids = {}
        for user in people:
            context = await _save_audience(seed, dataset, tasks, user)
            ids[user] = context.row.id
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    await prepare_personal_model_pages(factory, dataset, people[1:])
    original = leaderboard_model_refresh._model_changed_settings
    admissions: list[dict[str, Any]] = []

    async def measured(session, kind, owner_id, changes):
        """Count admission SQL inside the family transaction."""
        assert session.in_nested_transaction()
        statements = []

        def counted(_connection, _cursor, statement, _parameters, _context, _many):
            """Retain each executed admission statement without its bind values."""
            statements.append(statement)

        sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", counted)
        started = perf_counter()
        try:
            result = await original(session, kind, owner_id, changes)
        finally:
            sa.event.remove(
                isolated_engine.sync_engine, "before_cursor_execute", counted
            )
        admissions.append(
            {
                "seconds": perf_counter() - started,
                "queries": len(statements),
                "candidates": len(changes.trials),
                "affected": len(result) if result is not None else None,
            }
        )
        return result

    monkeypatch.setattr(leaderboard_model_refresh, "_model_changed_settings", measured)
    samples: list[dict[str, Any]] = []
    for value in (0.2, 0.4, 0.6):
        async with factory() as before:
            snapshots = {
                row.id: (row.updated_at, row.aggregate_page, row.aggregate_fingerprint)
                for row in await before.scalars(sa.select(LeaderboardModelSettings))
            }
        admissions.clear()
        started = perf_counter()
        async with factory() as writer:
            await writer.execute(
                sa.update(TrialReward)
                .where(TrialReward.trial_id.in_(trials.values()))
                .values(value=value)
            )
            committing = perf_counter()
            await writer.commit()
        committed = perf_counter()
        async with factory() as check:
            rows = (await check.scalars(sa.select(LeaderboardModelSettings))).all()
            assert {row.id for row in rows if row.dirty} == {
                ids[user] for user in creators
            }
            assert all(
                (row.updated_at, row.aggregate_page, row.aggregate_fingerprint)
                == snapshots[row.id]
                for row in rows
                if row.id in {ids[ADMIN], ids[STRANGER], ids[future_creator]}
            )
        samples.append(
            {
                "write_s": committing - started,
                "commit_s": committed - committing,
                "write_commit_s": committed - started,
                "admissions": list(admissions),
            }
        )
        await analyze_rebuild.rebuild_all_marked(factory)
        async with factory() as check:
            for user in creators:
                row = await check.get(LeaderboardModelSettings, ids[user])
                assert row is not None
                assert row.dirty
        await prepare_personal_model_pages(factory, dataset, creators)
        async with factory() as check:
            for user in people:
                row = await check.get(LeaderboardModelSettings, ids[user])
                assert row is not None and not row.dirty
                assert row.aggregate_page is not None
                item = row.aggregate_page["items"][0]
                expected = (0.75 + value) / 2 if user in creators[1:] else 0.75
                assert item["mean_score"] == pytest.approx(expected)
                evidence = {entry["trial_id"] for entry in item["evidence"]}
                assert evidence == {str(public)} | (
                    {str(trials[user])} if user in creators[1:] else set()
                )
            owner = groups.ModelGroupOwner(
                dataset, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), kind="custom"
            )
            context = await groups.model_group_context(check, owner)
            metadata = await groups.read_model_settings(check, context)
            assert "catalog-only-model" in {
                identity.model_name for identity in metadata.models
            }
            stranger = groups.ModelGroupOwner(
                dataset,
                Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
                kind="custom",
            )
            metadata = await groups.read_model_settings(
                check, await groups.model_group_context(check, stranger)
            )
            assert "catalog-only-model" not in {
                identity.model_name for identity in metadata.models
            }
        samples[-1]["cache_result_catalog_auth_parity"] = True
    print(
        "CREATOR_BATCH_MEASUREMENTS="
        + json.dumps(
            {
                "creators": creator_count,
                "settings": len(people),
                "families": 1,
                "cache": "warm saved pages/process/DB after seed; no cache flush",
                "samples": samples,
            }
        )
    )
    assert all(
        len(sample["admissions"]) == 1
        and sample["admissions"][0]["queries"] <= 2
        and sample["admissions"][0]["candidates"] == creator_count + 1
        and sample["admissions"][0]["affected"] == creator_count
        for sample in samples
    )
