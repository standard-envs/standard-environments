"""infra/beast: the dataset worker's user unit and the settings it overrides."""

from __future__ import annotations

import configparser
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BEAST = ROOT / "infra" / "beast"


def _env_example() -> dict[str, str]:
    lines = (BEAST / "env.example").read_text().splitlines()
    return dict(
        line.split("=", 1) for line in lines if line and not line.startswith("#")
    )


def test_the_unit_runs_the_release_worktree_with_the_override_file() -> None:
    unit = configparser.ConfigParser(interpolation=None, strict=False)
    unit.read_string((BEAST / "ge-dataset-orchestrator.service").read_text())

    service = unit["Service"]
    # Its own worktree: a branch switch in the dev checkout never reaches the service.
    assert service["WorkingDirectory"] == "%h/ge-release"
    assert service["EnvironmentFile"] == "%h/.config/ge/orchestrator.env"
    assert service["ExecStart"] == (
        "%h/ge-release/.venv/bin/python -m ge_orchestrator.main"
    )


def test_the_override_points_at_the_provisioned_namespace_over_tls() -> None:
    provision = (ROOT / "infra" / "temporal" / "provision.sh").read_text()
    namespace = re.search(r'^NAMESPACE="\$\{NAMESPACE:-([^}]+)\}"', provision, re.M)
    assert namespace

    env = _env_example()

    assert env["GE_TEMPORAL__NAMESPACE"] == namespace.group(1)
    assert env["GE_TEMPORAL__TLS_SERVER_NAME"] == "ge-temporal"
    assert {"GE_TEMPORAL__TLS_CA_FILE", "GE_TEMPORAL__TLS_CERT_FILE"} <= set(env)
    assert env["GE_API_IMAGE_BUILD_HOST"] == ""
