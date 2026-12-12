"""The stored harness catalog: why each view has no source here, and a release step
that writes only rows whose digest moved, against a mocked session."""

from __future__ import annotations

import asyncio
import importlib
import logging
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import harness_catalog as catalog
from ge_api.services import harness_sources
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
    monkeypatch.delenv("GE_HEALTH_TIMEOUT_SECONDS", raising=False)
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
    monkeypatch.delenv("GE_HEALTH_TIMEOUT_SECONDS", raising=False)
    sessions = object()
    seen: list[tuple[object, float | None]] = []

    async def publish(given: object, *, deadline_seconds: float | None = None) -> bool:
        """Record the sessionmaker and deadline and answer with *published*."""
        seen.append((given, deadline_seconds))
        return published

    dispose = AsyncMock()
    monkeypatch.setattr(catalog, "get_sessionmaker", lambda _: sessions)
    monkeypatch.setattr(catalog, "publish_harness_catalog", publish)
    monkeypatch.setattr(catalog, "dispose_engine", dispose)

    code = await catalog.publish_from_settings(ApiSettings(zero_enabled=True))

    assert code == expected_code
    assert seen == [(sessions, None)]
    dispose.assert_awaited_once_with()


async def test_cli_logs_only_exception_class_on_failure_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A database error never leaks DSNs or bound values into logs and exits 1."""
    monkeypatch.delenv("GE_HEALTH_TIMEOUT_SECONDS", raising=False)

    async def fail(_: object, *, deadline_seconds: float | None = None) -> bool:
        """Raise an error carrying sensitive connection and parameter text."""
        raise RuntimeError(
            "postgresql+asyncpg://ge:secret-pass@db/prod params={'token': 'xyz'}"
        )

    dispose = AsyncMock()
    monkeypatch.setattr(catalog, "get_sessionmaker", lambda _: object())
    monkeypatch.setattr(catalog, "publish_harness_catalog", fail)
    monkeypatch.setattr(catalog, "dispose_engine", dispose)

    with _capture_under_warning_root() as records:
        code = await asyncio.wait_for(
            catalog.publish_from_settings(ApiSettings(zero_enabled=True)),
            timeout=1.0,
        )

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
    monkeypatch.delenv("GE_HEALTH_TIMEOUT_SECONDS", raising=False)

    async def publish(_: object, *, deadline_seconds: float | None = None) -> bool:
        """Succeed before cleanup raises."""
        return True

    async def fail_dispose() -> None:
        """Raise an error carrying sensitive text during engine disposal."""
        raise OSError("connector close failed secret-token=abc")

    monkeypatch.setattr(catalog, "get_sessionmaker", lambda _: object())
    monkeypatch.setattr(catalog, "publish_harness_catalog", publish)
    monkeypatch.setattr(catalog, "dispose_engine", fail_dispose)

    with _capture_under_warning_root() as records:
        code = await asyncio.wait_for(
            catalog.publish_from_settings(ApiSettings(zero_enabled=True)),
            timeout=1.0,
        )

    assert code == 0
    messages = [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ]
    assert messages == [("WARNING", "harness catalog engine close failed: OSError")]
    assert all("secret-token" not in msg and "abc" not in msg for _, msg in messages)


async def test_publish_sets_transaction_local_lock_and_statement_timeouts_from_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deadline sets transaction-local lock_timeout and statement_timeout before
    taking LOCK TABLE."""
    items = [_item("a")]
    _build(monkeypatch, items)
    session = _Session(_digests(items))

    published = await catalog.publish_harness_catalog(
        lambda: session,  # type: ignore[arg-type]
        deadline_seconds=30.0,
    )

    assert published is True
    assert [sql.split()[0] for sql, _ in session.statements] == [
        "SELECT",
        "SELECT",
        "LOCK",
        "SELECT",
    ]
    lock_sql, lock_params = session.statements[0]
    stmt_sql, stmt_params = session.statements[1]
    assert "set_config" in lock_sql and "lock_timeout" in lock_params.values()
    assert "set_config" in stmt_sql and "statement_timeout" in stmt_params.values()
    assert True in lock_params.values() and True in stmt_params.values()
    lock_ms = next(
        int(v[:-2])
        for v in lock_params.values()
        if isinstance(v, str) and v.endswith("ms")
    )
    stmt_ms = next(
        int(v[:-2])
        for v in stmt_params.values()
        if isinstance(v, str) and v.endswith("ms")
    )
    assert 1 <= lock_ms <= 30_000
    assert 1 <= stmt_ms <= 30_000


