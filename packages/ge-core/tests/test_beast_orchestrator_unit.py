"""infra/beast: the dataset worker's user unit and the settings it overrides."""

from __future__ import annotations

import configparser
import re
import shlex
from pathlib import Path

import pytest

from ge_core.config import Settings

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


def test_the_unit_allows_a_large_dataset_publish_its_open_files() -> None:
    """The default soft limit of 1,024 stopped a 955-task publish mid-upload."""
    unit = configparser.ConfigParser(interpolation=None, strict=False)
    unit.read_string((BEAST / "ge-dataset-orchestrator.service").read_text())

    assert unit["Service"]["LimitNOFILE"] == "65536"


def test_the_override_points_at_the_provisioned_namespace_over_tls() -> None:
    provision = (ROOT / "infra" / "temporal" / "provision.sh").read_text()
    namespace = re.search(r'^NAMESPACE="\$\{NAMESPACE:-([^}]+)\}"', provision, re.M)
    assert namespace

    env = _env_example()

    assert env["GE_TEMPORAL__NAMESPACE"] == namespace.group(1)
    assert env["GE_TEMPORAL__TLS_SERVER_NAME"] == "ge-temporal"
    assert {"GE_TEMPORAL__TLS_CA_FILE", "GE_TEMPORAL__TLS_CERT_FILE"} <= set(env)
    assert env["GE_API_IMAGE_BUILD_HOST"] == ""


def test_the_override_is_a_deployed_environment_the_settings_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR 527 review: beast serves production's dataset queue on the hosted server,
    which a `local` stack refuses (D6), so its override names a deployed one."""
    for name, value in _env_example().items():
        pem = tmp_path / f"{name.lower()}.pem"
        pem.write_text("pem")
        filled = str(pem) if name.endswith("_FILE") else value or "placeholder"
        monkeypatch.setenv(name, filled)

    settings = Settings(_env_file=None, data_dir=tmp_path)

    assert settings.environment_name == "prod"
    assert settings.temporal.endpoint == "ge-temporal:7233"


def test_the_unit_runs_the_pinned_clis_without_self_update() -> None:
    """The taxonomy fallback's agy and codex are the release's pinned binaries; their
    settings come from each registry row at launch, so the unit copies none."""
    unit = configparser.ConfigParser(interpolation=None, strict=False)
    unit.optionxform = str  # type: ignore[assignment,method-assign]
    unit.read_string((BEAST / "ge-dataset-orchestrator.service").read_text())

    env = dict(
        item.split("=", 1) for item in shlex.split(unit["Service"]["Environment"])
    )

    path = env["PATH"].split(":")
    assert path[0] == "%h/ge-release/.ge-data/tools/clis/bin"
    assert "%h/.local/bin" not in path
    assert set(env) == {"PATH"}


def test_beast_template_selects_no_taxonomy_fallback() -> None:
    """Jev decides on beast: the template an operator installs names no fallback."""
    template = (ROOT / "infra" / "beast" / "env.example").read_text().splitlines()

    assert "GE_API_TAXONOMY_FALLBACK_TRANSPORT=none" in template
    assert not [line for line in template if "SUBSCRIPTION_FALLBACK_ROUTES" in line]
