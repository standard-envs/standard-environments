"""`mise run migrate:status` lists the chain and marks what the database has applied."""

import importlib.util
import sys
from pathlib import Path

import pytest

from scripts.repo_scans import scanned_files

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrations_report.py"
REAL_VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"
REPO = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/migrations/versions/*.py", "!**/__init__.py")


def _load():
    spec = importlib.util.spec_from_file_location("migrations_report", SCRIPT)
    assert spec is not None and spec.loader is not None, SCRIPT
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(module)
    return module


# The header shape every file under migrations/versions carries (see 20260909_265_*.py).
def _write(dir_: Path, name: str, rev: str, down: str | None, doc: str) -> None:
    down_src = f'"{down}"' if down else "None"
    dir_.joinpath(name).write_text(
        f'"""{doc}"""\n\nfrom alembic import op\nimport sqlalchemy as sa\n\n'
        f'revision = "{rev}"\ndown_revision = {down_src}\nbranch_labels = None\n'
        "depends_on = None\n\n\ndef upgrade() -> None:\n    pass\n\n\n"
        "def downgrade() -> None:\n    pass\n"
    )


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    # Filenames deliberately out of chain order: the pointer, not the name, orders them.
    versions = tmp_path / "versions"
    versions.mkdir()
    _write(versions, "20260903_c.py", "c3", "b2", "Third.")
    _write(versions, "20260901_a.py", "a1", None, "First.")
    _write(versions, "20260902_b.py", "b2", "a1", "Second.")
    return versions


def test_the_chain_is_ordered_by_down_revision_not_filename(tree: Path) -> None:
    m = _load()
    ordered = m.chain(m.script_directory(tree))
    assert [x.revision for x in ordered] == ["a1", "b2", "c3"]
    assert ordered[0].summary == "First."


def test_two_heads_are_reported_by_file(tree: Path) -> None:
    m = _load()
    _write(tree, "20260903_d.py", "d4", "b2", "Sibling of c3.")
    with pytest.raises(ValueError, match=r"found 2.*20260903_[cd]\.py"):
        m.chain(m.script_directory(tree))


def test_applied_rows_are_the_database_revision_and_its_ancestors(tree: Path) -> None:
    m = _load()
    scripts = m.script_directory(tree)
    ordered = m.chain(scripts)
    assert m.applied_revisions(scripts, None) == set()
    assert m.applied_revisions(scripts, "b2") == {"a1", "b2"}
    out = m.render(ordered, {"a1", "b2"})
    assert "  2  applied  b2" in out and "  3  PENDING  c3" in out
    assert out.endswith("3 migrations, head c3, 1 pending")


def test_a_database_revision_outside_the_chain_is_an_error(tree: Path) -> None:
    m = _load()
    with pytest.raises(ValueError, match="zz9 is not in the migration chain"):
        m.applied_revisions(m.script_directory(tree), "zz9")


def test_the_real_chain_ends_at_the_head_the_code_reads() -> None:
    """The migration chain ends at the single head `alembic_head()` reads."""
    from ge_api.db.schema_revision import alembic_head

    m = _load()
    scripts = m.script_directory(REAL_VERSIONS)
    ordered = m.chain(scripts)
    assert ordered[-1].revision == alembic_head()
    files = scanned_files(REPO, SCANS, untracked=True)
    assert len(ordered) == len(files)
    merges = [x.revision for x in ordered if "+" in x.down_revision]
    # Recorded joins preserve the dataset, Skill2Env, analysis, draft, refinement,
    # metrics, catalog search and gateway call histories; add a new join here.
    assert merges == [
        "149a1b2c3d4e",
        "b980fe205c1b",
        "f0c827d31a96",
        "a62d8e90f713",
        "c3e8b2f49016",
        "d6a3f2189b07",
        "e91c4f782a60",
        "c928e5a714d0",
        "e928d610a153",
        "f928d610b154",
        "b955d610a015",
        "e947d6a3f218",
        "e947f6b8a02d",
        "e947b79d42e8",
        "e947b955d610",
        "c71e4a9d2b58",
        "525956acc6d6",
    ]


def test_a_host_less_cloud_sql_url_reads_its_revision_in_process(
    monkeypatch, tmp_path
) -> None:
    """Codex (PR 583): with no migrator proxy the status read dialled a local socket."""
    from ge_api.db import cloud_sql
    from ge_api.settings import get_api_settings

    seen: dict[str, object] = {}
    queries: list[str] = []

    class _Connection:
        """An asyncpg connection that answers the two status queries."""

        async def fetchval(self, sql: str) -> str | None:
            """The table's regclass, then the revision."""
            queries.append(sql)
            return "public.alembic_version" if "to_regclass" in sql else "30b1c2d3e4f5"

        async def close(self) -> None:
            """Record that the status read closed its connection."""
            seen["closed"] = True

    async def fake_connect_one(url: str, **kwargs: object) -> _Connection:
        """Record what the status read asked `connect_one` for."""
        seen.update(kwargs, url=url)
        return _Connection()

    runtime = "postgresql+asyncpg://ge-dev-runtime%40proj.iam@/ge"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GE_API_CLOUD_SQL_INSTANCE", "proj:us-east1:ge-dev-pg")
    monkeypatch.setenv(
        "GE_API_CLOUD_SQL_IMPERSONATE", "ge-dev-runtime@proj.iam.gserviceaccount.com"
    )
    monkeypatch.setattr(cloud_sql, "connect_one", fake_connect_one)
    get_api_settings.cache_clear()
    try:
        revision = _load().database_revision(
            runtime, instance="proj:us-east1:ge-dev-pg"
        )
        assert revision == "30b1c2d3e4f5"
    finally:
        get_api_settings.cache_clear()
    assert seen["instance"] == "proj:us-east1:ge-dev-pg"
    assert seen["impersonate"] == "ge-dev-runtime@proj.iam.gserviceaccount.com"
    assert seen["closed"] is True


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], "proj:us-east1:ge-dev-pg"),
        (["--url", "postgresql+asyncpg://m@/ge_test_x"], None),
    ],
)
def test_only_the_runtime_url_is_read_in_process(
    monkeypatch, tmp_path, argv, expected
) -> None:
    """Codex (PR 586): `--url` with a host-less URL read the configured Cloud SQL
    instance instead of the Unix-socket database it named."""
    from ge_api.settings import get_api_settings

    report = _load()
    migrate = report._migrate_module()
    monkeypatch.setattr(migrate, "_process_lines", lambda: [])
    monkeypatch.setattr(migrate, "CONTROL_PLANE_DEV", tmp_path)
    monkeypatch.setattr(report, "_migrate_module", lambda: migrate)
    seen: list[str | None] = []

    def revision(url: str, instance: str | None = None) -> str:
        """Record which instance the status read was given."""
        seen.append(instance)
        return "30b1c2d3e4f5"

    monkeypatch.setattr(report, "database_revision", revision)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(migrate.MIGRATOR_URL_ENV, raising=False)
    monkeypatch.setenv(
        "GE_API_DATABASE_URL", "postgresql+asyncpg://ge-dev-runtime%40proj.iam@/ge"
    )
    monkeypatch.setenv("GE_API_CLOUD_SQL_INSTANCE", "proj:us-east1:ge-dev-pg")
    get_api_settings.cache_clear()
    try:
        assert report.main(argv) == 0
    finally:
        get_api_settings.cache_clear()
    assert seen == [expected]