async def test_cli_reads_release_health_timeout_and_aborts_hung_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GE_HEALTH_TIMEOUT_SECONDS bounds a hung publication and exits 1 cleanly."""
    monkeypatch.setenv("GE_HEALTH_TIMEOUT_SECONDS", "0.05")
    seen_deadlines: list[float | None] = []

    async def hang(_: object, *, deadline_seconds: float | None = None) -> bool:
        """Wait forever unless cancelled by the one-shot deadline."""
        seen_deadlines.append(deadline_seconds)
        await asyncio.Future()
        return True

    dispose = AsyncMock()
    monkeypatch.setattr(catalog, "get_sessionmaker", lambda _: object())
    monkeypatch.setattr(catalog, "publish_harness_catalog", hang)
    monkeypatch.setattr(catalog, "dispose_engine", dispose)

    with _capture_under_warning_root() as records:
        code = await asyncio.wait_for(
            catalog.publish_from_settings(ApiSettings(zero_enabled=True)),
            timeout=1.0,
        )

    assert code == 1
    assert seen_deadlines == [0.05]
    dispose.assert_awaited_once_with()
    assert [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ] == [("WARNING", "harness catalog failed: TimeoutError")]


async def test_cli_bounds_hung_dispose_engine_with_release_health_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung engine close is bounded by GE_HEALTH_TIMEOUT_SECONDS and keeps rc 0."""
    monkeypatch.setenv("GE_HEALTH_TIMEOUT_SECONDS", "0.05")

    async def publish(_: object, *, deadline_seconds: float | None = None) -> bool:
        """Succeed before cleanup hangs."""
        return True

    async def hang_dispose() -> None:
        """Hang indefinitely unless bounded by the deadline."""
        await asyncio.Future()

    monkeypatch.setattr(catalog, "get_sessionmaker", lambda _: object())
    monkeypatch.setattr(catalog, "publish_harness_catalog", publish)
    monkeypatch.setattr(catalog, "dispose_engine", hang_dispose)

    with _capture_under_warning_root() as records:
        code = await asyncio.wait_for(
            catalog.publish_from_settings(ApiSettings(zero_enabled=True)),
            timeout=1.0,
        )

    assert code == 0
    assert [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ] == [("WARNING", "harness catalog engine close failed: TimeoutError")]


async def test_cli_rejects_invalid_release_health_timeout_without_leaking_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed GE_HEALTH_TIMEOUT_SECONDS logs only ValueError and exits 1."""
    monkeypatch.setenv("GE_HEALTH_TIMEOUT_SECONDS", "bad-secret-value")
    get_sessionmaker = AsyncMock()
    monkeypatch.setattr(catalog, "get_sessionmaker", get_sessionmaker)

    with _capture_under_warning_root() as records:
        code = await asyncio.wait_for(
            catalog.publish_from_settings(ApiSettings(zero_enabled=True)),
            timeout=1.0,
        )

    assert code == 1
    get_sessionmaker.assert_not_called()
    messages = [
        (r.levelname, r.getMessage())
        for r in records
        if r.name == "ge_api.services.harness_catalog"
    ]
    assert messages == [("WARNING", "harness catalog failed: ValueError")]
    assert all("bad-secret-value" not in msg for _, msg in messages)
