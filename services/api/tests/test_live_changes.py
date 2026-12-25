"""Live changes: triggers name subjects on commit, the hub wakes only their streams,
and a stream hears only the subjects its viewer may read."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from test_trial_stream_invalidation import _FakeListenerConnection, _wait_until

import ge_api.services.task_share_invalidation as invalidation_module
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    UserCredential,
)
from ge_api.schemas import UserCredentialUpdate
from ge_api.services import live_changes
from ge_api.services.live_changes import LIVE_CHANNEL, LiveWakes, receive_live_change
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import WorkerWakes
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role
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


@pytest.mark.parametrize(
    ("field", "value"), [("provider", "openai"), ("kind", "oauth_subscription")]
)
def test_legacy_credential_identity_writes_wake_display_repair(
    field: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supported PATCH rejects identity edits while old SQL writes wake repair."""
    with pytest.raises(ValidationError) as invalid:
        UserCredentialUpdate.model_validate({"label": "renamed_key", field: value})
    assert [(error["loc"], error["type"]) for error in invalid.value.errors()] == [
        ((field,), "extra_forbidden")
    ]

    migrations = MIGRATION.parent
    upgrade = _registry(migrations / "20261202_credential_display_health.py", "upgrade")
    operations = Mock()
    monkeypatch.setitem(upgrade.__globals__, "op", operations)
    monkeypatch.setattr(upgrade.__globals__["_DISPLAY_HEALTH"], "create", Mock())
    upgrade()
    trigger_sql = operations.execute.call_args.args[0]
    body, trigger = trigger_sql.split("CREATE TRIGGER credential_display_update")
    updates, condition = trigger.split("ON user_credentials", 1)
    assert field in updates.split("UPDATE OF ")[1].strip().split(", ")
    assert f"OLD.{field}" in condition and f"NEW.{field}" in condition
    assert "IS DISTINCT FROM" in condition
    assert f"OLD.{field}" in body and f"NEW.{field}" in body
    assert "pg_notify('ge_live_changes', 'queue:credential-display')" in body

    operations.reset_mock()
    owner_upgrade = _registry(migrations / "20261122_live_credentials.py", "upgrade")
    monkeypatch.setitem(owner_upgrade.__globals__, "op", operations)
    owner_upgrade()
    owner_function, _, owner_update = [
        call.args[0] for call in operations.execute.call_args_list
    ]
    assert "SELECT 'credentials:' || r.user_id" in owner_function
    assert "pg_notify('ge_live_changes', subject)" in owner_function
    # Review, shown invalid: PATCH rejects provider and kind. Direct SQL edits
    # to those fields use the repair wake, outside the owner notification contract.
    assert f"OLD.{field}" not in owner_update and f"NEW.{field}" not in owner_update


async def _sent(writer: AsyncSession, heard: asyncio.Queue[str]) -> list[str]:
    """What the writes committed so far sent, up to a marker sent after them."""
    await writer.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, "end")))
    await writer.commit()
    sent: list[str] = []
    while (subject := await asyncio.wait_for(heard.get(), timeout=5)) != "end":
        sent.append(subject)
    return sent


async def test_lane_readiness_notices_reach_only_the_matching_deployment():
    """A shared database's deployment key stays inside the API listener."""
    wakes = LiveWakes()
    workers = WorkerWakes()
    with wakes.subscribe(frozenset({"lane_readiness"})) as stream:
        receive_live_change(
            None,
            1,
            LIVE_CHANNEL,
            "lane_readiness:other",
            deployment="readiness-local",
            wakes=wakes,
            workers=workers,
        )
        assert not stream.wake.is_set()
        receive_live_change(
            None,
            1,
            LIVE_CHANNEL,
            "lane_readiness:readiness-local",
            deployment="readiness-local",
            wakes=wakes,
            workers=workers,
        )
        assert stream.take() == (["lane_readiness"], False, False)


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


def test_a_run_lists_columns_are_ones_a_listed_row_hears() -> None:
    """`user_runs` narrows `job:` and `run_group:`, so a column it names that they miss
    would change a list while a row on it heard nothing."""
    live = {table: set(columns) for table, _select, columns in _live_tables()}
    for table, columns in _registry(USER_RUNS_MIGRATION, "USER_RUN_TABLES"):
        assert set(columns) <= live[table], table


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


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
async def test_gateway_call_deletion_subject_is_self_only(role: Role) -> None:
    """Even an administrator hears only their own deletion request's wake."""
    session = Mock(spec=AsyncSession)
    heard = await live_changes.readable_subjects(
        session,
        Principal(user_id="alice", role=role),
        [
            "gateway_call_deletion:alice",
            "gateway_call_deletion:bob",
            "gateway_call_deletion",
        ],
    )
    assert heard == {"gateway_call_deletion:alice"}
    session.execute.assert_not_called()


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
async def test_sandboxes_subject_is_self_only(role: Role) -> None:
    """Even an administrator hears only their own sandbox and image build wakes."""
    session = Mock(spec=AsyncSession)
    heard = await live_changes.readable_subjects(
        session,
        Principal(user_id="alice", role=role),
        [
            "sandboxes:alice",
            "sandboxes:bob",
            "sandboxes",
            "sandboxes:",
        ],
    )
    assert heard == {"sandboxes:alice"}
    session.execute.assert_not_called()


