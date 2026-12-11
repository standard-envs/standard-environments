"""Which stored tasks an image inventory reads for a catalog name or a bare org."""

from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import dataset_images as di
from ge_orchestrator import image_activities as ia
from ge_orchestrator.image_workflow import DatasetImagesInput

CATALOG = "publisher/catalog-a"
#: The catalog's current publication, matched to each task on id and digest.
CURRENT_MEMBERS = (
    "EXISTS (SELECT * FROM canonical_dataset_tasks "
    "WHERE canonical_dataset_tasks.task_id = tasks.task_id "
    "AND canonical_dataset_tasks.task_digest = tasks.digest "
    "AND canonical_dataset_tasks.dataset_id = "
    "(SELECT canonical_dataset_publications.dataset_id "
    "FROM canonical_dataset_publications "
    f"WHERE canonical_dataset_publications.name = '{CATALOG}' "
    "AND canonical_dataset_publications.is_current IS true))"
)
PREBUILT = (True, "sha256:" + "a" * 64, ["catalog-a/env:1"], None)


class _Session:
    """Record every statement; stored-row reads return *rows*, scalars *scalar*."""

    def __init__(self, rows=(), scalar=None) -> None:
        """Start with no recorded statements."""
        self.statements: list = []
        self._rows = list(rows)
        self._scalar = scalar

    async def execute(self, statement):
        """Answer a row read with the configured rows."""
        self.statements.append(statement)
        return SimpleNamespace(all=lambda: list(self._rows))

    async def scalar(self, statement):
        """Answer a scalar read with the configured value."""
        self.statements.append(statement)
        return self._scalar


def _sql(statement) -> str:
    """Render a statement as Postgres runs it, on one line."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _stored_rows_sql(session: _Session) -> str:
    """The one statement that reads stored task image rows."""
    (sql,) = [
        _sql(s)
        for s in session.statements
        if "tasks.runtime_image_references" in _sql(s)
    ]
    return sql


def _shell(stdout: str = "images = []", code: int = 0, stderr: str = ""):
    """A build shell whose portfolio read returns *stdout*."""
    return SimpleNamespace(
        run=AsyncMock(return_value=di.ShellResult(code, stdout, stderr))
    )


async def _references(session, tmp_path, dataset, shell=None):
    """Run the worker's inventory function for *dataset*."""
    return await di.dataset_image_references(
        session,
        SimpleNamespace(),
        dataset=dataset,
        dataset_dir="bundle-a",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=shell or _shell(),
        bundle_root=tmp_path,
    )


async def test_catalog_selector_reads_its_current_publication_members(tmp_path):
    """A catalog name inventories its current publication's stored tasks."""
    session = _Session([PREBUILT])
    assert await _references(session, tmp_path, CATALOG) == ["catalog-a/env:1"]
    sql = _stored_rows_sql(session)
    assert CURRENT_MEMBERS in sql
    assert "tasks.org" not in sql


async def test_bare_org_still_reads_every_stored_task_in_the_org(tmp_path):
    """A bare org keeps the org-wide inventory held jobs and --all rely on."""
    session = _Session([PREBUILT])
    assert await _references(session, tmp_path, "shared") == ["catalog-a/env:1"]
    sql = _stored_rows_sql(session)
    assert "tasks.org = 'shared'" in sql
    assert "canonical_dataset_publications" not in sql


async def test_cli_readiness_reads_the_same_catalog_scope(tmp_path, monkeypatch):
    """`dataset-images plan|verify` reads the scope the worker reads."""
    monkeypatch.setattr(di, "current_mapping", AsyncMock(return_value={}))

    async def plans(references, dataset_dir, **_):
        """Plan each reference as already mapped."""
        for reference in references:
            yield di.ImagePlan(reference, "mapped", reference)

    session = _Session([PREBUILT])
    readiness = await di.dataset_images_ready(
        session,
        SimpleNamespace(),
        SimpleNamespace(plans=plans),
        dataset=CATALOG,
        dataset_dir="bundle-a",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=_shell(),
        bundle_root=tmp_path,
        planning=True,
    )
    assert [image.reference for image in readiness.images] == ["catalog-a/env:1"]
    assert CURRENT_MEMBERS in _stored_rows_sql(session)


async def test_inventory_activity_reads_the_same_catalog_scope(tmp_path, monkeypatch):
    """The auto-publish child's activity inventories the named publication."""
    session = _Session([PREBUILT])

    @asynccontextmanager
    async def scope(_settings):
        """Supply the recording session to the activity."""
        yield session

    monkeypatch.setattr(ia, "session_scope", scope)
    monkeypatch.setattr(ia, "build_object_storage", lambda _: SimpleNamespace())
    monkeypatch.setattr(ia, "dataset_dir_for", AsyncMock(return_value="bundle-a"))
    monkeypatch.setattr(ia, "current_mapping", AsyncMock(return_value={}))
    acts = ia.ImageActivities.__new__(ia.ImageActivities)
    acts._settings = SimpleNamespace(dataset_catalog_root="/catalog")
    acts._core = SimpleNamespace(bundle_root=tmp_path)
    acts._shell = _shell()
    inventory = await acts.inventory(DatasetImagesInput(dataset=CATALOG))
    assert inventory.references == ["catalog-a/env:1"]
    assert CURRENT_MEMBERS in _stored_rows_sql(session)


async def test_missing_catalog_dir_checks_stored_tasks_in_the_same_scope(tmp_path):
    """With no catalog directory, the stored-task check reads the publication."""
    session = _Session(scalar=True)
    shell = _shell("", 3, "catalog_dir_missing")
    assert (
        await di.dataset_image_references(
            session,
            SimpleNamespace(),
            dataset=CATALOG,
            dataset_dir=CATALOG,
            catalog_root=PurePosixPath("/catalog"),
            build_shell=shell,
            bundle_root=tmp_path,
        )
        == []
    )
    (stored,) = [
        _sql(s)
        for s in session.statements
        if "tasks.archive_digest IS NOT NULL" in _sql(s)
        and "tasks.runtime_image_references" not in _sql(s)
    ]
    assert CURRENT_MEMBERS in stored and "tasks.org" not in stored


@pytest.mark.parametrize(
    ("dataset", "expected", "absent"),
    [
        (CATALOG, CURRENT_MEMBERS, "tasks.org"),
        ("shared", "tasks.org = 'shared'", "canonical_dataset_publications"),
    ],
)
async def test_known_dataset_check_reads_the_same_scope(dataset, expected, absent):
    """A catalog name is known by its publication's stored tasks, an org by its own."""
    session = _Session(scalar=None)
    assert await di._dataset_is_known(session, dataset) is False
    task_check = _sql(session.statements[-1])
    assert expected in task_check and absent not in task_check
