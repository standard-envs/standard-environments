"""A push onto a fork's line keeps the fork's provenance (STA-776)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Task
from ge_api.services import bundles
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role

PARENT = "sha256:" + "a" * 64
PUSHED = "sha256:" + "b" * 64
BENCHMARK = TaskProvenance.BENCHMARK_REFERENCE
CONTRIBUTED = TaskProvenance.CONTRIBUTED


class _Rows(list[Any]):
    """A statement's rows, iterable as a `Result` is and `.tuples()` as one."""

    def tuples(self) -> _Rows:
        """The same rows, as the `Result` method returns them."""
        return self


def _prior(provenance: TaskProvenance, forked_from_digest: str | None) -> Any:
    """The indexer's read of a line's newest version, `newest` in the indexer."""
    return SimpleNamespace(
        org="u1",
        name="t-fork",
        version=1,
        forked_from_digest=forked_from_digest,
        provenance=provenance,
    )


async def _push(
    monkeypatch: pytest.MonkeyPatch,
    prior: Any | None,
    **named: Any,
) -> Task:
    """Index one new digest on `u1/t-fork` after *prior*, and return the row it adds."""

    async def execute(statement: Any) -> _Rows:
        """Answer the indexer's reads: the line's newest row, and no draft or holder."""
        return _Rows([prior] if "tasks.version" in str(statement) and prior else [])

    session = AsyncMock(execute=execute, scalars=AsyncMock(return_value=[]))
    session.scalar = AsyncMock(return_value="u1")
    session.add, session.add_all = Mock(), Mock()
    monkeypatch.setattr(bundles, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(bundles, "org_refusals", AsyncMock(return_value=[None]))
    monkeypatch.setattr(bundles, "_supersede", AsyncMock())
    monkeypatch.setattr(
        bundles,
        "resolve_taxonomies",
        AsyncMock(return_value=[SimpleNamespace(domain=None, category=None)]),
    )
    item = bundles.PreparedBundle(
        metadata=bundles.BundleMetadata(org="u1", name="t-fork", title="T"),
        digest=PUSHED,
        stored=SimpleNamespace(digest=PUSHED, size_bytes=1),  # type: ignore[arg-type]
    )
    (result,) = await bundles.index_prepared_bundles(
        session, Principal(user_id="u1", role=Role.CONTRIBUTOR), [item], **named
    )
    assert result.created
    return result.task


def _written(row: Task, column: str) -> Any:
    """What the INSERT carries for *column*: the value set, else the column default."""
    value = getattr(row, column)
    default: Any = sa.inspect(Task).columns[column].default
    return value if value is not None else default.arg


@pytest.mark.asyncio
async def test_a_push_onto_a_benchmark_fork_line_keeps_its_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The edited fork's next version is still benchmark-derived, a private draft."""
    row = await _push(monkeypatch, _prior(BENCHMARK, PARENT))
    assert (row.org, row.name, row.version) == ("u1", "t-fork", 2)
    assert row.forked_from_digest == PARENT
    assert _written(row, "provenance") is BENCHMARK
    assert _written(row, "state") is ReviewState.DRAFT


@pytest.mark.asyncio
async def test_a_push_onto_a_contributed_fork_line_stays_contributed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork of a contributed task keeps its classification and lineage."""
    row = await _push(monkeypatch, _prior(CONTRIBUTED, PARENT))
    assert row.version == 2
    assert row.forked_from_digest == PARENT
    assert _written(row, "provenance") is CONTRIBUTED
    assert _written(row, "state") is ReviewState.DRAFT


@pytest.mark.asyncio
async def test_a_callers_provenance_beats_the_fork_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit provenance on a fork's line is written, with its import state."""
    row = await _push(monkeypatch, _prior(BENCHMARK, PARENT), provenance=CONTRIBUTED)
    assert row.provenance is CONTRIBUTED
    assert row.state is ReviewState.DRAFT


@pytest.mark.asyncio
async def test_an_import_writes_its_provenance_and_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A benchmark import with no lineage lands accepted, as a publish does."""
    row = await _push(monkeypatch, None, provenance=BENCHMARK)
    assert row.provenance is BENCHMARK
    assert row.state is ReviewState.ACCEPTED


@pytest.mark.asyncio
async def test_creating_a_fork_writes_its_provenance_but_no_import_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork is a copy, not an import: it keeps provenance and writes no state."""
    row = await _push(
        monkeypatch, None, forked_from_digest=PARENT, provenance=BENCHMARK
    )
    assert row.provenance is BENCHMARK
    assert row.forked_from_digest == PARENT
    assert _written(row, "state") is ReviewState.DRAFT


@pytest.mark.asyncio
async def test_a_fork_version_on_a_line_with_no_lineage_copies_no_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a fork's own line lends its provenance, never a plain line's."""
    row = await _push(
        monkeypatch,
        _prior(BENCHMARK, None),
        forked_from_digest=PARENT,
        extend_line=True,
    )
    assert row.forked_from_digest == PARENT
    assert row.provenance is None


#: The lines a plain push meets that are not forks: none yet, or an imported one.
_PLAIN_LINES = [
    pytest.param(None, id="first-version"),
    pytest.param(_prior(BENCHMARK, None), id="imported-line"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", _PLAIN_LINES)
async def test_a_push_off_a_fork_line_writes_neither_provenance_nor_state(
    monkeypatch: pytest.MonkeyPatch, prior: Any | None
) -> None:
    """A non-fork push leaves both columns to their defaults, as it did."""
    row = await _push(monkeypatch, prior)
    assert row.forked_from_digest is None
    assert row.provenance is None
    assert row.state is None
