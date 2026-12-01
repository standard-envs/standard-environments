"""The source list has no cap: `list_repo_sources` adds no LIMIT (Code rule 12)."""

from __future__ import annotations

from types import SimpleNamespace

from ge_api.services.repo_sources import list_repo_sources


class RecordingSession:
    """A session that keeps the statement it is asked to run and returns no rows."""

    def __init__(self) -> None:
        """No statement yet."""
        self.statement = None

    async def scalars(self, statement: object) -> list[object]:
        """Keep *statement* and answer an empty result, so the read builds its SQL."""
        self.statement = statement
        return []


async def test_the_source_list_builds_no_limit_clause() -> None:
    """The 200-source cap came with #797, which named no incident, so nothing bounds it."""
    session = RecordingSession()
    rows = await list_repo_sources(session, SimpleNamespace(user_id="alice"))

    assert rows == []
    assert "LIMIT" not in str(session.statement).upper()
