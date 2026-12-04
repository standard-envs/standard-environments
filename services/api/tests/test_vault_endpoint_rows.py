"""Safe endpoint projection parity and stale rebuild regressions."""

from datetime import UTC, datetime
from uuid import UUID

import pytest

from ge_api.db.tables import ModelEndpoint
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus


def endpoint() -> ModelEndpoint:
    """Make a detached source row in the shape a successful probe writes."""
    return ModelEndpoint(
        endpoint_id=UUID(int=1),
        user_id="owner",
        label="Server",
        access=EndpointAccess.RELAY,
        status=EndpointStatus.CONNECTED,
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
        last_seen_at=datetime.now(UTC),
        anthropic_dialect=False,
        connector_secret_ref="connector-canary",
        upstream_key_secret_ref="upstream-canary",
        models=[],
        slot=None,
    )


def test_display_uses_rest_serializer_without_authority_or_secrets() -> None:
    """Publish only the safe display fields and retain the upstream-key boolean."""
    from ge_api.services.endpoint_reads import endpoint_read
    from ge_api.services.vault_endpoint_rows import endpoint_display

    row = endpoint()
    display = endpoint_display(row)
    expected = endpoint_read(row).model_dump(mode="json")
    for field in (
        "endpoint_id",
        "created_at",
        "status",
        "last_seen_at",
        "revoked_at",
        "label",
    ):
        expected.pop(field)
    assert display == expected
    assert "label" not in display
    assert display["has_upstream_key"] is True
    assert "canary" not in str(display)


def test_models_keep_sampling_studio_facts_order_and_disappearance() -> None:
    """Carry mutable Studio and sampling facts while hiding disappeared models."""
    from ge_api.db.tables import EndpointModel, RelaySlot
    from ge_api.services.vault_endpoint_rows import endpoint_display
    from ge_core.models.self_hosted import ServerKind

    row = endpoint()
    row.server_kind = ServerKind.UNSLOTH_STUDIO
    row.slot = RelaySlot(port=12345)
    model = EndpointModel(
        model_id="z-model",
        display_name="Z",
        gateway_alias="sh-test",
        seen_at=row.created_at,
        loaded=True,
        supports_tools=True,
        supports_reasoning=False,
        quantization_unrecognized=False,
        model_format="gguf",
        quantization="Q4_K_M",
        context_length=8192,
        parallel_slots=2,
        sampling_temperature=0.3,
        requested_load_options={"context_length": 4096, "lanes": 1},
        load_cache_type_kv="q8_0",
        load_llama_extra_args=["--flash-attn"],
    )
    row.models = [
        model,
        EndpointModel(model_id="hidden", disappeared_at=row.created_at),
        EndpointModel(
            model_id="a-model",
            display_name="A",
            gateway_alias="sh-a",
            seen_at=row.created_at,
            quantization_unrecognized=False,
        ),
    ]
    display = endpoint_display(row)
    assert display["relay_port"] == 12345
    assert [item["model_id"] for item in display["models"]] == ["a-model", "z-model"]
    shown = display["models"][1]
    assert shown["sampling"] == {"temperature": 0.3}
    assert shown["loaded"] is True
    assert shown["supports_tools"] is True
    assert shown["quantization"] == "Q4_K_M"
    assert shown["load_options"]["requested"]["context_length"] == 4096
    assert shown["load_options"]["settings"] == {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ["--flash-attn"],
    }
    model.loaded, model.sampling_temperature = False, 0.7
    updated = endpoint_display(row)["models"][1]
    assert updated["loaded"] is False
    assert updated["sampling"] == {"temperature": 0.7}


