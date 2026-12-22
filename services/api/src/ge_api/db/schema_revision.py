"""The schema heads this code expects: effective heads of its Alembic scripts,
read as literals (never run); `migrations/HEAD` repeats them."""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any

from alembic.script.revision import Revision, RevisionError, RevisionMap
from alembic.util import CommandError

from ge_core.enclosing import enclosing

# Review (PR 1598), shown invalid: `ramp-up/public/media/api-request-path/gatecheck.py`
# still imports `ALEMBIC_HEAD`. It is a recording made on another machine (its paths, a
# fixed port), served as a static file and run by nothing here; its caption dates it.

#: Where a checkout, and the control-plane image's `/app`, keep the scripts.
MIGRATIONS = Path("services") / "api" / "migrations"
#: The module-level names Alembic reads from each script.
_FIELDS = ("revision", "down_revision", "depends_on", "branch_labels")


def _revisions(versions: Path) -> Iterator[Revision]:
    """Each script's revision metadata, read as literals from plain files: no code runs
    and no link is followed, so a release check may read any commit's scripts."""
    paths = sorted(versions.glob("*.py"))
    for path in (versions.parent, versions, *paths):
        if path.is_symlink():
            raise RuntimeError(
                f"{path} is a symbolic link; migrations are read as files"
            )
    for path in paths:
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
def alembic_heads(migrations: Path | None = None) -> tuple[str, ...]:
    """Sorted effective heads at `migrations`, matching `alembic upgrade heads`."""
    directory = migrations or enclosing(
        MIGRATIONS, Path(__file__).resolve(), Path.cwd()
    )
    if directory is None:
        raise RuntimeError(f"no {MIGRATIONS} beside this code or under {Path.cwd()}")
    versions = directory / "versions"
    try:
        revisions = RevisionMap(lambda: _revisions(versions)).get_revisions("heads")
    except RevisionError as exc:
        raise CommandError(str(exc)) from exc
    heads = tuple(
        sorted(rev.revision for rev in revisions if isinstance(rev, Revision))
    )
    if not heads:
        raise RuntimeError(f"{directory} holds no migrations")
    return heads


def alembic_head(migrations: Path | None = None) -> str:
    """The sole effective head at `migrations`; raises if several heads exist."""
    heads = alembic_heads(migrations)
    if len(heads) != 1:
        raise CommandError(f"Multiple head revisions are present: {', '.join(heads)}")
    return heads[0]


if __name__ == "__main__":
    print(",".join(alembic_heads(Path(sys.argv[1]) if len(sys.argv) > 1 else None)))
