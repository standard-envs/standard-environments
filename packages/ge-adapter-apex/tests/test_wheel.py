"""The adapter's wheel builds and carries its task template once."""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = ROOT / "packages/ge-adapter-apex/src/ge_adapter_apex/task-template"


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to build the wheel")
def test_the_wheel_builds_with_each_template_file_once(tmp_path: Path) -> None:
    """A second copy of task-template/ makes hatchling refuse the whole build."""
    done = subprocess.run(
        ["uv", "build", "--package", "ge-adapter-apex", "--wheel", "-o", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    (wheel,) = tmp_path.glob("ge_adapter_apex-*.whl")
    names = zipfile.ZipFile(wheel).namelist()
    for path in TEMPLATE.rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            arcname = f"ge_adapter_apex/task-template/{path.relative_to(TEMPLATE)}"
            assert names.count(arcname) == 1, arcname