async def test_legacy_studio_prefill_keeps_display_drain_and_rest_list_available(
    monkeypatch,
    caplog,
) -> None:
    """Omit invalid saved prefill while retaining facts and later dirty displays."""
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from pydantic import ValidationError

    from ge_api.db.tables import EndpointModel
    from ge_api.routers import endpoints
    from ge_api.schemas import StudioLoadRequest
    from ge_api.services.studio_control import saved_load_options
    from ge_api.services.vault_endpoint_rows import rebuild_endpoint_displays
    from ge_core.models.self_hosted import ServerKind
    from ge_core.ports.identity import Principal, Role

    legacy, healthy = endpoint(), endpoint()
    healthy.endpoint_id, healthy.label = UUID(int=2), "Healthy"
    legacy_request = {
        "context_length": 4096,
        "lanes": 1,
        "legacy_runtime": "sensitive-legacy-prefill-canary",
    }
    for row, requested in (
        (legacy, legacy_request),
        (healthy, {"context_length": 4096, "lanes": 1}),
    ):
        row.server_kind = ServerKind.UNSLOTH_STUDIO
        row.models = [
            EndpointModel(
                model_id="studio-model",
                display_name="Studio model",
                gateway_alias="sh-test",
                seen_at=row.created_at,
                loaded=True,
                supports_tools=True,
                quantization_unrecognized=False,
                requested_load_options=requested,
                context_length=8192,
                training_context_length=32768,
                parallel_slots=2,
                speculative_decoding=True,
                server_build="studio-build",
                load_cache_type_kv="q8_0",
            )
        ]
    session = AsyncMock()
    session.execute.side_effect = [
        Mock(
            all=Mock(
                return_value=[
                    (legacy.endpoint_id, uuid4()),
                    (healthy.endpoint_id, uuid4()),
                ]
            )
        ),
        Mock(),
        Mock(),
    ]
    session.scalar.side_effect = [legacy, healthy]

    await rebuild_endpoint_displays(session)

    written = [
        call.args[0].compile().params
        for call in session.execute.await_args_list
        if call.args[0].is_update
    ]
    assert all("label" not in write["display"] for write in written)
    assert all(write["dirty_version"] is None for write in written)
    shown = written[0]["display"]["models"][0]
    assert shown["loaded"] is True and shown["supports_tools"] is True
    assert shown["load_options"] == {
        "requested": None,
        "native_context_length": 32768,
        "context_length": 8192,
        "parallel_slots": 2,
        "gguf_variant": None,
        "speculative_decoding": True,
        "server_build": "studio-build",
        "settings": {"cache_type_kv": "q8_0"},
    }
    assert written[1]["display"]["models"][0]["load_options"]["requested"]["lanes"] == 1
    monkeypatch.setattr(
        endpoints, "list_endpoints", AsyncMock(return_value=[legacy, healthy])
    )
    answer = await endpoints.list_user_endpoints(
        Principal(user_id="owner", role=Role.CONTRIBUTOR),
        AsyncMock(),
        include_revoked=False,
    )
    assert [row.label for row in answer] == ["Server", "Healthy"]
    assert answer[0].models[0].load_options is not None
    assert answer[0].models[0].load_options.requested is None
    assert "sensitive-legacy-prefill-canary" not in caplog.text
    assert "sensitive-legacy-prefill-canary" not in str(written)
    with pytest.raises(ValidationError):
        StudioLoadRequest.model_validate(legacy_request)
    with pytest.raises(ValidationError):
        saved_load_options(legacy_request)


async def test_list_rest_still_uses_same_safe_wire_answer(monkeypatch) -> None:
    """The existing route retains the liveness columns that Zero overlays separately."""
    from unittest.mock import AsyncMock

    from ge_api.routers import endpoints
    from ge_core.ports.identity import Principal, Role

    row = endpoint()
    monkeypatch.setattr(endpoints, "list_endpoints", AsyncMock(return_value=[row]))
    answer = await endpoints.list_user_endpoints(
        Principal(user_id="owner", role=Role.CONTRIBUTOR),
        AsyncMock(),
        include_revoked=False,
    )
    assert len(answer) == 1
    assert answer[0].label == "Server"
    assert answer[0].status == EndpointStatus.CONNECTED
    assert answer[0].last_seen_at == row.last_seen_at
    assert answer[0].has_upstream_key is True


