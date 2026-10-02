"""The cleaned-package list loads from the wheel the images install, zipped or not."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_the_cleaned_packages_load_from_a_zipped_wheel(tmp_path: Path) -> None:
    """A sibling-file read through `__file__` fails inside a zip; resources do not."""
    env = {"PATH": os.environ["PATH"], "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1"}
    if uv_cache_dir := os.environ.get("UV_CACHE_DIR"):
        env["UV_CACHE_DIR"] = uv_cache_dir
    package_root = Path(__file__).resolve().parents[1]
    subprocess.run(
        ["uv", "build", "--wheel", str(package_root), "--out-dir", str(tmp_path)],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        timeout=120,
    )
    wheel = next(tmp_path.glob("ge_core-*.whl"))
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import ge_core.registry_cleanup as m; "
            "assert sys.argv[1] in m.__file__; print(m.RUNNER_PACKAGES)",
            str(wheel),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "('batch-runner',)"
