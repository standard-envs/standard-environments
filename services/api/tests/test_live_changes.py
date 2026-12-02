"""Live changes: triggers name subjects on commit, the hub wakes only their streams,
and a stream hears only the subjects its viewer may read."""

from __future__ import annotations

import asyncio
import importlib.util
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from analyses_api_support import DIGEST, OWNER, STRANGER, _custom_run_group
from analysis_deletion_api_support import _analysis
from dataset_reads_api_support import _member, _publication
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_trial_stream_invalidation import _FakeListenerConnection, _wait_until

import ge_api.services.task_share_invalidation as invalidation_module
from ge_api.analysis_targets import IssueState
from ge_api.db.clock import database_now
from ge_api.db.tables import (
    AnalyzeGroupStats,
    CustomBenchmark,
    EndpointModel,
    ImprovementIssue,
    JobSubmission,
    ModelEndpoint,
    RelaySlot,
    RunGroup,
    RunListRow,
    RunnerContractCheck,
    RunnerPreparationPolicy,
    StoredDatasetRounds,
    User,
    UserCredential,
)
from ge_api.routers import live as live_router
from ge_api.schemas import BenchmarkLeaderboardPage
from ge_api.services import analyze_parts, analyze_stats, live_changes
from ge_api.services.activity import PLUGIN_USE_SOURCES
from ge_api.services.behind_fork_state import BEHIND_FORK_SUBJECT
from ge_api.services.board_keys import PAGE_KEY_SUBJECT
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import LIVE_CHANNEL, LiveWakes, readable_subjects
from ge_api.services.relay_lapses import _next_delay, reconcile_relay_lapses
from ge_api.services.relay_slots import RELAY_LIVE
from ge_api.services.run_group_summaries import store_run_group
from ge_api.services.run_groups import _run_group_reads
from ge_api.services.run_list_rows import RUN_LIST_SUBJECT, store_runs
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.testing import seed_dev_users
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
    ServerKind,
    gateway_alias,
)
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261103_live_changes_notify.py"
)


USER_RUNS_MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261106_live_user_runs.py"
)


DROP_STUDIO_PROGRESS_MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261107_drop_studio_progress.py"
)


def _registry(migration: Path, name: str) -> Any:
    """A migration's table registry, read from the migration itself."""
    spec = importlib.util.spec_from_file_location(migration.stem, migration)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, name)


def _live_tables() -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """The live tables and the columns each one's subjects hear, less columns a later
    migration dropped (it names them, so no test repeats the list)."""
    dropped = {
        n for n, _ in _registry(DROP_STUDIO_PROGRESS_MIGRATION, "PROGRESS_COLUMNS")
    }
    return tuple(
        (table, select, tuple(c for c in columns if c not in dropped))
        for table, select, columns in _registry(MIGRATION, "LIVE_TABLES")
    )


@asynccontextmanager
async def _heard(engine) -> AsyncIterator[asyncio.Queue[str]]:
    """The subjects that committed writes send while this listens, in order."""
    async with engine.connect() as listening:
        raw = (await listening.get_raw_connection()).driver_connection
        heard: asyncio.Queue[str] = asyncio.Queue()

        def hear(_connection, _pid, _channel: str, payload: str) -> None:
            """Keep each subject sent."""
            heard.put_nowait(payload)

        await raw.add_listener(LIVE_CHANNEL, hear)
        yield heard


async def _sent(writer: AsyncSession, heard: asyncio.Queue[str]) -> list[str]:
    """What the writes committed so far sent, up to a marker sent after them."""
    await writer.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, "end")))
    await writer.commit()
    sent: list[str] = []
    while (subject := await asyncio.wait_for(heard.get(), timeout=5)) != "end":
        sent.append(subject)
    return sent


async def test_lane_readiness_notifies_on_committed_check_outcomes(isolated_engine):
    """A pending check is quiet until it yields a different visible outcome."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    deployment, environment = "readiness-test", "gcpbatch"
    subject = f"lane_readiness:{deployment}"
    generation = datetime(2026, 11, 27, tzinfo=UTC)
    async with factory() as writer:
        writer.add(
            RunnerPreparationPolicy(
                deployment=deployment,
                environment=environment,
                preparation_identity="batch-runner-selection",
                request_workflow_id="batch-runner-workflow",
                configured_reference="us-east1-docker.pkg.dev/proj/runners/harbor:check",
                updated_at=generation,
            )
        )
        await writer.commit()
        async with _heard(isolated_engine) as heard:
            check = RunnerContractCheck(
                deployment=deployment,
                environment=environment,
                preparation_identity="batch-runner-selection",
                policy_updated_at=generation,
                probe_id=uuid4(),
            )
            writer.add(check)
            await writer.flush()
            assert await _sent(writer, heard) == []
            key = (deployment, environment)
            update = sa.update(RunnerContractCheck).where(
                RunnerContractCheck.deployment == deployment,
                RunnerContractCheck.environment == environment,
            )
            failed = update.values(
                checked_at=generation, reason="runner_image_behind_contract: old"
            )
            await writer.execute(failed)
            async with factory() as marker:
                assert await _sent(marker, heard) == []
            await writer.rollback()
            assert await _sent(writer, heard) == []

            assert await writer.get(RunnerContractCheck, key) is not None
            await writer.execute(failed)
            assert await _sent(writer, heard) == [subject]
            await writer.execute(
                failed.values(checked_at=generation.replace(second=1), probe_id=uuid4())
            )
            assert await _sent(writer, heard) == []
            await writer.execute(
                failed.values(
                    reason=None,
                    digest="us-east1-docker.pkg.dev/proj/runners/harbor@sha256:"
                    + "a" * 64,
                )
            )
            assert await _sent(writer, heard) == [subject]
            await writer.execute(
                update.values(
                    digest="us-east1-docker.pkg.dev/proj/runners/harbor@sha256:"
                    + "b" * 64
                )
            )
            assert await _sent(writer, heard) == []
            await writer.delete(await writer.get_one(RunnerContractCheck, key))
            await writer.flush()
            assert await _sent(writer, heard) == [subject]


async def test_lane_readiness_notifies_on_policy_selection_changes(isolated_engine):
    """A policy rotation can supersede a recorded verdict without changing its row."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    deployment = "readiness-policy-test"
    generation = datetime(2026, 11, 27, tzinfo=UTC)
    async with _heard(isolated_engine) as heard, factory() as writer:
        policy = RunnerPreparationPolicy(
            deployment=deployment,
            environment="gcpbatch",
            preparation_identity="initial-runner-selection",
            request_workflow_id="initial-runner-workflow",
            configured_reference="us-east1-docker.pkg.dev/proj/runners/harbor:initial",
            updated_at=generation,
        )
        writer.add(policy)
        await writer.flush()
        subject = f"lane_readiness:{deployment}"
        assert await _sent(writer, heard) == [subject]
        policy.preparation_identity = "rotated-runner-selection"
        policy.request_workflow_id = "rotated-runner-workflow"
        policy.configured_reference = (
            "us-east1-docker.pkg.dev/proj/runners/harbor:rotated"
        )
        policy.updated_at = generation.replace(second=1)
        await writer.flush()
        assert await _sent(writer, heard) == [subject]
        await writer.delete(policy)
        await writer.flush()
        assert await _sent(writer, heard) == [subject]


