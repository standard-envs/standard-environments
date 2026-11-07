"""The schema revision this code expects: the single head of the Alembic scripts it
ships with, read from those scripts (never run) so a migration needs no second edit."""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any

from alembic.script.revision import MultipleHeads, Revision, RevisionMap
from alembic.util import CommandError

from ge_core.enclosing import enclosing

#: Where a checkout, and the control-plane image's `/app`, keep the scripts.
MIGRATIONS = Path("services") / "api" / "migrations"
#: The module-level names Alembic reads from each script.
_FIELDS = ("revision", "down_revision", "depends_on", "branch_labels")


def _revisions(versions: Path) -> Iterator[Revision]:
    """Each script's revision metadata, read as literals: no migration code runs, so a
    release check may read the scripts of any commit."""
    for path in sorted(versions.glob("*.py")):
        fields: dict[str, Any] = {}
        for node in ast.parse(path.read_text(), str(path)).body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            else:
                continue
            if isinstance(target, ast.Name) and target.id in _FIELDS:
                fields[target.id] = ast.literal_eval(value)
        if "revision" in fields:
            yield Revision(
                fields["revision"],
                fields.get("down_revision"),
                dependencies=fields.get("depends_on"),
                branch_labels=fields.get("branch_labels"),
            )


@cache
def alembic_head(migrations: Path | None = None) -> str:
    """The single head of the scripts at `migrations`, by default those beside this
    code (the checkout, else the image's `/app`); several heads, or none, raise."""
    directory = migrations or enclosing(
        MIGRATIONS, Path(__file__).resolve(), Path.cwd()
    )
    if directory is None:
        raise RuntimeError(f"no {MIGRATIONS} beside this code or under {Path.cwd()}")
    versions = directory / "versions"
    try:
        head = RevisionMap(lambda: _revisions(versions)).get_current_head()
    except MultipleHeads as exc:
        raise CommandError(str(exc)) from exc
    if head is None:
        raise RuntimeError(f"{directory} holds no migrations")
    return head


if __name__ == "__main__":
    print(alembic_head(Path(sys.argv[1]) if len(sys.argv) > 1 else None))
