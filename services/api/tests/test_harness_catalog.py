"""The stored harness catalog: why each view has no source here, and a release step
that writes only rows whose digest moved, against a mocked session."""

from __future__ import annotations

import importlib
import logging
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api import deps
from ge_api.routers import agents
from ge_api.services import agent_catalog, harness_sources
from ge_api.services import harness_catalog as catalog
from ge_api.services.harness_sources import item_location
from ge_api.settings import ApiSettings
from ge_core.agent_catalog import AgentCatalog, AgentCatalogItem
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

_HUGGING_FACE = "https://huggingface.co/datasets/example/source"


def _item(name: str, **changes: Any) -> AgentCatalogItem:
    """A maintained benchmark harness on GitHub, unless *changes* say otherwise."""
    fields: dict[str, Any] = {
        "id": name,
        "name": name,
        "family": "Benchmark",
        "origin": "benchmark_native",
        "description": "",
        "upstream_url": f"https://github.com/example/{name}",
        "upstream_revision": "",
        "source_paths": [],
        "license": "MIT",
        "benchmark_ids": [],
        "status": "discovered",
        "blockers": [],
        "runtime_requirements": [],
        "evidence": [],
        "docs_path": "docs/harness.md",
    }
    return AgentCatalogItem(**{**fields, **changes})


def _build(monkeypatch: pytest.MonkeyPatch, items: list[AgentCatalogItem]) -> None:
    """Make the installed catalog *items*, from a discovery that loaded every agent."""
    monkeypatch.setattr(
        catalog, "list_agent_catalog", lambda: AgentCatalog(items=items)
    )
    monkeypatch.setattr(catalog, "native_agent_definitions", lambda: ())
    monkeypatch.setattr(harness_sources, "native_agent_definitions", lambda: ())


def _digests(items: list[AgentCatalogItem]) -> dict[str, str]:
    """The digests an earlier start stored for *items*, in this order."""
    built = catalog.HarnessCatalogRead(
        items=[
            catalog.HarnessCatalogItemRead(
                **item.model_dump(),
                original_unavailable=catalog._unavailable(item, "original"),
                adapter_unavailable=catalog._unavailable(item, "adapter"),
            )
            for item in items
        ]
    )
    rows = [catalog.catalog_row(n, item) for n, item in enumerate(built.items)]
    return {row["id"]: row["digest"] for row in rows}


class _Result:
    """The digest read's answer."""

    def __init__(self, rows: list[tuple[str, str]]) -> None:
        """Hold *rows*."""
        self.rows = rows

    def tuples(self) -> _Result:
        """The same rows, as SQLAlchemy's tuple view returns them."""
        return self

    def all(self) -> list[tuple[str, str]]:
        """Every row."""
        return self.rows


class _Session:
    """One session and transaction that answers the digest read with *stored* and
    records every statement as Postgres SQL with its parameters."""

    def __init__(self, stored: dict[str, str]) -> None:
        """Hold the stored digests."""
        self.stored = stored
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> _Session:
        """Open the session or its transaction."""
        return self

    async def __aexit__(self, *_: object) -> bool:
        """Close it, letting any error through."""
        return False

    def begin(self) -> _Session:
        """The transaction, this same object."""
        return self

    async def execute(self, statement: Any) -> _Result:
        """Record *statement*; a select answers with the stored digests."""
        compiled = statement.compile(dialect=postgresql.dialect())
        self.statements.append((str(compiled), compiled.params))
        rows = list(self.stored.items()) if isinstance(statement, sa.Select) else []
        return _Result(rows)


def test_each_view_records_why_it_has_no_source_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reason is the tree route's own refusal, and a view it serves has none."""
    _build(monkeypatch, [_item("on-github"), _item("hf", upstream_url=_HUGGING_FACE)])
    built = {item.id: item for item in catalog.harness_catalog().items}
    assert built["on-github"].original_unavailable is None
    assert built["on-github"].adapter_unavailable == (
        "No Harbor adapter is available for this harness yet"
    )
    assert (built["hf"].original_unavailable or "").startswith(
        "In-app source browsing currently supports GitHub repositories"
    )
    harbor = _item("claude-code", origin="harbor_native")
    assert (catalog._unavailable(harbor, "original") or "").startswith(
        "Original implementation source is not available here."
    )


