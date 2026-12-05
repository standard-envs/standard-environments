"""Plugin sources publish safe admin views and reject stale provider observations."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import sqlalchemy as sa
from alembic import op
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI, HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from ge_api import deps
from ge_api.db.tables import PluginSourceDisplay
from ge_api.routers import plugin_sign_in as sign_in_router
from ge_api.routers import plugin_sources as router
from ge_api.services import plugin_sources
from ge_core.plugin_trigger import (
    SourceCheck,
    SourceError,
    SourceRow,
    SourcesFunctions,
    SourcesSaved,
    SourcesView,
    TriggerContext,
)
from ge_core.ports.identity import Principal, Role
from ge_core.run_plugins import load_plugins, plugins_root

_ROOT = plugins_root()
assert _ROOT is not None
_FOUND = next(found for found in load_plugins(_ROOT) if found.name == "alert-triage")


def _session(revisions: list[int | None]) -> MagicMock:
    """Return captured and committed revisions in order without a database."""
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=revisions)
    session.execute = AsyncMock(return_value=MagicMock(scalar_one=lambda: True))
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    return session


@pytest.fixture
def source_runtime(monkeypatch) -> SimpleNamespace:
    """Provide mocked source functions, state reads and transactional writes."""
    runtime = SimpleNamespace(
        session=_session([1, 2]),
        context=TriggerContext(_FOUND.name, "project", {}, lambda: "unused"),
        read=MagicMock(return_value=SourcesView(())),
        save=MagicMock(return_value=SourcesSaved({}, SourcesView(()))),
        store=AsyncMock(),
    )
    for module in (router, plugin_sources):
        monkeypatch.setattr(
            module, "plugin_context", AsyncMock(return_value=runtime.context)
        )
    monkeypatch.setattr(
        router,
        "_found",
        lambda name: (
            _FOUND,
            SourcesFunctions(runtime.read, runtime.save, None),
        ),
    )
    monkeypatch.setattr(plugin_sources, "store_trigger_state", runtime.store)
    return runtime


@pytest.fixture
async def concurrent_saves(monkeypatch) -> SimpleNamespace:
    """Model separate transactions sharing a database lock and committed state."""
    run = SimpleNamespace(
        lock=asyncio.Lock(),
        state={},
        revision=0,
        entered=asyncio.Event(),
        second_attempt=asyncio.Event(),
        release=Event(),
        seen=[],
        sessions=[],
        provider_error=None,
        commit_error=None,
        commit_entered=asyncio.Event(),
        release_commit=asyncio.Event(),
    )
    loop = asyncio.get_running_loop()
    run.release_commit.set()

    def session(number):
        """Stage state privately and release the advisory lock only on settlement."""
        current = _session([])
        current.pending = {}
        current.pending_revision = None
        current.holds_lock = False
        run.sessions.append(current)

        async def execute(statement, parameters=None):
            """Emulate transaction locks and the trigger-state SQL boundary."""
            sql = str(statement.compile(dialect=postgresql.dialect()))
            if number == 2:
                run.second_attempt.set()
            if "pg_try_advisory_xact_lock" in sql:
                assert parameters == {"scope": "plugin-sources-save:alert-triage"}
                if run.lock.locked():
                    return MagicMock(scalar_one=lambda: False)
                await run.lock.acquire()
                current.holds_lock = True
                return MagicMock(scalar_one=lambda: True)
            if "pg_advisory_xact_lock" in sql:
                assert parameters == {"scope": "plugin-sources-save:alert-triage"}
                await run.lock.acquire()
                current.holds_lock = True
            elif "SELECT" in sql:
                return MagicMock(
                    all=lambda: [
                        (key, value, datetime.now(UTC))
                        for key, value in run.state.items()
                    ]
                )
            else:
                params = statement.compile(dialect=postgresql.dialect()).params
                current.pending[params["key"]] = params["value"]
            return MagicMock()

        async def revision(statement):
            """Stage the display revision until its Save commits."""
            current.pending_revision = run.revision + 1
            return current.pending_revision

        async def settle(commit):
            """Publish staged state only at commit and free this transaction's lock."""
            if commit:
                run.state.update(current.pending)
                if current.pending_revision is not None:
                    run.revision = current.pending_revision
            current.pending.clear()
            current.pending_revision = None
            if current.holds_lock:
                current.holds_lock = False
                run.lock.release()

        async def commit():
            """Commit this transaction's staged state."""
            if number == 1 and current.pending:
                run.commit_entered.set()
                await run.release_commit.wait()
                if run.commit_error is not None:
                    raise run.commit_error
            await settle(True)

        async def rollback():
            """Discard this transaction's staged state."""
            await settle(False)

        current.execute = AsyncMock(side_effect=execute)
        current.scalar.side_effect = revision
        current.commit.side_effect = commit
        current.rollback.side_effect = rollback
        return current

    def save(context, rows):
        """Block the first external write until the test releases its barrier."""
        address = rows[0]["address"]
        run.seen.append((address, {k: v.value for k, v in context.state.items()}))
        if address == "first":
            loop.call_soon_threadsafe(run.entered.set)
            assert run.release.wait(0.5), "test did not release the provider"
            if run.provider_error is not None:
                raise run.provider_error
        return SourcesSaved({"saved": address}, SourcesView(()))

    run.session = session
    monkeypatch.setattr(
        router,
        "_found",
        lambda name: (_FOUND, SourcesFunctions(MagicMock(), save, None)),
    )
    return run