async def test_lane_readiness_notices_reach_only_the_matching_deployment(monkeypatch):
    """A shared database's deployment key stays inside the API listener."""
    from ge_api import main

    wakes = LiveWakes()
    monkeypatch.setattr(main, "live_wakes", wakes)
    monkeypatch.setattr(
        main, "get_settings", lambda: SimpleNamespace(deployment="readiness-local")
    )
    with wakes.subscribe(frozenset({"lane_readiness"})) as stream:
        main._receive_live_change(None, 1, LIVE_CHANNEL, "lane_readiness:other")
        assert not stream.wake.is_set()
        main._receive_live_change(
            None, 1, LIVE_CHANNEL, "lane_readiness:readiness-local"
        )
        assert stream.take() == (["lane_readiness"], False, False)


async def test_lane_readiness_is_readable_without_a_deployment_id(session, users):
    """A signed-in viewer may ask for the bare event used by the readiness route."""
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    assert await readable_subjects(
        session, viewer, ["lane_readiness", "lane_readiness:other"]
    ) == {"lane_readiness"}


def _credential(owner: str, *, kind=CredentialKind.API_KEY) -> UserCredential:
    """A saved key row with synthetic metadata and a unique secret-store reference."""
    token = uuid4().hex
    return UserCredential(
        user_id=owner,
        provider=CredentialProvider.ANTHROPIC,
        kind=kind,
        label=f"saved-{token}",
        secret_ref=f"file:{token}",
        fingerprint=token,
        hint="sk-ant-…test",
        is_default=False,
    )


async def test_credential_commits_name_only_the_owner_and_skip_usage(isolated_engine):
    """Visible changes notify the owner and older health writes also wake repair."""
    owner = ["credentials:owner"]
    repair = ["queue:credential-display", *owner]
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        admin_key = _credential("owner", kind=CredentialKind.ADMIN_KEY)
        seed.add(admin_key)
        await seed.commit()
    credential = _credential("owner")
    async with _heard(isolated_engine) as heard, factory() as writer:
        writer.add(credential)
        await writer.flush()
        async with factory() as marker:
            assert await _sent(marker, heard) == []
        assert await _sent(writer, heard) == repair
        update = sa.update(UserCredential).where(
            UserCredential.credential_id == credential.credential_id
        )
        await writer.execute(update.values(last_used_at=datetime.now(UTC)))
        assert await _sent(writer, heard) == []
        await writer.execute(update.values(label=credential.label))
        assert await _sent(writer, heard) == []
        edits = {
            "is_default": True,
            "label": "renamed saved key",
            "fingerprint": uuid4().hex,
            "hint": "sk-ant-…next",
            "expires_at": datetime(2030, 1, 1, tzinfo=UTC),
            "admin_credential_id": admin_key.credential_id,
            "stated_balance": Decimal("42.50"),
            "stated_balance_on": date(2026, 11, 22),
            "revoked_at": datetime.now(UTC),
        }
        for column, value in edits.items():
            await writer.execute(update.values({column: value}))
            expected = (
                repair if column in ("label", "expires_at", "revoked_at") else owner
            )
            assert await _sent(writer, heard) == expected, column
        await writer.execute(
            sa.delete(UserCredential).where(
                UserCredential.credential_id == credential.credential_id
            )
        )
        assert await _sent(writer, heard) == owner


async def test_an_issues_change_names_its_benchmark(isolated_engine) -> None:
    """An issue's insert, state change, new dismissal reason and delete each send its
    benchmark's subject, custom or dataset; a write that moves neither sends none."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        await seed_dev_users(seed)
        dataset = await _publication(seed, name="pool", seed="p", task_count=1)
        await _member(seed, dataset, ordinal=0, seed="p")
        # The member's app binds no component here, and an issue needs none.
        await seed.execute(
            sa.text("UPDATE canonical_dataset_tasks SET app_identities = '{}'")
        )
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        custom = await _custom_run_group(writer, OWNER)
        published = RunGroup(
            dataset_id=dataset,
            dataset_manifest_digest=DIGEST,
            submitted_by=OWNER,
            idempotency_key=f"key-{uuid4()}",
            request_digest=DIGEST,
            task_set_digest=DIGEST,
            n_attempts=1,
            selected_task_count=1,
            target_count=1,
            retry_max_retries=0,
            retry_spend_ceiling_usd=Decimal(0),
            planned_trial_count=1,
            environment="docker",
        )
        writer.add(published)
        await writer.commit()
        scopes: tuple[tuple[RunGroup, dict[str, Any]], ...] = (
            (custom, {"custom_benchmark_id": custom.custom_benchmark_id}),
            (published, {"dataset_id": dataset}),
        )
        for group, scope in scopes:
            raised = await _analysis(writer, group.group_id, by=OWNER, status="ready")
            await _sent(writer, heard)
            # The benchmark's subject outlives the raising report, whose delete takes
            # the issue.
            (benchmark,) = scope.values()
            subject = f"benchmark_analyses:{benchmark}"
            seen = datetime(2026, 10, 27, tzinfo=UTC)
            issue = ImprovementIssue(
                **scope,
                origin_analysis_id=raised.analysis_id,
                suggestion_id="run:1",
                suggestion={"id": "run:1", "change": "Test the edge"},
                tasks=[],
                state=IssueState.OPEN,
                first_seen_at=seen,
                last_seen_at=seen,
            )
            writer.add(issue)
            await writer.flush()
            assert await _sent(writer, heard) == [subject]
            update = sa.update(ImprovementIssue).where(
                ImprovementIssue.issue_id == issue.issue_id
            )
            await writer.execute(update.values(last_seen_at=datetime.now(UTC)))
            assert await _sent(writer, heard) == []
            await writer.execute(update.values(state=IssueState.OPEN))
            assert await _sent(writer, heard) == []
            edits: tuple[dict[str, Any], ...] = (
                {"state": IssueState.RESOLVED},
                {"state": IssueState.DISMISSED, "dismissed_reason": "Not ours"},
                {"dismissed_reason": "Measured elsewhere"},
            )
            for edit in edits:
                await writer.execute(update.values(edit))
                assert await _sent(writer, heard) == [subject], edit
            await writer.execute(
                sa.delete(ImprovementIssue).where(
                    ImprovementIssue.issue_id == issue.issue_id
                )
            )
            assert await _sent(writer, heard) == [subject]


async def test_rolled_back_credential_changes_send_no_subject(isolated_engine):
    """A rolled-back insert, visible update or delete never reaches another tab."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        credential = _credential("owner")
        seed.add(credential)
        await seed.commit()
    credential_id = credential.credential_id
    async with _heard(isolated_engine) as heard, factory() as writer:
        writer.add(_credential("owner"))
        await writer.flush()
        await writer.rollback()
        assert await _sent(writer, heard) == []
        await writer.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == credential_id)
            .values(revoked_at=datetime.now(UTC))
        )
        await writer.rollback()
        assert await _sent(writer, heard) == []
        await writer.execute(
            sa.delete(UserCredential).where(
                UserCredential.credential_id == credential_id
            )
        )
        await writer.rollback()
        assert await _sent(writer, heard) == []


