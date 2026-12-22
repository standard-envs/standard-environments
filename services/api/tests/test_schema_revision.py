"""The schema head comes from the Alembic scripts the code ships with."""

from __future__ import annotations

import importlib.util
import runpy
import sys
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from alembic.util import CommandError

from ge_api.db import schema_revision
from ge_api.db.schema_revision import alembic_head, alembic_heads

REPO = Path(__file__).resolve().parents[3]


def _revision(
    versions: Path,
    revision: str,
    parent: str | None,
    *,
    branch_labels: tuple[str, ...] | None = None,
    depends_on: str | None = None,
) -> None:
    """One migration file shaped like the ones `alembic revision` writes."""
    versions.mkdir(parents=True, exist_ok=True)
    (versions / f"{revision}.py").write_text(
        f'"""{revision}."""\n\nrevision = "{revision}"\ndown_revision = {parent!r}\n'
        f"branch_labels = {branch_labels!r}\ndepends_on = {depends_on!r}\n\n\n"
        "def upgrade() -> None:\n    pass\n\n\ndef downgrade() -> None:\n    pass\n"
    )


def test_a_new_migration_moves_the_head(tmp_path: Path) -> None:
    """The head comes from the scripts alone: a new migration file moves it."""
    for name, chain in (("one", ["a1"]), ("two", ["a1", "b2"])):
        parent = None
        for revision in chain:
            _revision(tmp_path / name / "versions", revision, parent)
            parent = revision

    assert alembic_head(tmp_path / "one") == "a1"
    assert alembic_head(tmp_path / "two") == "b2"


def test_the_head_file_names_the_scripts_head() -> None:
    """`migrations/HEAD` repeats the scripts' head, so two migration PRs made off one
    head conflict on it instead of both merging and leaving two heads (Q3)."""
    migrations = REPO / "services/api/migrations"
    head = alembic_head(migrations)
    written = (migrations / "HEAD").read_text().strip()
    assert written == head, f"write {head} to services/api/migrations/HEAD"


def test_two_heads_are_refused(tmp_path: Path) -> None:
    """A branched tree names no single head, so `alembic_head` raises, not picks."""
    _revision(tmp_path / "versions", "a1", None)
    _revision(tmp_path / "versions", "b2", "a1")
    _revision(tmp_path / "versions", "c3", "a1")

    with pytest.raises(CommandError):
        alembic_head(tmp_path)


def test_a_script_is_read_never_run(tmp_path: Path) -> None:
    """PR 1598 review: a release check reads the scripts of the commit the database last
    migrated to, so reading them must run none of their code."""
    _revision(tmp_path / "versions", "a1", None)
    _revision(tmp_path / "versions", "b2", "a1")
    script = tmp_path / "versions" / "b2.py"
    script.write_text('raise SystemExit("ran")\n' + script.read_text())

    assert alembic_head(tmp_path) == "b2"


@pytest.mark.parametrize("linked", ["script", "versions"])
def test_a_linked_script_is_refused_not_followed(tmp_path: Path, linked: str) -> None:
    """PR 1598 review: an archived commit's tree may link to a runner file, whose text a
    parse error would print; the read refuses the link instead of following it."""
    outside = tmp_path / "outside"
    tree = tmp_path / "tree"
    if linked == "script":
        _revision(tree / "versions", "a1", None)
        _revision(outside, "b2", "a1")
        (tree / "versions" / "b2.py").symlink_to(outside / "b2.py")
    else:
        _revision(outside, "a1", None)
        tree.mkdir()
        (tree / "versions").symlink_to(outside)

    with pytest.raises(RuntimeError, match="symbolic link"):
        alembic_head(tree)


def test_the_literals_read_give_alembics_own_map() -> None:
    """Every real script's revision and parents, read as literals, match what Alembic
    finds by running them; merge revisions name tuples of parents."""
    from alembic.util import to_tuple

    from ge_api.db.schema_revision import _revisions

    migrations = REPO / "services/api/migrations"

    def edges(revisions):
        """Each revision with its sorted parents."""
        return {
            (r.revision, tuple(sorted(to_tuple(r.down_revision, ()))))
            for r in revisions
        }

    ran = edges(ScriptDirectory(str(migrations)).walk_revisions())
    assert edges(_revisions(migrations / "versions")) == ran
    assert any(len(parents) > 1 for _, parents in ran)


def test_the_workflows_read_the_head_from_the_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """deploy.yml and migrate-database.yml run `python -m` over a scripts folder; its
    `__main__` runs here in-process, as `-m` runs it, without a second interpreter."""
    _revision(tmp_path / "versions", "a1", None)
    _revision(tmp_path / "versions", "b2", "a1")
    monkeypatch.setattr(sys, "argv", ["schema_revision", str(tmp_path)])
    monkeypatch.delitem(sys.modules, "ge_api.db.schema_revision")

    runpy.run_module("ge_api.db.schema_revision", run_name="__main__")

    assert capsys.readouterr().out.strip() == "b2"


def test_the_image_ships_the_migrations_where_the_schema_gate_finds_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker runs from the image's `/app`, with ge_api installed elsewhere."""
    # It imports sibling scripts: load it as test_build_hosted_image_script.py does.
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "build_hosted_image", REPO / "scripts" / "build_hosted_image.py"
    )
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "build_hosted_image", script)
    spec.loader.exec_module(script)

    script._stage_app(tmp_path)

    monkeypatch.chdir(tmp_path / "app")
    monkeypatch.setattr(
        schema_revision, "__file__", str(tmp_path / "site" / "ge_api" / "db" / "m.py")
    )
    alembic_heads.cache_clear()
    try:
        expected = ScriptDirectory(str(REPO / "services/api/migrations"))
        assert alembic_head() == expected.get_current_head()
        assert alembic_heads() == (expected.get_current_head(),)
    finally:
        alembic_heads.cache_clear()


def test_alembic_heads_returns_effective_head_set_for_two_chains_and_collapse(
    tmp_path: Path,
) -> None:
    """Effective heads return two tips, or one when hosted depends on current tip."""
    two = tmp_path / "two"
    _revision(two / "versions", "a1", None)
    _revision(two / "versions", "a2", "a1")
    _revision(two / "versions", "b1", None, branch_labels=("hosted",), depends_on="a1")
    _revision(two / "versions", "b2", "b1")
    assert alembic_heads(two) == ("a2", "b2")
    with pytest.raises(CommandError, match="Multiple head revisions"):
        alembic_head(two)

    collapsed = tmp_path / "collapsed"
    _revision(collapsed / "versions", "a1", None)
    _revision(collapsed / "versions", "a2", "a1")
    _revision(
        collapsed / "versions", "b1", None, branch_labels=("hosted",), depends_on="a2"
    )
    _revision(collapsed / "versions", "b2", "b1")
    assert alembic_heads(collapsed) == ("b2",)
    assert alembic_head(collapsed) == "b2"


def test_the_module_cli_prints_comma_joined_effective_heads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`python -m ge_api.db.schema_revision` prints sorted comma-joined heads."""
    _revision(tmp_path / "versions", "a1", None)
    _revision(tmp_path / "versions", "a2", "a1")
    _revision(
        tmp_path / "versions", "b1", None, branch_labels=("hosted",), depends_on="a1"
    )
    monkeypatch.setattr(sys, "argv", ["schema_revision", str(tmp_path)])
    monkeypatch.delitem(sys.modules, "ge_api.db.schema_revision")

    runpy.run_module("ge_api.db.schema_revision", run_name="__main__")

    assert capsys.readouterr().out.strip() == "a2,b1"