@pytest.mark.anyio
async def test_source_save_retry_reads_committed_state(
    concurrent_saves,
) -> None:
    """An explicit retry after a busy Save reads the holder's committed state."""
    run = concurrent_saves
    first = asyncio.create_task(
        router.save_sources(
            _FOUND.name,
            router.SourcesWrite(rows=[{"address": "first"}]),
            MagicMock(),
            run.session(1),
            MagicMock(),
        )
    )
    try:
        await asyncio.wait_for(run.entered.wait(), 0.5)
        with pytest.raises(HTTPException) as refused:
            await router.save_sources(
                _FOUND.name,
                router.SourcesWrite(rows=[{"address": "second"}]),
                MagicMock(),
                run.session(2),
                MagicMock(),
            )
        assert refused.value.status_code == 409
        assert run.seen == [("first", {})]
        assert run.sessions[0].commit.await_count == 0
    finally:
        run.release.set()
        results = await asyncio.gather(first, return_exceptions=True)
    assert not isinstance(results[0], BaseException)
    assert results[0].revision == 1

    retry = await router.save_sources(
        _FOUND.name,
        router.SourcesWrite(rows=[{"address": "second"}]),
        MagicMock(),
        run.session(3),
        MagicMock(),
    )

    assert retry.revision == 2
    assert run.seen == [("first", {}), ("second", {"saved": "first"})]
    assert run.state == {"saved": "second"}
    assert not run.lock.locked()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "outcome",
    ["provider-failure", "commit-failure", "cancel-provider", "cancel-commit"],
)
async def test_interrupted_save_settles_before_next_provider_write(
    concurrent_saves,
    outcome,
) -> None:
    """Failure rolls back and cancellation drains provider work before retry."""
    run = concurrent_saves
    if outcome == "provider-failure":
        run.provider_error = SourceError("address", "provider refused")
    if outcome == "commit-failure":
        run.commit_error = RuntimeError("commit refused")
    if outcome == "cancel-commit":
        run.release_commit.clear()
    first = asyncio.create_task(
        router.save_sources(
            _FOUND.name,
            router.SourcesWrite(rows=[{"address": "first"}]),
            MagicMock(),
            run.session(1),
            MagicMock(),
        )
    )
    try:
        await asyncio.wait_for(run.entered.wait(), 0.5)
        if outcome == "cancel-commit":
            run.release.set()
            await asyncio.wait_for(run.commit_entered.wait(), 0.5)
        if outcome.startswith("cancel"):
            for _ in range(2):
                first.cancel()
                delivered = asyncio.Event()
                asyncio.get_running_loop().call_soon(delivered.set)
                await delivered.wait()
            assert not first.done()
        with pytest.raises(HTTPException) as refused:
            await router.save_sources(
                _FOUND.name,
                router.SourcesWrite(rows=[{"address": "second"}]),
                MagicMock(),
                run.session(2),
                MagicMock(),
            )
        assert refused.value.status_code == 409
        run.sessions[1].rollback.assert_awaited_once()
        assert run.seen == [("first", {})]
        assert run.lock.locked()
    finally:
        run.release.set()
        run.release_commit.set()
        results = await asyncio.gather(first, return_exceptions=True)
    if outcome.startswith("cancel"):
        assert isinstance(results[0], asyncio.CancelledError)
        assert run.state == {"saved": "first"}
        assert run.sessions[0].commit.await_count == 1
    else:
        if outcome == "provider-failure":
            assert isinstance(results[0], HTTPException)
            assert results[0].status_code == 422
        else:
            assert isinstance(results[0], RuntimeError)
        assert run.state == {}
        assert run.sessions[0].rollback.await_count >= 1
    assert not run.lock.locked()

    retry = await router.save_sources(
        _FOUND.name,
        router.SourcesWrite(rows=[{"address": "second"}]),
        MagicMock(),
        run.session(3),
        MagicMock(),
    )

    assert retry.revision == (2 if outcome.startswith("cancel") else 1)
    assert run.seen[1] == (
        "second",
        {"saved": "first"} if outcome.startswith("cancel") else {},
    )
    assert run.state == {"saved": "second"}
    assert not run.lock.locked()