@pytest.mark.parametrize(
    "error", [ImportError("No module named 'litellm'"), RuntimeError("no config")]
)
def test_an_agent_whose_module_fails_to_load_records_the_failure(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A Harbor agent whose module raises anything on import stays listed with the
    roster's failure as its reason, and the tree route refuses it as a 404."""
    real = importlib.import_module

    def load(name: str, *args: Any) -> Any:
        """Fail the oracle agent's module as its import would."""
        if name == "harbor.agents.oracle":
            raise error
        return real(name, *args)

    monkeypatch.setattr(importlib, "import_module", load)
    oracle = _item("oracle", origin="harbor_native")
    _build(monkeypatch, [oracle])
    reason = f"{type(error).__name__} while loading the pinned Harbor agent class"
    assert catalog.harness_catalog().items[0].adapter_unavailable == reason
    with pytest.raises(LookupError, match=reason):
        item_location(oracle, "adapter")


_ROSTER_FAILURES = [
    (
        NativeAgentDefinition(
            name="oracle",
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
            error="ImportError while loading the pinned Harbor agent class",
        ),
        "ImportError while loading the pinned Harbor agent class",
    ),
    (
        NativeAgentDefinition(
            name="oracle",
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
            discovery_fallback=True,
        ),
        "Harbor agent discovery used the pinned fallback",
    ),
]


@pytest.mark.parametrize(("definition", "reason"), _ROSTER_FAILURES)
def test_a_class_the_roster_did_not_load_is_not_imported_again(
    monkeypatch: pytest.MonkeyPatch, definition: NativeAgentDefinition, reason: str
) -> None:
    """The roster's reason is the view's, and neither the catalog nor the tree route
    imports the class again outside the roster's LiteLLM context and retry backoff."""
    real = importlib.import_module
    imported: list[str] = []

    def load(name: str, *args: Any) -> Any:
        """Record each Harbor agent module asked for."""
        if name.startswith("harbor.agents."):
            imported.append(name)
        return real(name, *args)

    monkeypatch.setattr(importlib, "import_module", load)
    oracle = _item("oracle", origin="harbor_native")
    _build(monkeypatch, [oracle])
    monkeypatch.setattr(
        harness_sources, "native_agent_definitions", lambda: (definition,)
    )
    assert catalog.harness_catalog().items[0].adapter_unavailable == reason
    with pytest.raises(LookupError, match=reason):
        item_location(oracle, "adapter")
    assert imported == []


class _MemoryHandler(logging.Handler):
    """Collect formatted records that actually reach the root handler."""

    def __init__(self) -> None:
        """Hold every emitted record."""
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Store *record*."""
        self.records.append(record)


@contextmanager
def _capture_under_warning_root():
    """Attach a root handler at WARNING to prove INFO lines still survive."""
    root = logging.getLogger()
    previous = root.level
    handler = _MemoryHandler()
    root.setLevel(logging.WARNING)
    root.addHandler(handler)
    try:
        yield handler.records
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)


def test_publication_has_no_startup_writer_or_retry_loop() -> None:
    """Catalog writes are release-owned: no startup entrypoint or background retry."""
    assert not hasattr(catalog, "start_harness_catalog")
    assert not hasattr(catalog, "START_PASS")
    assert not hasattr(catalog, "retry_beside")
    assert catalog.logger.name == "ge_api.services.harness_catalog"


async def test_an_unchanged_catalog_writes_nothing_and_logs_under_warning_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unchanged release only locks and reads, logging zero writes even under
    the WARNING root."""
    items = [_item("a"), _item("b")]
    _build(monkeypatch, items)
    session = _Session(_digests(items))

    with _capture_under_warning_root() as records:
        published = await catalog.publish_harness_catalog(lambda: session)  # type: ignore[arg-type]

    assert published is True
    assert [sql.split()[0] for sql, _ in session.statements] == ["LOCK", "SELECT"]
    assert [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ] == [("INFO", "harness catalog: 2 entries, 0 written, 0 removed")]


async def test_a_changed_catalog_rewrites_only_moved_rows_and_drops_gone_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edited entry is upserted alone, an unchanged one is left, and an entry no
    longer built is deleted."""
    before = [_item("a"), _item("b"), _item("c")]
    after = [_item("a"), _item("b", description="Edited")]
    _build(monkeypatch, after)
    session = _Session(_digests(before))

    with _capture_under_warning_root() as records:
        published = await catalog.publish_harness_catalog(lambda: session)  # type: ignore[arg-type]

    assert published is True
    (delete, removed), (upsert, written) = session.statements[2:]
    assert delete.startswith("DELETE FROM harness_catalog")
    assert ["c"] in removed.values()
    assert upsert.startswith("INSERT INTO harness_catalog")
    assert "ON CONFLICT (id) DO UPDATE" in upsert
    assert [value for key, value in written.items() if key.startswith("id")] == ["b"]
    assert written["position_m0"] == 1
    assert written["item_m0"]["description"] == "Edited"
    assert [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ] == [("INFO", "harness catalog: 2 entries, 1 written, 1 removed")]


async def test_an_intentional_rollback_restores_older_rows_and_drops_newer_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running an older release image overwrites newer rows with the older catalog
    and removes entries that only existed in the newer release."""
    newer = [_item("a"), _item("b", description="Newer"), _item("only-new")]
    older = [_item("a"), _item("b", description="Older")]
    _build(monkeypatch, older)
    session = _Session(_digests(newer))

    with _capture_under_warning_root() as records:
        published = await catalog.publish_harness_catalog(lambda: session)  # type: ignore[arg-type]

    assert published is True
    (delete, removed), (upsert, written) = session.statements[2:]
    assert delete.startswith("DELETE FROM harness_catalog")
    assert ["only-new"] in removed.values()
    assert upsert.startswith("INSERT INTO harness_catalog")
    assert [value for key, value in written.items() if key.startswith("id")] == ["b"]
    assert written["item_m0"]["description"] == "Older"
    assert [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ] == [("INFO", "harness catalog: 2 entries, 1 written, 1 removed")]


async def test_a_degraded_discovery_keeps_the_stored_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release whose Harbor discovery is degraded warns and leaves prior rows
    untouched without locking or deleting."""
    items = [_item("a")]
    _build(monkeypatch, items)
    failed = NativeAgentDefinition(
        name="claude-code",
        credential_provider=None,
        credential_kinds=(),
        model_catalog_state=ModelCatalogState.UNKNOWN,
        error="ImportError while loading the pinned Harbor agent class",
    )
    monkeypatch.setattr(catalog, "native_agent_definitions", lambda: (failed,))
    session = _Session(_digests(items))

    with _capture_under_warning_root() as records:
        published = await catalog.publish_harness_catalog(lambda: session)  # type: ignore[arg-type]

    assert published is False
    assert session.statements == []
    assert [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ] == [
        (
            "WARNING",
            "harness catalog: Harbor discovery degraded; leaving previous catalog",
        )
    ]


async def test_cli_skips_when_zero_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With Zero disabled, the release CLI does not connect or write and exits 0."""
    get_sessionmaker = AsyncMock()
    dispose = AsyncMock()
    monkeypatch.setattr(catalog, "get_sessionmaker", get_sessionmaker)
    monkeypatch.setattr(catalog, "dispose_engine", dispose)

    with _capture_under_warning_root() as records:
        code = await catalog.publish_from_settings(ApiSettings(zero_enabled=False))

    assert code == 0
    get_sessionmaker.assert_not_called()
    dispose.assert_not_awaited()
    assert [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ] == [("INFO", "harness catalog: skipped (zero disabled)")]


@pytest.mark.parametrize(("published", "expected_code"), [(True, 0), (False, 1)])
async def test_cli_publishes_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch, published: bool, expected_code: int
) -> None:
    """With Zero enabled, the CLI runs one publication, disposes the engine, and
    returns 0 on success or 1 when degraded."""
    sessions = object()
    seen: list[object] = []

    async def publish(given: object) -> bool:
        """Record the sessionmaker and answer with *published*."""
        seen.append(given)
        return published

    dispose = AsyncMock()
    monkeypatch.setattr(catalog, "get_sessionmaker", lambda _: sessions)
    monkeypatch.setattr(catalog, "publish_harness_catalog", publish)
    monkeypatch.setattr(catalog, "dispose_engine", dispose)

    code = await catalog.publish_from_settings(ApiSettings(zero_enabled=True))

    assert code == expected_code
    assert seen == [sessions]
    dispose.assert_awaited_once_with()


