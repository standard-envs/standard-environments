"""Mocked import test: a credential in a team package's launcher refuses the folder."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from repo_import_pointer_support import (
    FakeGithub,
    FakeSession,
    SpyStorage,
    task_files,
)

from ge_api.services.repo_imports import TaskImportRefused, read_folder


@pytest.mark.asyncio
async def test_a_secret_in_a_package_launcher_refuses_the_folder(
    tmp_path: Path,
) -> None:
    """A launcher file reaches the stored version, so the import scans it too."""
    made_up = "ghp_" + "a1B2c3D4e5F6g7H8" * 2
    files = {f"task/{name}": data for name, data in task_files(tmp_path, {}).items()}
    files["start.sh"] = f"export GH_TOKEN={made_up}\n".encode()
    session = FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        package={"root": "evals", "kind": "team-package"},
    )

    with pytest.raises(
        TaskImportRefused, match="team/launcher/start.sh: looks like a credential"
    ):
        await read_folder(
            session,
            SpyStorage(tmp_path / "cas"),
            FakeGithub(files),
            session.import_id,
            session.path,
        )