@pytest.mark.anyio
async def test_busy_source_save_returns_conflict_without_provider_work(
    concurrent_saves,
) -> None:
    """A competing Save returns 409 and rolls back before its holder finishes."""
    run = concurrent_saves
    first = asyncio.create_task(
        router.save_sources(
            _FOUND.name,
            router.SourcesWrite(rows=[{"address": "first"}]),
            MagicMock(),
            run.session(1),
            MagicMock(),
        )
    )
    second = None
    try:
        await asyncio.wait_for(run.entered.wait(), 0.5)
        second = asyncio.create_task(
            router.save_sources(
                _FOUND.name,
                router.SourcesWrite(rows=[{"address": "second"}]),
                MagicMock(),
                run.session(2),
                MagicMock(),
            )
        )
        await asyncio.wait_for(run.second_attempt.wait(), 0.5)
        with pytest.raises(HTTPException) as refused:
            await asyncio.wait_for(second, 0.1)
        assert refused.value.status_code == 409
        assert refused.value.detail == "Another source save is in progress. Try again."
        assert run.seen == [("first", {})]
        run.sessions[1].rollback.assert_awaited_once()
        run.sessions[1].commit.assert_not_awaited()
        run.sessions[1].scalar.assert_not_awaited()
        assert run.sessions[1].execute.await_count == 1
        assert run.sessions[1].pending == {}
        assert not run.sessions[1].holds_lock
        assert run.lock.locked()
    finally:
        run.release.set()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )
    assert run.state == {"saved": "first"}
    assert not run.lock.locked()


def test_source_view_excludes_private_values_and_provider_errors() -> None:
    """Only declared form values and provider-approved details reach the replica."""
    view = SourcesView(
        (
            SourceRow(
                {
                    "address": "alerts@example.com",
                    "sites": ["example.com"],
                    "merged_is_handled": True,
                    "refresh_token": "credential-canary",
                    "label": {"access_token": "credential-canary"},
                },
                (
                    SourceCheck(
                        "label",
                        False,
                        "credential-canary",
                        display_detail="missing in Gmail",
                    ),
                    SourceCheck("filter", True),
                    SourceCheck(
                        "mail",
                        True,
                        "A useful subject",
                        display_detail="A useful subject",
                    ),
                    SourceCheck(
                        "sign-in",
                        False,
                        "credential-canary",
                        display_detail="Sign in again to check this source.",
                    ),
                    SourceCheck("private-state-check", False, "credential-canary"),
                ),
            ),
        ),
        needs_sign_in=True,
    )

    shown = plugin_sources.source_view(_FOUND, view)

    assert len(shown.rows) == 1 and shown.needs_sign_in and shown.sign_in
    assert shown.rows[0].values == {
        "address": "alerts@example.com",
        "sites": ["example.com"],
        "merged_is_handled": True,
    }
    assert [(check.name, check.ok, check.detail) for check in shown.rows[0].checks] == [
        ("label", False, "missing in Gmail"),
        ("filter", True, ""),
        ("mail", True, "A useful subject"),
        ("sign-in", False, "Sign in again to check this source."),
        ("private-state-check", False, ""),
    ]
    assert "credential-canary" not in shown.model_dump_json()