async def test_cli_logs_only_exception_class_on_failure_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A database error never leaks DSNs or bound values into logs and exits 1."""

    async def fail(_: object) -> bool:
        """Raise an error carrying sensitive connection and parameter text."""
        raise RuntimeError(
            "postgresql+asyncpg://ge:secret-pass@db/prod params={'token': 'xyz'}"
        )

    dispose = AsyncMock()
    monkeypatch.setattr(catalog, "get_sessionmaker", lambda _: object())
    monkeypatch.setattr(catalog, "publish_harness_catalog", fail)
    monkeypatch.setattr(catalog, "dispose_engine", dispose)

    with _capture_under_warning_root() as records:
        code = await catalog.publish_from_settings(ApiSettings(zero_enabled=True))

    assert code == 1
    dispose.assert_awaited_once_with()
    messages = [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ]
    assert messages == [("WARNING", "harness catalog failed: RuntimeError")]
    assert all("secret-pass" not in msg and "xyz" not in msg for _, msg in messages)


async def test_cli_guards_dispose_engine_failure_without_leaking_or_failing_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error closing the engine logs only its class and preserves a good publish."""

    async def publish(_: object) -> bool:
        """Succeed before cleanup raises."""
        return True

    async def fail_dispose() -> None:
        """Raise an error carrying sensitive text during engine disposal."""
        raise OSError("connector close failed secret-token=abc")

    monkeypatch.setattr(catalog, "get_sessionmaker", lambda _: object())
    monkeypatch.setattr(catalog, "publish_harness_catalog", publish)
    monkeypatch.setattr(catalog, "dispose_engine", fail_dispose)

    with _capture_under_warning_root() as records:
        code = await catalog.publish_from_settings(ApiSettings(zero_enabled=True))

    assert code == 0
    messages = [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ]
    assert messages == [("WARNING", "harness catalog engine close failed: OSError")]
    assert all("secret-token" not in msg and "abc" not in msg for _, msg in messages)