@pytest.mark.parametrize("who", ["contributor", "admin"])
async def test_credentials_subject_is_private_even_for_admins(session, users, who):
    """Every role hears its own vault subject and cannot subscribe to another's."""
    viewer = await DatabasePrincipalRepository.read_principal(session, users[who])
    assert viewer is not None
    own = f"credentials:{users[who]}"
    assert await readable_subjects(
        session,
        viewer,
        [own, f"credentials:{users['reviewer']}", "credentials", "credentials:"],
    ) == {own}


async def test_a_lane_refresh_stamp_does_not_wake_endpoint_pages(
    isolated_engine,
) -> None:
    """The retry timestamp is housekeeping; endpoint facts still wake their owner."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        endpoint = ModelEndpoint(
            user_id="owner",
            label="studio-refresh",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://studio.example.com",
            status=EndpointStatus.CONNECTED,
            server_kind=ServerKind.UNSLOTH_STUDIO,
        )
        seed.add(endpoint)
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        update = sa.update(ModelEndpoint).where(
            ModelEndpoint.endpoint_id == endpoint.endpoint_id
        )
        await writer.execute(update.values(studio_lane_refreshed_at=datetime.now(UTC)))
        assert await _sent(writer, heard) == []
        await writer.execute(update.values(label="studio-renamed"))
        assert await _sent(writer, heard) == ["endpoints:owner"]


async def test_reconcile_disconnects_only_lapsed_relays_and_wakes_their_owner(
    isolated_engine,
) -> None:
    """A committed lapse changes the stored status and sends one owner subject."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = datetime.now(UTC)
    stale = now - timedelta(minutes=4)
    earlier_fresh = now - timedelta(minutes=1)
    endpoints = [
        ModelEndpoint(
            user_id="owner",
            label="lapsed",
            access=EndpointAccess.RELAY,
            connector_secret_ref="file:lapsed",
            status=EndpointStatus.CONNECTED,
            last_seen_at=stale,
            relay_run_id="lapsed-connector",
            slot=RelaySlot(port=24000, assigned_at=stale),
        ),
        ModelEndpoint(
            user_id="other",
            label="fresh-earlier",
            access=EndpointAccess.RELAY,
            connector_secret_ref="file:fresh-earlier",
            status=EndpointStatus.CONNECTED,
            last_seen_at=earlier_fresh,
            relay_run_id="fresh-earlier-connector",
            slot=RelaySlot(port=24002, assigned_at=earlier_fresh),
        ),
        ModelEndpoint(
            user_id="other",
            label="fresh",
            access=EndpointAccess.RELAY,
            connector_secret_ref="file:fresh",
            status=EndpointStatus.CONNECTED,
            last_seen_at=now,
            relay_run_id="fresh-connector",
            slot=RelaySlot(port=24001, assigned_at=now),
        ),
        ModelEndpoint(
            user_id="other",
            label="public",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://studio.example.com",
            status=EndpointStatus.CONNECTED,
            last_seen_at=stale,
        ),
        ModelEndpoint(
            user_id="other",
            label="revoked",
            access=EndpointAccess.RELAY,
            status=EndpointStatus.REVOKED,
            revoked_at=now,
            last_seen_at=stale,
        ),
    ]
    async with factory() as seed, seed.begin():
        seed.add_all(
            [User(user_id=user, role=Role.CONTRIBUTOR) for user in ("owner", "other")]
        )
        await seed.flush()
        seed.add_all(endpoints)

    async with _heard(isolated_engine) as heard, factory() as check:
        async with factory() as writer:
            await reconcile_relay_lapses(writer, now=await database_now(writer))
            await writer.commit()
            delay = await _next_delay(writer)
        # Must track `fresh-earlier` (1m old -> ~2m left), not `fresh` (~3m left).
        assert (
            delay is not None
            and 0 < delay <= (RELAY_LIVE - timedelta(seconds=45)).total_seconds()
        )
        states = await check.execute(
            sa.select(ModelEndpoint.label, ModelEndpoint.status)
        )
        assert dict(states.tuples().all()) == {
            "lapsed": EndpointStatus.DISCONNECTED,
            "fresh-earlier": EndpointStatus.CONNECTED,
            "fresh": EndpointStatus.CONNECTED,
            "public": EndpointStatus.CONNECTED,
            "revoked": EndpointStatus.REVOKED,
        }
        assert await _sent(check, heard) == ["endpoints:owner"]

        async with factory() as writer:
            await reconcile_relay_lapses(writer, now=await database_now(writer))
            await writer.commit()
        assert await _sent(check, heard) == []


def _job(owner: str) -> JobSubmission:
    """A queued job with no task, readable only by its submitter."""
    return JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=owner,
        task_id=None,
        status=RunStatus.PENDING,
        harbor_job_config={},
        estimated_usd=None,
    )