@pytest.mark.parametrize(
    "transition", ["clean", "newer", "owner", "revoked", "deleted"]
)
async def test_rebuild_cas_preserves_newer_changes_and_deletion(
    transition: str,
) -> None:
    """A stale build cannot replace transferred, revoked or deleted rows."""
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from sqlalchemy.orm.evaluator import _EvaluatorCompiler

    from ge_api.db.tables import VaultEndpointRow
    from ge_api.services.vault_endpoint_rows import rebuild_endpoint_displays

    row = endpoint()
    version = uuid4()
    stored = VaultEndpointRow(
        endpoint_id=row.endpoint_id,
        user_id=row.user_id,
        dirty_version=version,
        display=None,
    )
    writes = []
    session = AsyncMock()

    async def execute(statement):
        """Apply the actual CAS predicate to the concurrently changed stored row."""
        if statement.is_select:
            return Mock(all=Mock(return_value=[(row.endpoint_id, version)]))
        predicate = _EvaluatorCompiler(VaultEndpointRow).process(statement.whereclause)
        if transition != "deleted" and predicate(stored):
            writes.append(statement.compile().params)
            stored.display = statement.compile().params["display"]
        return Mock()

    async def source(_statement):
        """Deliver an old source after an independent committed transition."""
        if transition in {"newer", "owner", "revoked"}:
            stored.dirty_version = uuid4()
        return row

    session.execute.side_effect, session.scalar.side_effect = execute, source
    await rebuild_endpoint_displays(session)
    if transition == "clean":
        assert len(writes) == 1
        assert stored.display is not None
        assert "label" not in stored.display
        assert writes[0]["dirty_version"] is None
    else:
        assert writes == []
        assert stored.display is None
    statements = [call.args[0] for call in session.execute.await_args_list]
    assert all(
        not getattr(statement, "_for_update_arg", None) for statement in statements
    )


async def test_revoked_source_race_skips_display_and_continues_live_rebuild() -> None:
    """Skip a source revoked after the dirty scan and publish the next live row."""
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from ge_api.services.endpoint_reads import endpoint_read
    from ge_api.services.vault_endpoint_rows import rebuild_endpoint_displays

    row = endpoint()
    row.revoked_at = row.created_at
    row.status = EndpointStatus.REVOKED
    live = endpoint()
    live.endpoint_id, live.label = UUID(int=2), "Live"
    session = AsyncMock()
    session.execute.return_value = Mock(
        all=Mock(
            return_value=[
                (row.endpoint_id, uuid4()),
                (live.endpoint_id, uuid4()),
            ]
        )
    )
    session.scalar.side_effect = [row, live]
    await rebuild_endpoint_displays(session)
    writes = [
        call.args[0].compile().params
        for call in session.execute.await_args_list
        if call.args[0].is_update
    ]
    assert [write["endpoint_id_1"] for write in writes] == [live.endpoint_id]
    assert "label" not in writes[0]["display"]
    assert writes[0]["dirty_version"] is None
    history = endpoint_read(row)
    assert history.endpoint_id == row.endpoint_id
    assert history.status is EndpointStatus.REVOKED
    assert history.label == "Server"