async def test_rest_and_zero_catalog_parity_for_reconciled_native_harnesses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REST /agents/catalog and Zero catalog_row match for reconciled harnesses."""
    import sys
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI

    class _StubAgent:
        """Minimal Harbor agent stub for adapter-view resolution."""

        __module__ = "harbor.agents.installed.stub"

    names = ("fabric", "nemo-agent", "kimi-cli")
    definitions = tuple(
        NativeAgentDefinition(
            name=name,
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
        )
        for name in names
    )
    monkeypatch.setattr(agent_catalog, "native_agent_definitions", lambda: definitions)
    monkeypatch.setattr(
        agent_catalog, "load_agent_catalog", lambda: AgentCatalog(items=[])
    )
    monkeypatch.setattr(
        agent_catalog,
        "harbor_pin",
        lambda: SimpleNamespace(
            url="https://github.com/harbor-framework/harbor",
            commit="0" * 40,
            version="0.28.0",
        ),
    )
    monkeypatch.setattr(
        harness_sources, "native_agent_definitions", lambda: definitions
    )
    # Stub Harbor's factory/agent modules so the test never triggers cold imports.
    agent_map = {name: f"fake_harbor.{name}:Agent" for name in names}
    monkeypatch.setitem(sys.modules, "harbor", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "harbor.agents", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules,
        "harbor.agents.factory",
        SimpleNamespace(AgentFactory=SimpleNamespace(_AGENT_MAP=agent_map)),
    )
    monkeypatch.setitem(sys.modules, "harbor.models", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "harbor.models.agent", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules,
        "harbor.models.agent.name",
        SimpleNamespace(AgentName=lambda value: value),
    )
    real_import = importlib.import_module

    def fake_import(name: str, *args: Any) -> Any:
        """Return the stub module for fake_harbor entries."""
        if name.startswith("fake_harbor."):
            return SimpleNamespace(Agent=_StubAgent)
        return real_import(name, *args)

    monkeypatch.setattr(importlib, "import_module", fake_import)

    app = FastAPI()
    app.include_router(agents.router)
    app.dependency_overrides[deps.get_current_user] = lambda: SimpleNamespace(
        user_id="alice"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/agents/catalog")

    assert response.status_code == 200
    rest_by_id = {item["id"]: item for item in response.json()["items"]}
    built = catalog.harness_catalog()
    zero_by_id = {
        row["id"]: row
        for row in (catalog.catalog_row(n, item) for n, item in enumerate(built.items))
    }

    for name, terms in {
        "fabric": ("Browse and download the original project",),
        "nemo-agent": ("archived", "fabric", "Integration details", "NeMo-Relay"),
        "kimi-cli": ("archived", "kimi-code"),
    }.items():
        rest_item = rest_by_id[name]
        zero_row = zero_by_id[name]
        assert rest_item["original_unavailable"] is None
        assert rest_item["adapter_unavailable"] is None
        assert zero_row["original_unavailable"] is None
        assert zero_row["adapter_unavailable"] is None
        rest_payload = {
            key: value
            for key, value in rest_item.items()
            if key not in {"original_unavailable", "adapter_unavailable"}
        }
        assert zero_row["item"] == rest_payload
        for term in terms:
            assert term in rest_item["description"], (name, term, rest_item)

    assert rest_by_id["fabric"]["status"] == "discovered"
    (fabric_blocker,) = rest_by_id["fabric"]["blockers"]
    assert "needs Harbor's fabric extra" in fabric_blocker
    assert rest_by_id["kimi-cli"]["blockers"] == []