def test_a_model_setting_edit_wakes_the_endpoint_list() -> None:
    """Sampling and quantization edits change what the endpoint list shows."""
    (watched,) = [c for table, _, c in _live_tables() if table == "endpoint_models"]
    settings = {"declared_quantization", "quantization", "sampling_reasoning"}
    settings |= {"sampling_temperature", "sampling_top_k", "sampling_top_p"}
    assert settings <= set(watched)


def test_a_pause_resume_or_reopen_wakes_the_group_pages() -> None:
    """Cancel, pause, resume and reopen each write a run-group column pages show."""
    (watched,) = [c for table, _, c in _live_tables() if table == "run_groups"]
    assert {"cancel_requested_at", "paused_at", "reopened_at"} <= set(watched)


def test_a_task_deletion_that_shrinks_a_group_wakes_its_pages() -> None:
    """`_shrink_run_groups` rewrites a surviving group's task and trial counts."""
    (watched,) = [c for table, _, c in _live_tables() if table == "run_groups"]
    assert {"selected_task_count", "planned_trial_count"} <= set(watched)


def test_a_publication_wakes_the_imports_page() -> None:
    """The imports page shows Open benchmark once a run stores its publication id."""
    (watched,) = [
        c for table, _, c in _live_tables() if table == "dataset_pipeline_runs"
    ]
    assert "publication_dataset_id" in watched


async def _subjects(
    session: AsyncSession, table: str, written: str, tables=None
) -> set[str]:
    """The subjects a registry's query (`LIVE_TABLES` unless given) names for one
    written row of *table*."""
    query = {name: subjects for name, subjects, _ in tables or _live_tables()}[table]
    return set(
        await session.scalars(
            sa.text(
                f"SELECT t.subject FROM ({written}) AS r "
                f"CROSS JOIN LATERAL ({query}) AS t(subject)"
            )
        )
    )


async def _shadow(session: AsyncSession, table: str, columns: str, *rows) -> None:
    """A temporary *table* holding only the columns a subject join reads."""
    await session.execute(sa.text(f"CREATE TEMP TABLE {table} ({columns})"))
    for row in rows:
        values = ", ".join(f"CAST('{v}' AS {t})" for v, t in row)
        await session.execute(sa.text(f"INSERT INTO {table} VALUES ({values})"))


async def test_a_retried_slots_job_names_the_group_it_runs_for(session) -> None:
    """A retry's job joins its group only through attempt executions, never
    `run_group_jobs`, so its writes, trials and grades still wake the group."""
    group, job, trial = uuid4(), uuid4(), uuid4()
    await _shadow(session, "run_group_jobs", "group_id uuid, job_id uuid")
    await _shadow(
        session,
        "run_group_attempt_executions",
        "group_id uuid, job_id uuid",
        ((group, "uuid"), (job, "uuid")),
    )
    await _shadow(
        session,
        "trials",
        "trial_id uuid, job_id uuid",
        ((trial, "uuid"), (job, "uuid")),
    )
    job_id, trial_id = f"CAST('{job}' AS uuid)", f"CAST('{trial}' AS uuid)"
    rows = {
        "job_submissions": f"SELECT {job_id} AS job_id, 'o' AS submitted_by",
        "trials": f"SELECT {trial_id} AS trial_id, {job_id} AS job_id",
        "trial_grades": f"SELECT {trial_id} AS run_trial_id",
    }
    for table, written in rows.items():
        assert f"run_group:{group}" in await _subjects(session, table, written), table


async def test_placement_and_stockout_writes_wake_the_groups_they_change(
    session,
) -> None:
    """A group's pacing decision wakes it; a zone stockout wakes each group whose
    decision is in that zone's region for that machine shape, and no other."""
    hit, other_shape, other_region = uuid4(), uuid4(), uuid4()
    await _shadow(
        session,
        "run_group_placement_decisions",
        "group_id uuid, region text, machine_type text",
        ((hit, "uuid"), ("us-east1", "text"), ("n2-standard-4", "text")),
        ((other_shape, "uuid"), ("us-east1", "text"), ("c2d-standard-4", "text")),
        ((other_region, "uuid"), ("us-east4", "text"), ("n2-standard-4", "text")),
    )
    decided = f"SELECT CAST('{hit}' AS uuid) AS group_id"
    assert await _subjects(session, "run_group_placement_decisions", decided) == {
        f"run_group:{hit}"
    }
    stockout = "SELECT 'us-east1-b' AS zone, 'n2-standard-4' AS machine_type"
    assert await _subjects(session, "gcp_zone_stockouts", stockout) == {
        f"run_group:{hit}"
    }


@pytest.mark.parametrize("row", _live_tables(), ids=lambda row: row[0])
async def test_every_table_row_names_real_columns_and_has_its_triggers(
    session: AsyncSession, row
) -> None:
    """A wrong column in a subject query would fail every write to that table."""
    table, subjects, columns = row
    await session.execute(sa.text(f"SELECT {', '.join(columns)} FROM {table} LIMIT 0"))
    await session.execute(
        sa.text(
            f"SELECT t.subject FROM (SELECT * FROM {table} LIMIT 0) AS r "
            f"CROSS JOIN LATERAL ({subjects}) AS t(subject)"
        )
    )
    triggers = (
        await session.scalars(
            sa.text(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) "
                "AND tgname LIKE 'live_change_%' ORDER BY tgname"
            ),
            {"t": table},
        )
    ).all()
    if not columns:  # Insert and delete only: no column to watch on an update.
        assert triggers == ["live_change_write"]
        return
    assert triggers == ["live_change_update", "live_change_write"]
    watched = await session.scalar(
        sa.text(
            "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
            "WHERE tgrelid = CAST(:t AS regclass) AND tgname = 'live_change_update'"
        ),
        {"t": table},
    )
    assert all(f"new.{column}" in watched.lower() for column in columns), watched


