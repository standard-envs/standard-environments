"""Mocked import test: a team of any size is stored as its repository wrote it."""

from __future__ import annotations

import tomllib
from pathlib import Path
from uuid import uuid4

import pytest
from repo_import_pointer_support import (
    FakeGithub,
    FakeSession,
    SpyStorage,
    task_files,
)

from ge_api.services.repo_imports import read_folder
from ge_core.bundle import read_bundle_files


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["team", "team-package"])
@pytest.mark.parametrize("size", [1, 2, 11, 40])
async def test_a_team_of_any_size_is_imported_as_written(
    tmp_path: Path, kind: str, size: int
) -> None:
    """The stored task.toml holds every agent and lead its author wrote."""
    lines = ["", "[metadata.team]", f'ends_when = ["bee-{size - 1}"]']
    for n in range(size):
        lines += ["[[metadata.team.members]]", f'name = "bee-{n}"', 'cli = "codex"']
        lines += ['model = "sol"', 'command = "codex --model {model}"']
    files = task_files(tmp_path, {})
    files["task.toml"] += "\n".join(lines).encode()
    written = tomllib.loads(files["task.toml"].decode())
    if kind == "team-package":
        files = {f"task/{name}": data for name, data in files.items()}
        files["start.sh"] = b"start\n"
    storage = SpyStorage(tmp_path / "cas")
    session = FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        package={"root": "evals", "kind": kind},
    )

    result = await read_folder(
        session,  # type: ignore[arg-type]
        storage,
        FakeGithub(files),  # type: ignore[arg-type]
        session.import_id,
        session.path,
    )

    assert result is not None
    digest = result[1].prepared.stored.digest
    stored = await read_bundle_files(storage, digest, ["task.toml"])
    assert tomllib.loads(stored["task.toml"].decode()) == written
    assert len(written["metadata"]["team"]["members"]) == size
