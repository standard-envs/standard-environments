"""Upstream archive retrieval does not use the retired compressed-size cap."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ge_api.services import harness_upstream


async def test_upstream_archive_is_not_rejected_at_old_compressed_limit(monkeypatch):
    """A large source archive reaches parsing without a size-driven fallback."""
    monkeypatch.setattr(harness_upstream, "MAX_ARCHIVE", 8, raising=False)
    parse = AsyncMock(return_value={"file.py": 10})
    monkeypatch.setattr(harness_upstream, "source_thread", parse)
    session = SimpleNamespace(scalar=AsyncMock(return_value=None), commit=AsyncMock())
    requests = []

    def respond(request):
        """Supply a source archive and record any unexpected fallback."""
        requests.append(request.url.host)
        return httpx.Response(200, content=b"0123456789")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await harness_upstream.tree_sizes(
            session, client, "owner/repo", "a" * 40
        )
    assert result == {"file.py": 10}
    assert requests == ["codeload.github.com"]
    assert parse.await_args.args[1] == b"0123456789"


async def test_explicit_metadata_budget_still_applies():
    """Removing the archive cap does not remove other callers' stated budgets."""

    def respond(_request):
        """Supply a response that exceeds the caller's metadata budget."""
        return httpx.Response(200, content=b"0123456789")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(harness_upstream.SourceBudgetExceeded):
            await harness_upstream.read_bounded(client, "https://source.test/refs", 8)
