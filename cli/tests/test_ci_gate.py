"""CI selection and failure propagation, evaluated from the actual workflow."""

import os
import subprocess
import tomllib
from itertools import product
from pathlib import Path

import pytest
import yaml

from scripts.ci_test_paths import shard_paths

ROOT = Path(__file__).resolve().parents[2]


def workflow():
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())


def test_python_shards_cover_every_configured_suite_exactly_once():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    roots = config["tool"]["pytest"]["ini_options"]["testpaths"]
    job = workflow()["jobs"]["python-tests"]
    matrix = job["strategy"]["matrix"]["include"]
    command = next(
        step["run"] for step in job["steps"] if step.get("name") == "Python tests"
    )
    assert "pytest -c pyproject.toml " in command
    expected = {
        str(path)
        for root in roots
        for pattern in ("test_*.py", "*_test.py")
        for path in Path(root).rglob(pattern)
    }
    selected = []
    for shard in matrix:
        selected.extend(
            shard_paths(
                shard["paths"].split(),
                shard.get("shard", 0),
                2 if "shard" in shard else 1,
            )
        )
    assert set(selected) == expected
    assert len(selected) == len(set(selected))


@pytest.mark.parametrize(
    ("python_result", "web_result"),
    list(
        product(
            ("success", "failure", "cancelled", "skipped"),
            repeat=2,
        )
    ),
)
def test_aggregate_executes_failure_policy(python_result, web_result):
    gate = workflow()["jobs"]["full-tests"]
    assert gate["if"] == "always()"
    assert set(gate["needs"]) == {"python-tests", "web-tests"}
    step = gate["steps"][0]
    assert step["env"] == {
        "PYTHON_RESULT": "${{ needs.python-tests.result }}",
        "WEB_RESULT": "${{ needs.web-tests.result }}",
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        env={**os.environ, "PYTHON_RESULT": python_result, "WEB_RESULT": web_result},
        check=False,
        timeout=5,
    )
    assert (result.returncode == 0) == (python_result == web_result == "success")