def test_source_view_publishes_another_providers_checks_and_safe_detail() -> None:
    """A provider owns its check names and opts safe text into the replica."""
    found = replace(
        _FOUND, manifest=_FOUND.manifest.model_copy(update={"name": "webhook-source"})
    )
    token = "ghp_" + "A1b2C3d4" * 5
    shown = plugin_sources.source_view(
        found,
        SourcesView(
            (
                SourceRow(
                    {"address": "https://example.com", "private": "state-canary"},
                    (
                        SourceCheck(
                            "webhook",
                            False,
                            "raw-provider-error",
                            display_detail=f"Webhook needs permission {token}",
                        ),
                        SourceCheck("subscription", True, "private-provider-state"),
                    ),
                ),
            )
        ),
    )

    assert [(check.name, check.ok) for check in shown.rows[0].checks] == [
        ("webhook", False),
        ("subscription", True),
    ]
    assert shown.rows[0].checks[0].detail.startswith("Webhook needs permission ")
    assert "redacted" in shown.rows[0].checks[0].detail
    assert shown.rows[0].checks[1].detail == ""
    assert all(
        private not in shown.model_dump_json()
        for private in (
            token,
            "raw-provider-error",
            "private-provider-state",
            "state-canary",
        )
    )


@pytest.mark.anyio
async def test_recheck_observes_once_then_rejects_a_stale_revision(
    source_runtime,
) -> None:
    """A late provider answer cannot overwrite a newer source save."""
    run = source_runtime
    run.session.scalar.side_effect = [7, None]

    with pytest.raises(HTTPException) as refused:
        await router.recheck_sources(_FOUND.name, MagicMock(), run.session, MagicMock())

    assert refused.value.status_code == 409
    run.read.assert_called_once_with(run.context)
    run.session.rollback.assert_awaited_once()
    compiled = run.session.scalar.await_args.args[0].compile(
        dialect=postgresql.dialect()
    )
    assert "plugin_source_displays.revision =" in str(compiled)
    assert 7 in compiled.params.values()


@pytest.mark.anyio
async def test_save_commits_verified_view_and_state_together(source_runtime) -> None:
    """Save reuses its verified view and commits state with the snapshot."""
    run = source_runtime

    async def commit_revision(statement):
        """Return the upsert revision and reject a display-revision read."""
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "SELECT plugin_source_displays.revision" not in sql
        return 5

    run.session.scalar.side_effect = commit_revision
    run.save.return_value = SourcesSaved(
        {"mail-sources": '[{"address":"saved@example.com"}]'},
        SourcesView(
            (
                SourceRow(
                    {"address": "saved@example.com"},
                    (
                        SourceCheck(
                            "mail",
                            True,
                            "Saved subject",
                            display_detail="Saved subject",
                        ),
                    ),
                ),
            )
        ),
    )

    result = await router.save_sources(
        _FOUND.name,
        router.SourcesWrite(rows=[{"address": "saved@example.com"}]),
        MagicMock(),
        run.session,
        MagicMock(),
    )

    assert result.revision == 5 and result.rows[0].checks[0].detail == "Saved subject"
    run.session.scalar.assert_awaited_once()
    run.save.assert_called_once_with(run.context, [{"address": "saved@example.com"}])
    run.read.assert_not_called()
    run.store.assert_awaited_once_with(
        run.session,
        _FOUND.name,
        {"mail-sources": '[{"address":"saved@example.com"}]'},
    )
    run.session.commit.assert_awaited_once()
    run.session.rollback.assert_not_awaited()


@pytest.mark.anyio
async def test_failed_state_write_rolls_back_snapshot(source_runtime) -> None:
    """A failed state write cannot leave a display claiming the save committed."""
    run = source_runtime
    run.store.side_effect = RuntimeError("write refused")

    with pytest.raises(RuntimeError, match="write refused"):
        await plugin_sources.commit_sources(
            run.session,
            _FOUND.name,
            1,
            plugin_sources.SourcesRead(rows=[]),
            {"mail-sources": "[]"},
        )

    run.session.rollback.assert_awaited_once()
    run.session.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_save_after_an_observation_advances_the_current_revision(
    source_runtime,
) -> None:
    """A read-only Recheck cannot make an in-flight provider-changing Save stale."""
    run = source_runtime
    run.session.scalar.side_effect = [9]

    result = await plugin_sources.commit_sources(
        run.session,
        _FOUND.name,
        7,
        plugin_sources.SourcesRead(rows=[]),
        {"mail-sources": "[]"},
    )

    sql = str(
        run.session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    )
    assert "ON CONFLICT (plugin) DO UPDATE" in sql
    assert "revision = (plugin_source_displays.revision +" in sql and "WHERE" not in sql
    assert result is not None and result.revision == 9