async def test_activity_hears_every_table_it_counts(session: AsyncSession) -> None:
    """The installed `activity` triggers match what Settings > Activity reads: a write
    trigger on each counted table, and an update trigger on each in-flight status."""
    counted: dict[str, str | None] = {
        JobSubmission.__tablename__: JobSubmission.status.key
    }
    for source in PLUGIN_USE_SOURCES:
        [read] = sa.select(source.created).get_final_froms()
        counted[read.description] = None if source.status is None else source.status.key
    rows = await session.execute(
        sa.text(
            "SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid) "
            "FROM pg_trigger WHERE tgname LIKE 'live_activity_%'"
        )
    )
    written: set[str] = set()
    watched: dict[str, str] = {}
    for table, name, definition in rows:
        if name == "live_activity_write":
            assert "insert or delete" in definition.lower(), definition
            written.add(table)
        else:
            [column] = re.findall(r"old\.(\w+) is distinct from", definition.lower())
            watched[table] = column
    assert written == set(counted)
    assert watched == {table: column for table, column in counted.items() if column}


async def test_only_the_owner_hears_activity(session, users) -> None:
    """`activity` names no row, so the owner check REST makes is made at subscribe."""
    for who, expected in (
        ("dev-admin", {"activity"}),
        ("dev-dev", set()),
        ("dev-contributor", set()),
    ):
        viewer = await DatabasePrincipalRepository.read_principal(session, who)
        assert viewer is not None
        heard = await readable_subjects(session, viewer, ["activity", "activity:x"])
        assert heard == expected, who


async def test_a_committed_status_change_names_its_job_and_owner(isolated_engine):
    """A watched column notifies each subject once at commit, an unwatched one none; a
    status change also wakes Activity and Studio and asks for the run's stored row."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        job = _job("owner")
        seed.add(job)
        await seed.commit()
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            for status in (RunStatus.RUNNING, RunStatus.SUCCEEDED):
                await writer.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == job.job_id)
                    .values(status=status)
                )
            await writer.commit()
        subjects = {await asyncio.wait_for(heard.get(), timeout=5) for _ in range(5)}
        assert subjects == {
            f"job:{job.job_id}",
            "user:owner",
            "activity",
            "studio-in-use:jobs",
            RUN_LIST_SUBJECT,
        }
        async with factory() as writer:
            # No live, summary-ask or run-list registry watches `max_attempts`.
            await writer.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .values(max_attempts=JobSubmission.max_attempts + 1)
            )
            await writer.commit()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), timeout=0.3)


async def test_a_published_benchmarks_changes_wake_community_lists(isolated_engine):
    """Publishing and unpublishing send `community` and `queue:behind-forks`, editing a
    published benchmark sends `community` alone, and a private edit sends nothing."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark = CustomBenchmark(
            owner_id="owner",
            name="community-live",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add(benchmark)
        await seed.commit()

    async with _heard(isolated_engine) as heard, factory() as writer:
        for values, expected in (
            ({"name": "renamed while private"}, []),
            (
                {"visibility": "public", "published_at": sa.func.now()},
                ["community", BEHIND_FORK_SUBJECT],
            ),
            ({"name": "renamed while published"}, ["community"]),
            (
                {"visibility": "private", "published_at": None},
                ["community", BEHIND_FORK_SUBJECT],
            ),
        ):
            await writer.execute(
                sa.update(CustomBenchmark)
                .where(CustomBenchmark.benchmark_id == benchmark.benchmark_id)
                .values(**values)
            )
            assert await _sent(writer, heard) == expected


async def test_a_finished_leaderboard_build_wakes_a_page_waiting_on_it(
    isolated_engine,
):
    """A Building page waits on `leaderboard:<owner>`: a mark sends the worker's page
    key ask alone; a clearing build sends the subject, new or not, as a delete does."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark = CustomBenchmark(
            owner_id="owner",
            name="leaderboard-live",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add(benchmark)
        await seed.commit()
    page = BenchmarkLeaderboardPage(
        items=[],
        total=0,
        limit=50,
        offset=0,
        benchmark_id=benchmark.benchmark_id,
        revision="sha256:" + "0" * 64,
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
    ).model_dump(mode="json")
    woke = [f"leaderboard:{benchmark.benchmark_id}"]
    async with _heard(isolated_engine) as heard, factory() as writer:
        row = AnalyzeGroupStats(
            benchmark_id=benchmark.benchmark_id,
            group_id=uuid4(),
            partition_id="",
            trial_ids=[],
            run_group_ids=[],
        )
        writer.add(row)
        await writer.flush()
        await analyze_parts.mark_boards(
            writer, [row.board_id], analyze_parts.DEFINITION
        )
        assert await _sent(writer, heard) == [PAGE_KEY_SUBJECT]

        async def build(stored: Any) -> list[str]:
            """Clear the board's mark with *stored* as its page, as a build commits."""
            (digest, _why) = (await analyze_parts.marks_of(writer, [row.board_id]))[
                row.board_id
            ]
            row.page = stored
            assert await analyze_parts.clear_mark(writer, row.board_id, digest)
            return await _sent(writer, heard)

        assert await build(page) == woke
        # A changed definition that leaves the page as it was writes no page column.
        await analyze_parts.mark_boards(
            writer, [row.board_id], analyze_parts.DEFINITION
        )
        assert await _sent(writer, heard) == [PAGE_KEY_SUBJECT]
        assert await build(dict(page)) == woke
        # A rebuild deletes a lost partition's row, or every row of an unsaved group.
        await writer.delete(row)
        await writer.flush()
        assert await _sent(writer, heard) == woke
        triggers = await writer.execute(
            sa.text(
                "SELECT tgname, tgrelid::regclass::text FROM pg_trigger "
                "WHERE tgname LIKE 'live_leaderboard_%'"
            )
        )
        assert set(triggers.tuples()) == {
            ("live_leaderboard_built", "analyze_board_parts"),
            *(
                ("live_leaderboard_gone", table)
                for table in (
                    "analyze_group_stats",
                    "analyze_dataset_stats",
                    "analyze_model_stats",
                    "analyze_dataset_model_stats",
                    "stored_dataset_rounds",
                )
            ),
        }


