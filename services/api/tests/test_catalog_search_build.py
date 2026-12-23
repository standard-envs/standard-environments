"""One catalog snapshot becomes one index version: what goes in and how it is stored."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.sql import visitors

from ge_api.db.tables import Task
from ge_api.services import catalog_search_build
from ge_api.services.catalog_search_build import (
    publish_catalog_index,
    task_rows,
)
from ge_api.services.task_catalog_search import (
    CatalogFilters,
    search_catalog,
)


async def _names(session, filters: CatalogFilters) -> set[str]:
    """The task names a search returns."""
    page = await search_catalog(session, filters, seed="s", limit=100, offset=0)
    return {row.task.name for row in page.rows}


def test_every_task_column_the_index_reads_notifies() -> None:
    """Every read column notifies for a public task and for a published member."""
    read = {
        element.name
        for element in visitors.iterate(task_rows())
        if isinstance(element, sa.Column) and element.table is Task.__table__
    }
    versions = Path(__file__).parents[1] / "migrations/versions"
    public = (versions / "20261109_catalog_search.py").read_text()
    members = (versions / "20261129_catalog_search_community.py").read_text()
    assert "generated_origin" in read
    # In D1 the mark mirrors its origin, whose retained trigger still announces it.
    assert '"skill2env_task_origins",' in public
    for source in (public, members):
        assert read - {"task_id", "generated_origin"} <= {
            word.strip(' ",()\n') for word in source.split()
        }


class _Storage:
    """Stands in for the CAS, keeping digests and which were deleted."""

    def __init__(self, *, same_digest: bool = False) -> None:
        """Nothing stored yet; *same_digest* stands for byte-identical folders."""
        self.stored = 0
        self.deleted: list[str] = []
        self.same_digest = same_digest

    async def put_dir(self, source: Path):
        """Name each stored folder; the folder must be complete."""
        assert (source / "datasets.json").is_file()
        self.stored += 1
        number = 1 if self.same_digest else self.stored
        return type("Stored", (), {"digest": f"sha256:{number}"})()

    async def delete(self, digest: str) -> bool:
        """Record the deletion."""
        self.deleted.append(digest)
        return True


class _Publishing:
    """A sessionmaker and session that keeps statements and returns *stale* rows."""

    def __init__(self, stale: list[str]) -> None:
        """No statement run yet."""
        self.stale = stale
        self.statements: list[object] = []

    def __call__(self) -> _Publishing:
        """Every session is this one."""
        return self

    def begin(self) -> _Publishing:
        """The transaction is a no-op."""
        return self

    async def __aenter__(self) -> _Publishing:
        """Enter a session or its transaction."""
        return self

    async def __aexit__(self, *error: object) -> None:
        """Leave it, letting an error through."""

    async def execute(self, statement: object) -> None:
        """Keep the statement."""
        self.statements.append(statement)

    async def scalars(self, statement: object) -> list[str]:
        """The digests past the versions kept."""
        return self.stale


async def test_publishing_drops_old_rows_and_leaves_their_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A replaced version loses its row; its file stays in the store."""

    async def read_catalog(_session: object, target: Path) -> int:
        """Write the one file the storage fake looks for."""
        target.mkdir()
        (target / "datasets.json").write_text("[]")
        return 1

    monkeypatch.setattr(catalog_search_build, "read_catalog_into", read_catalog)
    read_words = AsyncMock(return_value=(set(), {}))
    monkeypatch.setattr(catalog_search_build, "read_word_sets", read_words)
    monkeypatch.setattr(catalog_search_build, "write_word_sets", AsyncMock())
    session, storage = _Publishing(["sha256:old"]), _Storage()

    await publish_catalog_index(session, storage, tmp_path)  # type: ignore[arg-type]

    dropped = [item for item in session.statements if isinstance(item, sa.Delete)]
    assert [item.compile().params for item in dropped] == [{"digest_1": ["sha256:old"]}]
    assert storage.deleted == []