def test_gateway_call_deletion_wakes_from_every_generation_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fallback wake covers inserts, updates and deletes at commit."""
    upgrade = _registry(
        MIGRATION.parent / "20261210_live_gateway_call_deletion.py", "upgrade"
    )
    operations = Mock()
    monkeypatch.setitem(upgrade.__globals__, "op", operations)
    upgrade()
    sql = " ".join(operations.execute.call_args.args[0].split())
    assert "AFTER INSERT OR DELETE ON gateway_call_deletions" in sql
    assert "AFTER UPDATE ON gateway_call_deletions" in sql
    assert "OLD.generation IS DISTINCT FROM NEW.generation" in sql
    assert "IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW" in sql
    assert "pg_notify('ge_live_changes', 'gateway_call_deletion:' || r.user_id)" in sql


async def test_verdict_subjects_require_the_groups_evidence_access() -> None:
    """A viewer hears verdicts for their own private group alone."""
    mine, hidden = uuid4(), uuid4()
    session = Mock(spec=AsyncSession)
    session.scalars.side_effect = [
        [
            RunGroup(group_id=mine, submitted_by="alice", owner_only=True),
            RunGroup(group_id=hidden, submitted_by="bob", owner_only=True),
        ],
        [],
    ]
    heard = await live_changes.readable_subjects(
        session,
        Principal(user_id="alice", role=Role.CONTRIBUTOR),
        [f"run_group_verdicts:{key}" for key in (mine, hidden, "malformed")],
    )
    assert heard == {f"run_group_verdicts:{mine}"}


def test_verdict_writes_wake_siblings_and_the_origin_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cascade can remove the named group and the origin before the verdict."""
    migration = MIGRATION.parent / "20261217_comparison_verdict_live_changes.py"
    assert migration.is_file()
    upgrade = _registry(migration, "upgrade")
    operations = Mock()
    monkeypatch.setitem(upgrade.__globals__, "op", operations)
    upgrade()
    sql = " ".join(
        " ".join(call.args[0].split()) for call in operations.execute.call_args_list
    )
    assert "AFTER INSERT OR DELETE ON comparison_verdicts" in sql
    assert "AFTER UPDATE ON comparison_verdicts" in sql
    assert "OLD.* IS DISTINCT FROM NEW.*" in sql
    assert "'run_group_verdicts:' || members.group_id" in sql
    assert (
        "FROM run_groups g WHERE g.comparison_id IN "
        "(OLD.comparison_id, NEW.comparison_id)" in sql
    )
    for row in ("OLD", "NEW"):
        for column in ("group_id", "baseline_group_id"):
            assert f"UNION SELECT {row}.{column}" in sql
    assert "JOIN improvement_issues i ON i.issue_id = o.issue_id" in sql
    assert "o.comparison_id IN (OLD.comparison_id, NEW.comparison_id)" in sql
    assert "AFTER DELETE ON comparison_origins" in sql
    assert "WHERE i.issue_id = OLD.issue_id" in sql
    assert (
        sql.count(
            "'benchmark_analyses:' || COALESCE(i.custom_benchmark_id, i.dataset_id)"
        )
        == 2
    )


async def test_a_jobs_log_subject_is_heard_by_the_jobs_readers_only(
    monkeypatch,
) -> None:
    """`job_log:` follows the job's own read rule, so a stranger never learns that a
    run's log moved (START-SH-LIVELOG)."""
    mine, theirs = uuid4(), uuid4()

    async def readable(_session, _principal, asked):
        """Admit the viewer's own job."""
        return [r for r in asked if (r.kind, r.id) == ("job", mine)]

    monkeypatch.setattr(live_changes, "readable_resources", readable)
    heard = await live_changes.readable_subjects(
        Mock(spec=AsyncSession),
        Principal(user_id="alice", role=Role.CONTRIBUTOR),
        [f"job_log:{mine}", f"job_log:{theirs}", "job_log:not-an-id"],
    )
    assert heard == {f"job_log:{mine}"}
