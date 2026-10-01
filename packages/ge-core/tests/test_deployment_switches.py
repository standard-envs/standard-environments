"""ge_core.deployment_switches: every hidden control says where it is on."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel

from ge_core.config import Settings
from ge_core.deployment_switches import (
    DEPLOYMENT_SWITCHES,
    DeploymentSwitch,
    SwitchIntent,
)

ROOT = Path(__file__).resolve().parents[3]
PROD_TEMPLATE = ROOT / "infra" / "main-vm" / "env.example"
DEV_TEMPLATE = ROOT / ".env.local.example"


def template_values(
    path: Path, start: str, end: str, *, uncomment: bool = False
) -> dict[str, str]:
    """Key/value lines between two section markers, as an operator copies them."""
    values: dict[str, str] = {}
    inside = False
    for line in path.read_text().splitlines():
        if start in line:
            inside = True
            continue
        if end in line:
            break
        if uncomment:
            line = line.removeprefix("# ")
        if (
            not inside
            or not line.strip()
            or line.lstrip().startswith("#")
            or "=" not in line
        ):
            continue
        name, _, value = line.partition("=")
        values[name.strip()] = value.split(" #")[0].strip()
    return values


def prod_template(path: Path = PROD_TEMPLATE) -> dict[str, str]:
    """The control-plane block of the main VM's env template."""
    return template_values(path, "--- /etc/ge/control-plane.env", "--- /etc/ge/web.env")


def dev_template() -> dict[str, str]:
    """The owner's shared-mode block of the laptop env template."""
    return template_values(
        DEV_TEMPLATE, "--- Shared mode", "--- Isolated mode", uncomment=True
    )


def template_problems(
    values: dict[str, str], *, present: set[SwitchIntent]
) -> list[str]:
    """A template's missing or mis-valued switches, and ones it must omit."""
    problems = []
    for row in DEPLOYMENT_SWITCHES:
        if row.intent not in present:
            if row.env in values:
                problems.append(f"{row.env} is {row.intent.value} but set")
        elif row.env not in values:
            problems.append(f"{row.env} is missing")
        elif row.prod_value is not None and values[row.env] != row.prod_value:
            problems.append(f"{row.env}={values[row.env]}, expected {row.prod_value}")
    return problems


PROD_SETS = {SwitchIntent.REQUIRED, SwitchIntent.PROD_ONLY}
DEV_SETS = {SwitchIntent.REQUIRED, SwitchIntent.DEV_ONLY}


def test_the_prod_template_sets_every_prod_switch() -> None:
    """Prod's env template sets every required and prod-only row, at its value."""
    assert template_problems(prod_template(), present=PROD_SETS) == []


def test_the_dev_template_sets_every_dev_switch() -> None:
    """The laptop template sets every required and dev-only row, at its value."""
    assert template_problems(dev_template(), present=DEV_SETS) == []


@pytest.mark.parametrize(
    "row",
    [
        row
        for row in DEPLOYMENT_SWITCHES
        if row.intent is SwitchIntent.REQUIRED and row.prod_value is not None
    ],
    ids=lambda row: row.env,
)
def test_contributor_template_sets_required_scalar_switches(
    row: DeploymentSwitch,
) -> None:
    """Contributor trials retain the registry's non-secret required behavior."""
    values = template_values(DEV_TEMPLATE, "--- Developer mode", "--- Shared mode")
    assert values.get(row.env) == row.prod_value


def test_a_switch_off_somewhere_says_why() -> None:
    """A row that is not required everywhere must carry a reason."""
    with pytest.raises(ValueError, match="GE_API_IMAGE_BUILD_HOST is dev-only"):
        DeploymentSwitch(
            "api", "image_build_host", "a build host", SwitchIntent.DEV_ONLY
        )
    assert all(
        (row.reason or "").strip()
        for row in DEPLOYMENT_SWITCHES
        if row.intent is not SwitchIntent.REQUIRED
    )


def test_a_dev_only_switch_is_absent_from_the_prod_template(tmp_path: Path) -> None:
    """A dev-only switch leaking into prod's template is named."""
    leaked = tmp_path / "env.example"
    leaked.write_text(
        PROD_TEMPLATE.read_text().replace(
            "# --- /etc/ge/web.env",
            "GE_API_IMAGE_BUILD_HOST=beast\n# --- /etc/ge/web.env",
        )
    )

    assert "GE_API_IMAGE_BUILD_HOST is dev-only but set" in template_problems(
        prod_template(leaked), present=PROD_SETS
    )


def test_env_names_derive_from_scope_and_field() -> None:
    """Each env name comes from its scope prefix and field path, once."""
    names = {row.env for row in DEPLOYMENT_SWITCHES}
    assert {
        "GE_HARNESS_VERSIONS_ENABLED",
        "GE_RUNNER__ALLOWED_LANES",
        "GE_API_IMAGE_LIVENESS_CHECK",
        "GE_WORKER_MAX_LAUNCHES_PER_TICK",
    } <= names
    assert len(names) == len(DEPLOYMENT_SWITCHES)


def hidden_controls(model: type[BaseModel], prefix: str) -> list[str]:
    """Env names of every bool field defaulting False, nested models included."""
    names = []
    for name, field in model.model_fields.items():
        env = f"{prefix}{name.upper()}"
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            names += hidden_controls(annotation, f"{env}__")
        elif annotation is bool and field.default is False:
            names.append(env)
    return names


def undeclared(names: list[str]) -> list[str]:
    """Names no registry row covers, exactly or as a nested field of a whole value."""
    rows = {row.env for row in DEPLOYMENT_SWITCHES}
    return [
        name
        for name in names
        if name not in rows and not any(name.startswith(f"{row}__") for row in rows)
    ]


def test_every_hidden_core_control_declares_where_it_is_on() -> None:
    """Every core bool defaulting off has a row, so the next switch costs one."""
    assert undeclared(hidden_controls(Settings, "GE_")) == []


def test_the_aws_switch_reads_on_only_for_a_complete_estate() -> None:
    """An unset AWS estate reads as off, not as a truthy settings object."""
    row = next(row for row in DEPLOYMENT_SWITCHES if row.env == "GE_AWSBATCH")
    assert row.on is not None
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert row.on(row.value(settings)) is False
