"""CI selection and failure propagation, evaluated from the actual workflow."""

import os
import subprocess
import tomllib
from itertools import product
from pathlib import Path

import pytest
import yaml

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
    paths = [Path(p) for shard in matrix for p in shard["paths"].split()]
    for root in roots:
        assert sum(Path(root).is_relative_to(p) for p in paths) == 1, root
    assert all(any(Path(root).is_relative_to(p) for root in roots) for p in paths)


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