async def test_a_rounds_lap_wakes_a_dataset_no_group_compares(isolated_engine):
    """A dataset with no saved group holds only its rounds header: its lap sends
    `leaderboard:<dataset>`, and so does a raw-SQL delete of it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        await seed_dev_users(seed)
        dataset = await _publication(seed, name="pool", seed="p", task_count=1)
        await _member(seed, dataset, ordinal=0, seed="p")
        # The member's app binds no component here, and a lap needs none.
        await seed.execute(
            sa.text("UPDATE canonical_dataset_tasks SET app_identities = '{}'")
        )
        await seed.commit()
    # A publish makes the unbuilt header and marks it, in a commit after the members'.
    async with factory() as publish:
        await analyze_stats.mark_dataset_boards(publish, dataset)
        await publish.commit()
    woke = [f"leaderboard:{dataset}"]

    async def leaderboards(heard, writer) -> list[str]:
        """The leaderboard subjects sent since the last read."""
        return [s for s in await _sent(writer, heard) if s.startswith("leaderboard:")]

    async with _heard(isolated_engine) as heard, factory() as writer:
        assert await leaderboards(heard, writer) == []
        await analyze_stats.rebuild_dataset(factory, dataset)
        assert await leaderboards(heard, writer) == woke
        await writer.execute(
            sa.delete(StoredDatasetRounds).where(
                StoredDatasetRounds.dataset_id == dataset
            )
        )
        assert await leaderboards(heard, writer) == woke


async def test_a_purge_names_its_job_and_owner(isolated_engine):
    """A purge or owned-run delete stamps `purged_at`; open run lists drop that row."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        job = _job("owner")
        seed.add(job)
        await seed.commit()
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            await writer.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .values(purged_at=sa.func.now())
            )
            await writer.commit()
        subjects = {await asyncio.wait_for(heard.get(), timeout=5) for _ in range(3)}
        assert subjects == {f"job:{job.job_id}", "user:owner", "user_runs:owner"}


