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
    for field in ("endpoint_id", "created_at", "status", "last_seen_at", "revoked_at"):
        expected.pop(field)
    assert display == expected
    assert display["label"] == "Server"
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
        assert stored.display["label"] == "Server"
        assert writes[0]["dirty_version"] is None
    else:
        assert writes == []
        assert stored.display is None
    statements = [call.args[0] for call in session.execute.await_args_list]
    assert all(
        not getattr(statement, "_for_update_arg", None) for statement in statements
    )


async def test_revoked_source_never_rebuilds_a_display() -> None:
    """A repair that reads a revoked endpoint clears its payload."""
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from ge_api.services.vault_endpoint_rows import rebuild_endpoint_displays

    row = endpoint()
    row.revoked_at = row.created_at
    session = AsyncMock()
    session.execute.side_effect = [
        Mock(all=Mock(return_value=[(row.endpoint_id, uuid4())])),
        Mock(),
    ]
    session.scalar.return_value = row
    await rebuild_endpoint_displays(session)
    update = session.execute.await_args_list[-1].args[0]
    assert update.compile().params["display"] is None


def test_migration_stubs_and_trigger_dependency_contract(monkeypatch) -> None:
    """Keep heartbeat churn out and cover every stored serializer dependency."""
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
    from ge_api.db.tables import EndpointModel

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
    assert "target.user_id IS DISTINCT FROM EXCLUDED.user_id" in sql
    assert "WHERE endpoint_id IN (OLD.endpoint_id, NEW.endpoint_id)" in sql
    assert "INSERT INTO vault_endpoint_rows" in str(
        operations.execute.call_args.args[0]
    )
    assert "gen_random_uuid()" in str(operations.execute.call_args.args[0])
    assert "FROM model_endpoints" in str(operations.execute.call_args.args[0])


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