@pytest.mark.anyio
async def test_bootstrap_failure_does_not_block_other_plugins(
    monkeypatch, caplog
) -> None:
    """A failed provider leaves its row missing and other plugins available."""
    monkeypatch.setattr(plugin_sources, "load_plugins", lambda root: [_FOUND, _FOUND])
    monkeypatch.setattr(plugin_sources, "plugins_root", lambda: MagicMock())
    monkeypatch.setattr(plugin_sources, "load_sources", lambda found: MagicMock())
    observe = AsyncMock(side_effect=[RuntimeError("credential-canary"), None])
    monkeypatch.setattr(plugin_sources, "observe_sources", observe)
    session = MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))

    await plugin_sources.publish_plugin_sources(
        MagicMock(return_value=session), MagicMock()
    )

    assert observe.await_count == 2
    assert all(call.kwargs == {"bootstrap": True} for call in observe.await_args_list)
    assert "credential-canary" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("revision", [None, 6])
async def test_bootstrap_never_replaces_a_saved_snapshot(
    source_runtime, revision
) -> None:
    """Existing rows skip provider reads and concurrent inserts win."""
    run = source_runtime
    run.session.scalar.side_effect = [revision, None]

    result = await plugin_sources.observe_sources(
        run.session,
        MagicMock(),
        _FOUND,
        SourcesFunctions(run.read, run.save, None),
        bootstrap=True,
    )

    assert result is None
    if revision is None:
        run.read.assert_called_once_with(run.context)
        sql = str(
            run.session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
        )
        assert "ON CONFLICT (plugin) DO NOTHING" in sql
        run.session.rollback.assert_awaited_once()
    else:
        run.read.assert_not_called()
        assert run.session.scalar.await_count == 1


@pytest.mark.anyio
async def test_provider_read_runs_after_capture_releases_the_transaction() -> None:
    """Provider I/O runs after the state read releases its transaction."""
    session = _session([2, 3])
    session.execute = AsyncMock(return_value=MagicMock(all=lambda: []))
    services = MagicMock()
    services.settings.gcpbatch.project = "project"
    services.settings.gcpbatch.worker_service_account = "worker"

    def read(context):
        """Observe only after the captured state read has committed."""
        assert context.project == "project" and context.state == {}
        assert session.commit.await_count == 1
        return SourcesView(())

    result = await plugin_sources.observe_sources(
        session,
        services,
        _FOUND,
        SourcesFunctions(read, MagicMock(), None),
    )

    assert result is not None and result.revision == 3
    assert session.commit.await_count == 2 and session.execute.await_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["contributor", "lab", "admin", "dev"])
@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "sources"),
        ("GET", "sources/suggestions"),
        ("PUT", "sources"),
        ("POST", "sources/recheck"),
    ],
)
async def test_real_source_route_authorization(
    source_runtime, role, method, path
) -> None:
    """The real Admin dependency checks every source operation."""
    run = source_runtime
    run.session.execute = AsyncMock(return_value=MagicMock(scalar_one=lambda: True))
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[deps.get_current_user] = lambda: Principal(
        user_id="viewer",
        role=Role(role),
    )
    app.dependency_overrides[deps.get_session] = lambda: run.session
    app.dependency_overrides[deps.get_services] = lambda: MagicMock()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.request(
            method,
            f"/plugin-events/{_FOUND.name}/{path}",
            json={"rows": []} if method == "PUT" else None,
        )

    assert response.status_code == (200 if role in {"admin", "dev"} else 403)
    if role not in {"admin", "dev"}:
        run.read.assert_not_called()
        run.save.assert_not_called()
        run.session.scalar.assert_not_awaited()