async def test_a_run_list_hears_a_run_appear_finish_and_go(isolated_engine) -> None:
    """`user_runs` fires once for each change a run list shows, and stays silent as a
    job moves in between: that is the job's own subject."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    job = _job("owner")
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    async with _heard(isolated_engine) as heard, factory() as writer:
        writer.add(job)
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(update.values(status=RunStatus.RUNNING))
        await writer.execute(update.values(wait_reason="capacity"))
        await writer.commit()
        moved = await _sent(writer, heard)
        assert f"job:{job.job_id}" in moved
        assert "user_runs:owner" not in moved

        await writer.execute(
            update.values(status=RunStatus.SUCCEEDED, finished_at=sa.func.now())
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(update.values(purged_at=sa.func.now()))
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == job.job_id)
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1


async def test_a_run_list_hears_a_stage_move_but_not_a_status_move(
    isolated_engine,
) -> None:
    """`job_stage` fires when the columns a stage chip reads move, and stays silent on
    a status move, which Zero carries to the list with no read."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    job = _job("owner")
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    stage = f"job_stage:{job.job_id}"
    async with _heard(isolated_engine) as heard, factory() as writer:
        writer.add(job)
        await writer.commit()
        assert stage not in await _sent(writer, heard)

        await writer.execute(update.values(status=RunStatus.RUNNING))
        await writer.commit()
        assert stage not in await _sent(writer, heard)

        await writer.execute(update.values(wait_reason="capacity"))
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1

        await writer.execute(update.values(external_ref="batch/projects/p/jobs/j"))
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1

        # An active row also shows a cancel request and its last error from REST.
        await writer.execute(update.values(cancel_requested_at=sa.func.now()))
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1

        await writer.execute(update.values(last_error="waiting for Temporal"))
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1

        # A finish brings the row's final REST fields; `user_runs` tells only its owner.
        await writer.execute(
            update.values(status=RunStatus.SUCCEEDED, finished_at=sa.func.now())
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1


def test_a_run_lists_columns_are_ones_a_listed_row_hears() -> None:
    """`user_runs` narrows `job:` and `run_group:`, so a column it names that they miss
    would change a list while a row on it heard nothing."""
    live = {table: set(columns) for table, _select, columns in _live_tables()}
    for table, columns in _registry(USER_RUNS_MIGRATION, "USER_RUN_TABLES"):
        assert set(columns) <= live[table], table


async def test_a_job_that_is_no_run_leaves_run_lists_alone(isolated_engine) -> None:
    """A run list reads harbor runs only, so an image build stays silent throughout."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    job = _job("owner")
    job.kind = "image_build"
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    async with _heard(isolated_engine) as heard, factory() as writer:
        writer.add(job)
        await writer.commit()
        assert "user_runs:owner" not in await _sent(writer, heard)

        await writer.execute(update.values(finished_at=sa.func.now()))
        await writer.commit()
        assert "user_runs:owner" not in await _sent(writer, heard)

        await writer.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == job.job_id)
        )
        await writer.commit()
        assert "user_runs:owner" not in await _sent(writer, heard)


async def test_a_run_list_hears_a_group_appear_shrink_and_go(isolated_engine) -> None:
    """A settled group has no `run_group:` subscription, so a task deletion that shrinks
    it reaches an open list through `user_runs`, after its runs' own commit."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        group = await _custom_run_group(writer, "owner")
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(
            sa.update(RunGroup)
            .where(RunGroup.group_id == group.group_id)
            .values(selected_task_count=2, planned_trial_count=2)
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(
            sa.delete(RunGroup).where(RunGroup.group_id == group.group_id)
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1


async def test_a_moved_stored_row_tells_the_pages_that_read_it(isolated_engine) -> None:
    """A page re-reads on the job's commit, before the pass moves the row, so the row's
    own write brings it the new numbers; a pass that changes nothing sends nothing."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        group = await _custom_run_group(writer, "owner")
        await _sent(writer, heard)
        [read] = await _run_group_reads(writer, (group,))

        await store_run_group(writer, group, read)
        sent = await _sent(writer, heard)
        assert sent.count(f"run_group:{group.group_id}") == 1
        assert sent.count("user_runs:owner") == 1

        await store_run_group(writer, group, read)
        assert await _sent(writer, heard) == []


async def test_a_written_run_row_tells_the_pages_that_read_it(isolated_engine) -> None:
    """The row's insert, change and delete each send the run's subjects, since a page
    re-read before the pass wrote it; a pass that moves nothing sends none."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        job = _job("owner")
        writer.add(job)
        await writer.commit()
        await _sent(writer, heard)
        expected = [f"job_stage:{job.job_id}", "user_runs:owner"]

        await store_runs(writer, [job.job_id])
        await writer.commit()
        assert sorted(await _sent(writer, heard)) == expected

        await store_runs(writer, [job.job_id])
        await writer.commit()
        assert await _sent(writer, heard) == []

        await writer.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job.job_id)
            .values(status=RunStatus.FAILED)
        )
        await writer.commit()
        await _sent(writer, heard)
        await store_runs(writer, [job.job_id])
        await writer.commit()
        assert sorted(await _sent(writer, heard)) == expected

        await writer.execute(
            sa.delete(RunListRow).where(RunListRow.job_id == job.job_id)
        )
        await writer.commit()
        assert sorted(await _sent(writer, heard)) == expected


async def test_a_run_row_with_no_submitter_sends_only_its_stage(isolated_engine):
    """A run whose submitter is gone has no `user_runs:` page, so its row sends the
    run's stage alone."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with _heard(isolated_engine) as heard, factory() as writer:
        job = _job("owner")
        job.submitted_by = None
        writer.add(job)
        await writer.commit()
        await _sent(writer, heard)

        await store_runs(writer, [job.job_id])
        await writer.commit()
        assert await _sent(writer, heard) == [f"job_stage:{job.job_id}"]


async def test_deleting_a_source_wakes_its_owners_import_pages(isolated_engine):
    """A source's delete cascades to its imports after the source row is gone, so
    only the source's own row can still name the owner whose import pages wait."""
    from ge_api.db.tables import RepoImport, RepoSource

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        source = RepoSource(
            owner_id="owner",
            installation_id=1,
            github_repo_id=2,
            full_name="acme/evals",
            default_branch="main",
            github_user_id=3,
        )
        seed.add(source)
        await seed.flush()
        seed.add(RepoImport(source_id=source.source_id, commit_sha="a" * 40))
        await seed.commit()
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            await writer.execute(
                sa.delete(RepoSource).where(RepoSource.source_id == source.source_id)
            )
            await writer.commit()
        assert await asyncio.wait_for(heard.get(), timeout=5) == "repo_imports:owner"


async def _studio_owner_endpoint(factory, *, lease=None):
    """An owner and a Studio endpoint row they hold; `lease` is its load lease."""
    from ge_api.db.tables import ModelEndpoint
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        endpoint = ModelEndpoint(
            user_id="owner",
            label="Studio",
            access=EndpointAccess.RELAY,
            connector_secret_ref=f"file:{uuid4().hex}",
            status=EndpointStatus.PENDING,
            studio_load_expires_at=lease,
        )
        seed.add(endpoint)
        await seed.commit()
    return endpoint


async def test_a_loads_lease_clear_wakes_its_owners_page(isolated_engine):
    """A load's committed outcome and lease clear wake its owner's page."""
    from datetime import UTC, datetime, timedelta

    from ge_api.db.tables import StudioLoadJob
    from ge_api.services import studio_control

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lease = datetime.now(UTC) + timedelta(minutes=5)
    endpoint = await _studio_owner_endpoint(factory, lease=lease)
    async with factory() as seed:
        seed.add(
            StudioLoadJob(
                endpoint_id=endpoint.endpoint_id,
                load_request_id="load-1",
                gateway_alias="studio-alias",
                model_id="studio-model",
                started_at=datetime.now(UTC),
                state="loading",
            )
        )
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        await studio_control._finish_load(
            factory, endpoint.endpoint_id, "load-1", lease, "loaded", None
        )
        assert await _sent(writer, heard) == ["endpoints:owner"]


async def test_a_progress_read_sends_no_endpoints_notice(isolated_engine, monkeypatch):
    """A read of a load Studio reports as running answers the page and writes nothing,
    so it can never wake the page that asked and start a read-write-event loop."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from ge_api.services import studio_control
    from ge_core.adapters.self_hosted_probe import ProbeTarget
    from ge_core.adapters.studio_control import StudioLoadProgress, StudioStatus
    from ge_core.models.self_hosted import ServerKind

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    row = await _studio_owner_endpoint(factory)
    # The shape Studio writes mid-load (recorded OpenAPI, 2026-10-04): phase "mmap".
    running = StudioLoadProgress("mmap", bytes_loaded=50, bytes_total=100, fraction=0.5)
    monkeypatch.setattr(
        studio_control, "fetch_load_progress", AsyncMock(return_value=running)
    )
    monkeypatch.setattr(
        studio_control,
        "fetch_status",
        AsyncMock(return_value=StudioStatus(None, None, None, None)),
    )
    target = ProbeTarget(base_url="https://studio.test", resolved_ip="203.0.113.7")
    monkeypatch.setattr(studio_control, "_target", AsyncMock(return_value=target))
    model = SimpleNamespace(
        gateway_alias="a",
        disappeared_at=None,
        model_id="m",
        requested_load_options=None,
    )
    endpoint = SimpleNamespace(
        endpoint_id=row.endpoint_id,
        revoked_at=None,
        server_kind=ServerKind.UNSLOTH_STUDIO,
        studio_load_expires_at=None,
        models=[model],
    )
    async with _heard(isolated_engine) as heard, factory() as writer:
        view = await studio_control.progress(
            writer,
            MagicMock(),
            MagicMock(),
            None,
            object(),  # type: ignore[arg-type]
            endpoint,  # type: ignore[arg-type]
            "a",
        )
        assert view.state == "loading"
        assert view.progress == running
        assert await _sent(writer, heard) == []


async def test_a_queued_analysis_is_heard_by_whoever_may_read_it(session, users):
    """A page waits on a queued analysis, so its subject follows the REST read rule,
    which reads an analysis in any status."""
    group = await _custom_run_group(session, OWNER)
    queued = await _analysis(session, group.group_id, status="queued")
    subject = f"analysis:{queued.analysis_id}"
    for who, expected in ((OWNER, {subject}), (STRANGER, set())):
        viewer = await DatabasePrincipalRepository.read_principal(session, who)
        assert viewer is not None
        assert await readable_subjects(session, viewer, [subject]) == expected


async def test_a_viewer_hears_only_subjects_they_may_read(session, users) -> None:
    """Own job, own id, the open kinds and an `open_id` kind's row id pass; another's
    job, id, an `open_id` subject with no or a malformed id, or junk drop."""
    mine, theirs = _job(users["contributor"]), _job(users["reviewer"])
    board = uuid4()
    session.add_all([mine, theirs])
    await session.flush()
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    allowed = await readable_subjects(
        session,
        viewer,
        [
            f"job:{mine.job_id}",
            f"job:{theirs.job_id}",
            f"job_stage:{mine.job_id}",
            f"job_stage:{theirs.job_id}",
            f"user:{users['contributor']}",
            f"user:{users['reviewer']}",
            f"user_runs:{users['contributor']}",
            f"user_runs:{users['reviewer']}",
            "scores",
            "pipelines",
            "community",
            f"leaderboard:{board}",
            "leaderboard",
            "leaderboard:not-a-uuid",
            "scores:extra",
            "job:not-a-uuid",
            "campaign:" + str(uuid4()),
            "nonsense",
        ],
    )
    assert allowed == {
        f"job:{mine.job_id}",
        f"job_stage:{mine.job_id}",
        f"user:{users['contributor']}",
        f"user_runs:{users['contributor']}",
        "scores",
        "pipelines",
        "community",
        f"leaderboard:{board}",
    }


async def test_the_hub_wakes_only_subscribers_and_resyncs_everyone() -> None:
    """A subject reaches its streams once per take; resync reaches every stream."""
    wakes = LiveWakes()
    with (
        wakes.subscribe(frozenset({"job:a"})) as a,
        wakes.subscribe(frozenset({"job:b"})) as b,
    ):
        wakes.receive(None, 0, LIVE_CHANNEL, "job:a")
        wakes.notify("job:a")
        assert a.wake.is_set() and not b.wake.is_set()
        assert a.take() == (["job:a"], False, False)
        assert a.take() == ([], False, False)
        wakes.resync()
        assert a.take() == ([], True, False) and b.take() == ([], True, False)
        wakes.wake_all()
        assert a.take() == ([], False, True) and b.take() == ([], False, True)
        assert a.take() == ([], False, False)
    assert wakes._by_subject == {} and wakes._timer is None


async def test_one_timer_serves_every_stream_and_stops_with_the_last(monkeypatch):
    """The heartbeat timer starts with the first stream and wakes them all."""
    monkeypatch.setattr(live_changes, "HEARTBEAT_SECONDS", 0)
    wakes = LiveWakes()
    with wakes.subscribe(frozenset({"job:a"})) as a:
        with wakes.subscribe(frozenset({"job:b"})) as b:
            timer = wakes._timer
            await asyncio.wait_for(asyncio.gather(a.wake.wait(), b.wake.wait()), 1)
            assert wakes._timer is timer
        assert wakes._timer is timer
    assert wakes._timer is None


async def test_the_stream_sends_ready_changes_resync_and_heartbeats(
    session, users, monkeypatch
) -> None:
    """Frames carry subject names only, and never a subject the viewer may not read."""
    mine, theirs = _job(users["contributor"]), _job(users["reviewer"])
    session.add_all([mine, theirs])
    await session.flush()
    monkeypatch.setattr(live_router, "BATCH_SECONDS", 0)
    wakes = LiveWakes()
    monkeypatch.setattr(live_router, "live_wakes", wakes)

    @asynccontextmanager
    async def factory():
        """Share the fixture transaction with the stream."""
        yield session

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/live/stream",
            "headers": [],
            "app": SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
        },
        receive=AsyncMock(return_value={"type": "http.request", "body": b""}),
    )
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    response = await live_router.stream_changes(
        request, viewer, s=[f"job:{mine.job_id}", f"job:{theirs.job_id}"]
    )
    frames = aiter(response.body_iterator)
    assert isinstance(frames, AsyncGenerator)
    assert await anext(frames) == f'event: ready\ndata: ["job:{mine.job_id}"]\n\n'
    wakes.notify(f"job:{theirs.job_id}")
    wakes.notify(f"job:{mine.job_id}")
    assert await anext(frames) == f'data: ["job:{mine.job_id}"]\n\n'
    wakes.resync()
    assert await anext(frames) == "event: resync\ndata: {}\n\n"
    wakes.wake_all()
    assert await anext(frames) == "event: heartbeat\ndata: {}\n\n"
    await frames.aclose()


async def test_a_reconnect_runs_its_callbacks_but_the_first_connect_does_not(
    monkeypatch,
) -> None:
    """Notices sent while LISTEN was down are lost, so a reconnect asks for a resync."""
    first, replacement = _FakeListenerConnection(), _FakeListenerConnection()
    outcomes = [first, replacement]

    async def connect(*_args, **_kwargs):
        """Hand out the next fake connection."""
        return outcomes.pop(0)

    monkeypatch.setattr(invalidation_module.asyncpg, "connect", connect)
    monkeypatch.setattr(invalidation_module, "TASK_SHARE_RECONNECT_DELAYS", (0,))
    resyncs: list[None] = []
    listener = TaskShareAuthorizationListener(
        "postgresql+asyncpg://ge:ge@localhost/ge",
        on_reconnect=(lambda: resyncs.append(None),),
    )
    await listener.start()
    assert resyncs == []
    first.terminate()
    await _wait_until(lambda: listener._connection is replacement)
    assert resyncs == [None]
    await listener.close()


async def test_a_platform_listing_refresh_wakes_every_viewers_pickers(
    isolated_engine, session, users
) -> None:
    """A platform listing stored by a sync sends `platform_models`, which any signed-in
    viewer may hear."""
    from ge_api.services.live_changes import notify_platform_model_pages

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            await notify_platform_model_pages(writer)
            await writer.commit()
        sent = await asyncio.wait_for(heard.get(), timeout=5)

    assert sent == "platform_models"
    for who in ("dev-admin", "dev-dev", "dev-contributor"):
        viewer = await DatabasePrincipalRepository.read_principal(session, who)
        assert viewer is not None
        allowed = await readable_subjects(session, viewer, ["platform_models"])
        assert allowed == {"platform_models"}, who


async def test_an_unrecognized_build_mark_wakes_the_endpoint_list(
    isolated_engine,
) -> None:
    """The worker's status read can flip only the mark; the list must hear it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        endpoint = ModelEndpoint(
            user_id="owner",
            label="studio-mark",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://studio.example.com",
            status=EndpointStatus.CONNECTED,
            server_kind=ServerKind.UNSLOTH_STUDIO,
        )
        seed.add(endpoint)
        await seed.flush()
        seed.add(
            EndpointModel(
                endpoint_id=endpoint.endpoint_id,
                model_id="m",
                display_name="m",
                gateway_alias=(alias := gateway_alias(endpoint.endpoint_id, "m", None)),
                seen_at=datetime.now(UTC),
                declared_quantization="Q4_K_M",
            )
        )
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        await writer.execute(
            sa.update(EndpointModel)
            .where(EndpointModel.gateway_alias == alias)
            .values(quantization_unrecognized=True)
        )
        assert await _sent(writer, heard) == ["endpoints:owner"]