@pytest.fixture
def migration_upgrade(monkeypatch):
    """Capture the migration's generated SQL without connecting to a database."""
    import importlib.util
    from pathlib import Path
    from unittest.mock import Mock

    spec = importlib.util.spec_from_file_location(
        "vault_endpoint_migration",
        Path(__file__).parents[1]
        / "migrations"
        / "versions/20261202_vault_endpoint_rows.py",
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    operations = Mock()
    monkeypatch.setattr(migration, "op", operations)
    migration.upgrade()
    return migration, operations


def test_label_migration_keeps_legacy_rebuild_and_restores_parent_function(
    migration_upgrade, monkeypatch
) -> None:
    """Mirror source names while preserving the old display rebuild contract."""
    import importlib.util
    from pathlib import Path
    from unittest.mock import Mock

    import sqlalchemy as sa

    from ge_api.db.tables import VaultEndpointRow

    _, original_operations = migration_upgrade
    original_sql = next(
        str(call.args[0])
        for call in original_operations.execute.call_args_list
        if "CREATE FUNCTION vault_endpoint_changed()" in str(call.args[0])
    ).split("CREATE TRIGGER vault_endpoint_insert", 1)[0]
    original_function = " ".join(original_sql.split()).replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    )
    spec = importlib.util.spec_from_file_location(
        "vault_endpoint_label_migration",
        Path(__file__).parents[1]
        / "migrations/versions/20261203_vault_endpoint_label.py",
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    operations = Mock()
    monkeypatch.setattr(migration, "op", operations)

    migration.upgrade()

    table, column = operations.add_column.call_args.args
    assert table == "vault_endpoint_rows" and column.name == "label"
    assert isinstance(column.type, sa.Text)
    backfill, forward = [
        " ".join(str(call.args[0]).split())
        for call in operations.execute.call_args_list
    ]
    assert backfill == (
        "UPDATE vault_endpoint_rows AS target SET label = source.label "
        "FROM model_endpoints AS source "
        "WHERE target.endpoint_id = source.endpoint_id "
        "AND target.user_id = source.user_id"
    )
    operations.alter_column.assert_called_once_with(
        "vault_endpoint_rows", "label", nullable=False
    )
    assert (
        forward.replace(", label)", ")")
        .replace(", NEW.label)", ")")
        .replace("label = EXCLUDED.label, ", "")
        == original_function
    )
    assert "dirty_version, label)" in forward
    assert "gen_random_uuid(), NEW.label)" in forward
    assert "label = EXCLUDED.label," in forward
    assert not VaultEndpointRow.__table__.columns["label"].nullable

    migration.downgrade()

    restored = " ".join(str(operations.execute.call_args.args[0]).split())
    assert restored == original_function
    operations.drop_column.assert_called_once_with("vault_endpoint_rows", "label")
    assert operations.mock_calls[-1][0] == "drop_column"


def test_label_only_migration_keeps_the_scalar_and_strips_the_display(
    migration_upgrade, monkeypatch
) -> None:
    """A rename updates the scalar without a rebuild, then the JSON copy is removed."""
    import importlib.util
    from pathlib import Path
    from unittest.mock import Mock

    _, parent_operations = migration_upgrade
    parent_sql = " ".join(
        " ".join(
            str(call.args[0]) for call in parent_operations.execute.call_args_list
        ).split()
    )
    endpoint_update = parent_sql.split("CREATE TRIGGER vault_endpoint_update", 1)[
        1
    ].split("EXECUTE FUNCTION", 1)[0]
    assert "label" in endpoint_update

    spec = importlib.util.spec_from_file_location(
        "vault_endpoint_label_only_migration",
        Path(__file__).parents[1]
        / "migrations/versions/20261204_vault_endpoint_label_only.py",
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    operations = Mock()
    monkeypatch.setattr(migration, "op", operations)

    migration.upgrade()

    forward, guard, strip = [
        " ".join(str(call.args[0]).split())
        for call in operations.execute.call_args_list
    ]
    parent = forward.split("CREATE OR REPLACE FUNCTION vault_endpoint_changed()", 1)[1]
    changed = parent.split("ELSE dirty := ", 1)[1].split("; END IF;", 1)[0]
    assert "OLD.label" not in changed and "NEW.label" not in changed
    assert changed.startswith("ROW(OLD.") and ") IS DISTINCT FROM ROW(NEW." in changed
    assert "IS NOT DISTINCT FROM" not in changed
    for field in (
        "user_id",
        "created_at",
        "revoked_at",
        "access",
        "server_kind",
        "public_url",
        "upstream_key_secret_ref",
        "anthropic_dialect",
        "last_probe_at",
        "probe_reason",
    ):
        assert f"OLD.{field}" in changed
        assert f"NEW.{field}" in changed
    assert "dirty_version, label)" in forward
    assert "gen_random_uuid(), NEW.label)" in forward
    assert "label = EXCLUDED.label," in forward
    assert (
        "dirty_version = CASE WHEN dirty THEN EXCLUDED.dirty_version "
        "ELSE target.dirty_version END" in forward
    )
    assert "IF dirty THEN PERFORM pg_notify" in forward
    inserted = forward.split("IF TG_OP = 'INSERT' THEN", 1)[1].split("ELSE", 1)[0]
    assert "dirty := true" in inserted
    revoked = forward.split("IF NEW.revoked_at IS NOT NULL THEN", 1)[1].split(
        "END IF;", 1
    )[0]
    assert (
        "DELETE FROM vault_endpoint_rows WHERE endpoint_id = NEW.endpoint_id" in revoked
    )
    assert "RETURN NEW" in revoked
    assert strip == (
        "UPDATE vault_endpoint_rows SET display = display - 'label' "
        "WHERE display ? 'label'"
    )
    assert "CREATE FUNCTION vault_endpoint_display_without_label()" in guard
    assert "NEW.display := NEW.display - 'label'" in guard
    assert "BEFORE INSERT OR UPDATE OF display ON vault_endpoint_rows" in guard
    assert "FOR EACH ROW WHEN (NEW.display ? 'label')" in guard
    assert "EXECUTE FUNCTION vault_endpoint_display_without_label();" in guard
    assert (
        "display = CASE WHEN target.user_id IS DISTINCT FROM EXCLUDED.user_id "
        "THEN NULL ELSE target.display END" in forward
    )

    migration.downgrade()

    label_spec = importlib.util.spec_from_file_location(
        "vault_endpoint_label_migration",
        Path(__file__).parents[1]
        / "migrations/versions/20261203_vault_endpoint_label.py",
    )
    assert label_spec is not None and label_spec.loader is not None
    label_migration = importlib.util.module_from_spec(label_spec)
    label_spec.loader.exec_module(label_migration)
    dropped_trigger, dropped_function, restored, repopulate = [
        " ".join(str(call.args[0]).split())
        for call in operations.execute.call_args_list[-4:]
    ]
    assert dropped_trigger == (
        "DROP TRIGGER vault_endpoint_display_without_label ON vault_endpoint_rows"
    )
    assert dropped_function == ("DROP FUNCTION vault_endpoint_display_without_label()")
    assert restored == " ".join(
        label_migration._endpoint_function(with_label=True).split()
    )
    assert repopulate == (
        "UPDATE vault_endpoint_rows SET display = display || "
        "jsonb_build_object('label', label) WHERE display IS NOT NULL "
        "AND NOT (display ? 'label')"
    )


def test_migration_stubs_and_trigger_dependency_contract(migration_upgrade) -> None:
    """Keep heartbeat churn out and cover every stored serializer dependency."""
    from ge_api.db.tables import EndpointModel

    migration, operations = migration_upgrade

    assert set(migration._MODEL_FIELDS) == set(
        EndpointModel.__table__.columns.keys()
    ) - {
        "legacy_gateway_alias",
        "rejected_quantization_digest",
        "copied_over_budget",
        "gateway_detached_at",
    }
    sql = "\n".join(str(call.args[0]) for call in operations.execute.call_args_list)
    endpoint_update = sql.split("CREATE TRIGGER vault_endpoint_update", 1)[1].split(
        "EXECUTE FUNCTION", 1
    )[0]
    assert "last_seen_at" not in endpoint_update
    for field in ("status", "user_id", "revoked_at", "server_kind", "last_probe_at"):
        assert field in endpoint_update
    for field in (
        "sampling_temperature",
        "sampling_reasoning",
        "reasoning_always_on",
        "requested_load_options",
        "load_llama_extra_args",
        "loaded",
        "supports_tools",
        "disappeared_at",
        "quantization_unrecognized",
        "judge_certified_at",
    ):
        assert f"OLD.{field}" in sql
    assert "THEN NULL ELSE NEW.last_seen_at" in sql
    assert "WHERE endpoint_id IN (OLD.endpoint_id, NEW.endpoint_id)" in sql
    assert "INSERT INTO vault_endpoint_rows" in str(
        operations.execute.call_args.args[0]
    )
    assert "gen_random_uuid()" in str(operations.execute.call_args.args[0])
    assert "FROM model_endpoints WHERE revoked_at IS NULL" in " ".join(
        str(operations.execute.call_args.args[0]).split()
    )


async def test_event_worker_drains_on_start_reconnect_and_event_without_timer(
    monkeypatch,
) -> None:
    """Recover dirty rows after listener loss and wait indefinitely between events."""
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import vault_endpoint_rows as displays
    from ge_api.services.worker_wakes import WorkerWakes

    wakes, stop = WorkerWakes(), asyncio.Event()
    wakes.resync()
    session = AsyncMock()
    session.__aenter__.return_value = session
    rebuild = AsyncMock()
    waits: list[None] = []

    async def wait(changed, _stop, delay):
        """Deliver reconnect and committed wake signals to the real consumer loop."""
        assert delay is None
        waits.append(delay)
        if len(waits) == 1:
            wakes.disconnect()
        elif len(waits) == 2:
            wakes.resync()
        elif len(waits) == 3:
            wakes.receive(
                None, 0, "ge_worker_queues", displays.ENDPOINT_DISPLAY_SUBJECT
            )
        else:
            stop.set()
        assert changed.is_set() or stop.is_set()

    monkeypatch.setattr(displays, "worker_wakes", wakes)
    monkeypatch.setattr(displays, "rebuild_endpoint_displays", rebuild)
    monkeypatch.setattr(displays, "wait_for_change", wait)
    await displays.vault_endpoint_rows(Mock(return_value=session), stop)
    assert rebuild.await_count == 3
    assert waits == [None, None, None, None]


@pytest.mark.parametrize("failure", ["database", "serialization"])
async def test_event_worker_retries_failed_build_without_another_wake(
    monkeypatch,
    failure: str,
) -> None:
    """Keep a failed version dirty, back off once, then publish a successful retry."""
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from ge_api.db.tables import VaultEndpointRow
    from ge_api.services import vault_endpoint_rows as displays
    from ge_api.services.worker_wakes import WorkerWakes

    source, version = endpoint(), uuid4()
    stored = VaultEndpointRow(
        endpoint_id=source.endpoint_id,
        dirty_version=version,
        display=None,
    )
    wakes, stop = WorkerWakes(), asyncio.Event()
    wakes.resync()
    sessions = [AsyncMock(), AsyncMock()]
    for session in sessions:
        session.__aenter__.return_value = session
        session.scalar.return_value = source
    pending = Mock(all=Mock(return_value=[(source.endpoint_id, version)]))
    sessions[0].execute.side_effect = (
        OSError("database unavailable") if failure == "database" else [pending]
    )

    async def execute(statement):
        """Persist the successful retry's actual serialized payload and clean marker."""
        if statement.is_select:
            return pending
        parameters = statement.compile().params
        assert parameters["dirty_version_1"] == version
        stored.display = parameters["display"]
        stored.dirty_version = parameters["dirty_version"]
        return Mock()

    sessions[1].execute.side_effect = execute
    serialize = displays.endpoint_display
    if failure == "serialization":
        attempts = 0

        def fail_once(row):
            """Fail the first real build before any projection UPDATE is issued."""
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ValueError("invalid model display")
            return serialize(row)

        monkeypatch.setattr(displays, "endpoint_display", fail_once)

    async def backoff(_stop, seconds):
        """Observe the durable failed version before the retry can start."""
        assert seconds == displays.FIRST_BACKOFF_SECONDS
        assert stored.dirty_version == version
        assert stored.display is None
        assert sessions[0].__aexit__.await_count == 1
        assert sessions[0].execute.await_count == 1

    async def idle(_changed, _stop, delay):
        """Stop only after the successful pass reaches an event-only idle wait."""
        assert delay is None
        assert stored.dirty_version is None
        assert stored.display is not None and "label" not in stored.display
        stop.set()

    rest, wait = AsyncMock(side_effect=backoff), AsyncMock(side_effect=idle)
    factory = Mock(side_effect=sessions)
    monkeypatch.setattr(displays, "worker_wakes", wakes)
    monkeypatch.setattr(displays, "rest", rest)
    monkeypatch.setattr(displays, "wait_for_change", wait)
    await displays.vault_endpoint_rows(factory, stop)
    rest.assert_awaited_once_with(stop, displays.FIRST_BACKOFF_SECONDS)
    wait.assert_awaited_once()
    assert factory.call_count == 2
    sessions[1].commit.assert_awaited()


def assert_parent_dirty_wake_sql(sql: str) -> None:
    """Require display-input changes to advance the version and wake its consumer."""
    parent = sql.split("CREATE FUNCTION vault_endpoint_changed()", 1)[1].split(
        "CREATE FUNCTION vault_endpoint_child_changed()", 1
    )[0]
    assert (
        "BEGIN IF NEW.revoked_at IS NOT NULL THEN DELETE FROM vault_endpoint_rows "
        "WHERE endpoint_id = NEW.endpoint_id; RETURN NEW; END IF; IF TG_OP" in parent
    )
    assert "DELETE FROM model_endpoints" not in parent
    assert "IF TG_OP = 'INSERT' THEN dirty := true;" in parent
    changed = parent.split("ELSE dirty := ", 1)[1].split("; END IF;", 1)[0]
    for field in (
        "user_id",
        "created_at",
        "revoked_at",
        "label",
        "access",
        "server_kind",
        "public_url",
        "upstream_key_secret_ref",
        "anthropic_dialect",
        "last_probe_at",
        "probe_reason",
    ):
        assert f"OLD.{field}" in changed
        assert f"NEW.{field}" in changed
    assert "IS DISTINCT FROM" in changed
    assert "gen_random_uuid()) ON CONFLICT" in parent
    assert (
        "display = CASE WHEN target.user_id IS DISTINCT FROM EXCLUDED.user_id "
        "THEN NULL ELSE target.display END" in parent
    )
    assert (
        "dirty_version = CASE WHEN dirty THEN EXCLUDED.dirty_version "
        "ELSE target.dirty_version END" in parent
    )
    assert (
        "IF dirty THEN PERFORM pg_notify('ge_worker_queues', "
        "'queue:vault-endpoint-rows'); END IF;" in parent
    )
    assert (
        "CREATE TRIGGER vault_endpoint_insert AFTER INSERT ON model_endpoints "
        "FOR EACH ROW EXECUTE FUNCTION vault_endpoint_changed()" in parent
    )
    assert (
        "EXECUTE FUNCTION vault_endpoint_changed();"
        in parent.split("CREATE TRIGGER vault_endpoint_update", 1)[1]
    )


def assert_child_dirty_wake_sql(sql: str) -> None:
    """Require each model and slot event to dirty every affected parent and wake."""
    child = sql.split("CREATE FUNCTION vault_endpoint_child_changed()", 1)[1]
    for clause, target in (
        ("IF TG_OP = 'INSERT' THEN", "= NEW.endpoint_id"),
        ("ELSIF TG_OP = 'DELETE' THEN", "= OLD.endpoint_id"),
        ("ELSE", "IN (OLD.endpoint_id, NEW.endpoint_id)"),
    ):
        branch = child.split(clause, 1)[1].split(";", 1)[0]
        assert (
            "UPDATE vault_endpoint_rows SET dirty_version = gen_random_uuid()" in branch
        )
        assert f"WHERE endpoint_id {target}" in branch
    assert (
        "END IF; PERFORM pg_notify('ge_worker_queues', 'queue:vault-endpoint-rows');"
        in child
    )
    for prefix, table in (("model", "endpoint_models"), ("slot", "relay_slots")):
        for event in ("insert_delete", "update"):
            trigger = child.split(f"CREATE TRIGGER vault_endpoint_{prefix}_{event}", 1)[
                1
            ]
            definition, action = trigger.split("EXECUTE FUNCTION", 1)
            assert f"ON {table}" in definition
            assert action.startswith(" vault_endpoint_child_changed();")
            if event == "insert_delete":
                assert "AFTER INSERT OR DELETE" in definition
            else:
                assert "AFTER UPDATE OF" in definition
                assert "IS DISTINCT FROM" in definition


def test_migration_dirty_versions_and_queue_wakes(migration_upgrade) -> None:
    """Generated parent and child triggers both persist rebuild work before waking."""
    _migration, operations = migration_upgrade
    sql = " ".join(
        " ".join(
            str(call.args[0]) for call in operations.execute.call_args_list
        ).split()
    )
    assert_parent_dirty_wake_sql(sql)
    assert_child_dirty_wake_sql(sql)


def test_dirty_row_index_matches_migration_and_model(migration_upgrade) -> None:
    """Index pending endpoint IDs in both schemas and remove the index on rollback."""
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex

    from ge_api.db.tables import VaultEndpointRow

    migration, operations = migration_upgrade
    name = "ix_vault_endpoint_rows_dirty"
    created = {call.args[0]: call for call in operations.create_index.call_args_list}
    assert name in created
    assert created[name].args == (name, "vault_endpoint_rows", ["endpoint_id"])
    assert str(created[name].kwargs["postgresql_where"]) == "dirty_version IS NOT NULL"
    indexes = {index.name: index for index in VaultEndpointRow.__table__.indexes}
    assert name in indexes
    assert str(CreateIndex(indexes[name]).compile(dialect=postgresql.dialect())) == (
        "CREATE INDEX ix_vault_endpoint_rows_dirty ON vault_endpoint_rows "
        "(endpoint_id) WHERE dirty_version IS NOT NULL"
    )
    migration.downgrade()
    operations.drop_index.assert_any_call(name, table_name="vault_endpoint_rows")