def test_mail_detail_scrubs_credential_shapes() -> None:
    """A credential-shaped subject is masked before its display is persisted."""
    token = "ghp_" + "A1b2C3d4" * 5
    result = plugin_sources.source_view(
        _FOUND,
        SourcesView(
            (
                SourceRow(
                    {"address": "alerts@example.com"},
                    (
                        SourceCheck(
                            "mail",
                            True,
                            f"Subject {token}",
                            display_detail=f"Subject {token}",
                        ),
                    ),
                ),
            )
        ),
    )

    assert token not in result.model_dump_json()
    assert "Subject " in result.rows[0].checks[0].detail
    assert "redacted" in result.rows[0].checks[0].detail


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case", ["success", "expired", "failed", "github", "observation-failed", "stale"]
)
async def test_consent_refresh_requires_verified_provider_success(
    monkeypatch, caplog, case
) -> None:
    """Gmail consent refreshes once; failed observations publish no error details."""
    session = MagicMock()
    session.get = AsyncMock(
        return_value=SimpleNamespace(
            updated_at=datetime.now(UTC)
            - (timedelta(hours=1) if case == "expired" else timedelta()),
            value="admin",
        )
    )
    session.delete = AsyncMock()
    session.commit = AsyncMock()
    monkeypatch.setattr(sign_in_router, "_found", lambda name, which: _FOUND)
    monkeypatch.setattr(sign_in_router, "plugin_context", AsyncMock())
    finish = MagicMock(
        side_effect=RuntimeError("synthetic failure") if case == "failed" else None
    )
    monkeypatch.setattr(
        sign_in_router, "load_sign_in", lambda found, which: (MagicMock(), finish)
    )
    monkeypatch.setattr(sign_in_router, "load_renew", lambda found: None)
    observe = AsyncMock(
        return_value=None if case == "stale" else MagicMock(),
        side_effect=RuntimeError("credential-canary")
        if case == "observation-failed"
        else None,
    )
    monkeypatch.setattr(sign_in_router, "observe_sources", observe)
    functions = MagicMock()
    monkeypatch.setattr(sign_in_router, "load_sources", lambda found: functions)
    args = (
        _FOUND.name,
        "github" if case == "github" else "gmail",
        Principal(user_id="admin", role=Role.ADMIN),
        session,
        MagicMock(),
        "code",
        "state",
    )

    if case == "expired":
        with pytest.raises(HTTPException) as refused:
            await sign_in_router._finish(*args)
        assert refused.value.status_code == 400
        finish.assert_not_called()
    else:
        result = await sign_in_router._finish(*args)
        assert result.status_code == (502 if case == "failed" else 200)
        if case in {"observation-failed", "stale"}:
            assert b"finished." in result.body
            assert b"Select Recheck in Settings" in result.body
            assert b"credential-canary" not in result.body
        finish.assert_called_once()
    assert observe.await_count == (
        1 if case in {"success", "observation-failed", "stale"} else 0
    )
    if case == "success":
        assert observe.await_args is not None
        assert observe.await_args.args[2:] == (_FOUND, functions)
    assert "credential-canary" not in caplog.text


def test_source_display_migration_has_one_head_and_matches_the_orm(monkeypatch) -> None:
    """The migration creates the snapshot columns and advances the sole Alembic head."""
    migrations = Path(__file__).parents[1] / "migrations"
    config = Config()
    config.set_main_option("script_location", str(migrations))
    assert ScriptDirectory.from_config(config).get_heads() == ["c83b7a149d52"]
    assert (migrations / "HEAD").read_text().strip() == "c83b7a149d52"
    created, dropped = [], []
    monkeypatch.setattr(
        op,
        "create_table",
        lambda name, *columns: created.append(sa.Table(name, sa.MetaData(), *columns)),
    )
    monkeypatch.setattr(op, "drop_table", lambda name: dropped.append(name))
    migration = run_path(
        str(migrations / "versions/20261203_plugin_source_displays.py")
    )

    migration["upgrade"]()
    sql = str(CreateTable(created[0]).compile(dialect=postgresql.dialect()))
    assert "view JSONB NOT NULL" in sql and "revision BIGINT NOT NULL" in sql
    assert "PRIMARY KEY (plugin)" in sql and "CHECK (revision > 0)" in sql
    assert list(created[0].columns.keys()) == list(
        PluginSourceDisplay.__table__.columns.keys()
    )
    migration["downgrade"]()
    assert dropped == ["plugin_source_displays"]


@pytest.mark.anyio
async def test_legacy_get_preserves_provider_display_details(source_runtime) -> None:
    """Rolling clients still receive their provider's original values and checks."""
    run = source_runtime
    run.read.return_value = SourcesView(
        (
            SourceRow(
                {"address": "alerts@example.com", "label": None},
                (
                    SourceCheck("sign-in", False, "Provider consent detail"),
                    SourceCheck("custom", True, "Provider display detail"),
                ),
            ),
        )
    )

    result = await router.read_sources(
        _FOUND.name, MagicMock(), run.session, MagicMock()
    )

    assert result.rows[0].values == {"address": "alerts@example.com", "label": None}
    assert [(check.name, check.detail) for check in result.rows[0].checks] == [
        ("sign-in", "Provider consent detail"),
        ("custom", "Provider display detail"),
    ]
