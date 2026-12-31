"""Backfill and Zero publication of task MCP names."""

from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.dml import Delete, Insert

from ge_api.cli import build_parser
from ge_api.db import zero_publication
from ge_api.services.task_search_mcps import backfill_task_search_mcps


def test_ranked_search_publishes_mcp_names_without_metadata_documents() -> None:
    """Zero gets versioned server names without the source documents."""
    committed = zero_publication.load_document()
    tables = {item["table"]: item["columns"] for item in committed["tables"]}
    assert tables.get("task_search_mcps") == ["digest", "names", "task_id"]
    assert "task_metadata_documents" not in {
        item["table"] for item in zero_publication.granted(committed)
    }


def test_backfill_requires_a_batch_size(capsys: pytest.CaptureFixture[str]) -> None:
    """Require the operator to choose the size of each write transaction."""
    parser = build_parser()
    with pytest.raises(SystemExit) as missing:
        parser.parse_args(["task-search-mcps-backfill"])
    assert missing.value.code == 2
    assert "--batch-size" in capsys.readouterr().err
    args = parser.parse_args(["task-search-mcps-backfill", "--batch-size", "2"])
    assert args.batch_size == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("has_documents", [False, True])
async def test_backfill_commits_keyset_batches(has_documents: bool) -> None:
    """Advance by the last task in each committed batch and stop on an empty page."""
    first, second, third = (UUID(int=number) for number in (11, 12, 13))
    digest = "sha256:" + "1" * 64
    named = {"mcp": {"servers": [{"name": "Example"}]}}
    pages = [[(first, digest, named), (second, digest, {})], [(third, digest, named)]]
    expected = [(2,), (second, 2), (third, 2)] if has_documents else [(2,)]
    pending: list[Insert | Delete] = []
    committed: list[tuple[Insert | Delete, ...]] = []
    session = AsyncMock()

    async def execute(
        statement: sa.Select[tuple[object, ...]] | Insert | Delete,
    ) -> MagicMock:
        """Supply bounded source pages and record the projection statements."""
        result = MagicMock()
        if isinstance(statement, sa.Select):
            assert len(committed) < len(expected)
            params = statement.compile(dialect=postgresql.dialect()).params
            assert params is not None
            assert tuple(params.values()) == expected[len(committed)]
            result.tuples.return_value.all.return_value = (
                pages[len(committed)] if len(committed) < len(expected) - 1 else []
            )
        else:
            pending.append(statement)
        return result

    async def commit() -> None:
        """Record which mutations would be committed together."""
        committed.append(tuple(pending))
        pending.clear()

    session.execute.side_effect = execute
    session.commit.side_effect = commit
    scanned = await backfill_task_search_mcps(session, batch_size=2)

    assert scanned == (3 if has_documents else 0)
    assert not pending
    assert [
        tuple(statement.is_insert for statement in batch) for batch in committed
    ] == ([(True, False), (True,)] if has_documents else [])
