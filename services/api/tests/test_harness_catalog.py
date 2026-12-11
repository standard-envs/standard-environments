"""The stored harness catalog: why each view has no source here, and an API start that
writes only the rows whose digest moved, against a mocked session."""

from __future__ import annotations

import importlib
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import harness_catalog as catalog
from ge_api.services import harness_sources
from ge_api.services.harness_sources import item_location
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


async def test_a_failed_start_publication_asks_the_retry_to_publish_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start whose write raises is not failed, and hands the start-pass retry an
    attempt that publishes again, since no later path writes the rows."""
    sessions = object()
    published: list[object] = []
    retries: list[tuple[Any, str, Any]] = []

    async def publish(given: object) -> None:
        """Fail the first write, as a database blip at start would."""
        published.append(given)
        if len(published) == 1:
            raise ConnectionError("database unreachable")

    monkeypatch.setattr(catalog, "publish_harness_catalog", publish)
    monkeypatch.setattr(catalog, "retry_beside", lambda *asked: retries.append(asked))
    await catalog.start_harness_catalog(sessions)  # type: ignore[arg-type]
    [(attempt, _, key)] = retries
    assert key == catalog.START_PASS
    await attempt()
    assert published == [sessions, sessions]


async def test_a_published_start_asks_no_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start whose write succeeds arms nothing."""
    retries: list[object] = []

    async def publish(_: object) -> None:
        """Write the catalog."""

    monkeypatch.setattr(catalog, "publish_harness_catalog", publish)
    monkeypatch.setattr(catalog, "retry_beside", lambda *asked: retries.append(asked))
    await catalog.start_harness_catalog(object())  # type: ignore[arg-type]
    assert retries == []


async def test_an_unchanged_catalog_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start whose rows all match the stored digests only locks and reads."""
    items = [_item("a"), _item("b")]
    _build(monkeypatch, items)
    session = _Session(_digests(items))

    await catalog.publish_harness_catalog(lambda: session)  # type: ignore[arg-type]

    assert [sql.split()[0] for sql, _ in session.statements] == ["LOCK", "SELECT"]


async def test_a_changed_catalog_rewrites_only_moved_rows_and_drops_gone_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edited entry is upserted alone, an unchanged one is left, and an entry no
    longer built is deleted."""
    before = [_item("a"), _item("b"), _item("c")]
    after = [_item("a"), _item("b", description="Edited")]
    _build(monkeypatch, after)
    session = _Session(_digests(before))

    await catalog.publish_harness_catalog(lambda: session)  # type: ignore[arg-type]

    (delete, removed), (upsert, written) = session.statements[2:]
    assert delete.startswith("DELETE FROM harness_catalog")
    assert ["c"] in removed.values()
    assert upsert.startswith("INSERT INTO harness_catalog")
    assert "ON CONFLICT (id) DO UPDATE" in upsert
    assert [value for key, value in written.items() if key.startswith("id")] == ["b"]
    assert written["position_m0"] == 1
    assert written["item_m0"]["description"] == "Edited"


async def test_a_degraded_discovery_removes_the_stored_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start whose Harbor agent failed to load stores none of the catalog, so the
    pages read REST, which retries discovery itself, until a confirmed start writes."""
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

    await catalog.publish_harness_catalog(lambda: session)  # type: ignore[arg-type]

    (_, _), (delete, removed) = session.statements
    assert delete == "DELETE FROM harness_catalog"
    assert removed == {}
