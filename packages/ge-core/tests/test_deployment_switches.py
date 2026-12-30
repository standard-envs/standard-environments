"""ge_core.deployment_switches: every hidden control says where it is on."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel

from ge_core.config import Settings
from ge_core.deployment_switches import (
    DEPLOYMENT_SWITCHES,
    DeploymentSwitch,
    SwitchIntent,
)

ROOT = Path(__file__).resolve().parents[3]
PROD_TEMPLATE = ROOT / "infra" / "main-vm" / "env.example"
PROD_COMPOSE = ROOT / "infra" / "main-vm" / "compose.yaml"
DEV_TEMPLATE = ROOT / ".env.local.example"
BEAST_TEMPLATE = ROOT / "infra" / "beast" / "env.example"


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


def compose_values() -> dict[str, str]:
    """Settings the main VM's compose file fixes itself, across its services: they
    arrive with the file and win over the secret."""
    services = yaml.safe_load(PROD_COMPOSE.read_text())["services"]
    values: dict[str, str] = {}
    # These two name their one queue in GE_WORKER_SERVES (test_main_vm_compose).
    for name, service in services.items():
        if name in ("score-worker", "finish-worker"):
            continue
        values.update(
            {
                name: str(value)
                for name, value in (service.get("environment") or {}).items()
            }
        )
    return values


def prod_values() -> dict[str, str]:
    """What production sets: the secret's template plus what compose fixes."""
    return {**prod_template(), **compose_values()}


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
    """Prod sets every required and prod-only row at its value, in the secret's
    template or the compose file, and no row in both."""
    assert template_problems(prod_values(), present=PROD_SETS) == []
    switches = {row.env for row in DEPLOYMENT_SWITCHES}
    assert sorted(switches & set(prod_template()) & set(compose_values())) == []


def test_the_dev_template_sets_every_dev_switch() -> None:
    """The laptop template sets every required and dev-only row, at its value."""
    assert template_problems(dev_template(), present=DEV_SETS) == []


def test_the_beast_worker_template_sets_every_dataset_worker_switch() -> None:
    """Beast's worker env sets each dataset-worker row, which no API report expects."""
    # The whole file is the worker's env: its header opens it and nothing closes it.
    values = template_values(BEAST_TEMPLATE, "orchestrator.env on beast", "\0")
    rows = {
        row.env: row
        for row in DEPLOYMENT_SWITCHES
        if row.intent is SwitchIntent.DATASET_WORKER
    }

    assert "GE_API_DATASET_REUSE_PREDECESSOR" in rows
    assert values.get("GE_API_DATASET_REUSE_PREDECESSOR") == "true"
    assert {env: values.get(env) for env in rows} == {
        env: row.prod_value for env, row in rows.items()
    }
    assert not any(
        row.expected_on(local=local) for row in rows.values() for local in (True, False)
    )


def test_production_serves_no_host_queue() -> None:
    """The hosted worker polls the shared, control and import queues, never a host
    queue: that one keeps its marker, locks and run trees on the worker's own disk."""
    row = next(row for row in DEPLOYMENT_SWITCHES if row.env == "GE_WORKER_SERVES")
    assert row.intent is SwitchIntent.PROD_ONLY
    assert row.prod_value is not None
    assert json.loads(row.prod_value) == ["shared", "control", "imports"]
    assert "host" not in json.loads(row.prod_value)
    # In the compose file, beside the tmpfs: a secret written later would leave the
    # worker polling a host queue between the two changes.
    assert compose_values()["GE_WORKER_SERVES"] == row.prod_value
    assert "GE_WORKER_SERVES" not in prod_template()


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


def test_provider_events_are_read_only_in_production() -> None:
    """Prod names provider event switches; a laptop cannot consume or publish them."""
    names = {
        "GE_GCPBATCH__EVENTS_TOPIC",
        "GE_WORKER_BATCH_EVENTS_SUBSCRIPTION",
        "GE_WORKER_RUN_EVENTS_SUBSCRIPTION",
        "GE_WORKER_RELAY_EVENTS_SUBSCRIPTION",
        "GE_WORKER_BUILD_EVENTS_RECOVERY_TOPIC",
        "GE_WORKER_PLUGIN_BATCH_EVENTS_TOPIC",
        "GE_WORKER_PLUGIN_BATCH_EVENTS_SUBSCRIPTION",
        "GE_WORKER_REFINEMENT_EVENTS_SUBSCRIPTION",
    }
    rows = {row.env: row for row in DEPLOYMENT_SWITCHES if row.env in names}
    assert set(rows) == names
    assert {row.intent for row in rows.values()} == {SwitchIntent.PROD_ONLY}
    assert names <= set(prod_values())
    assert names.isdisjoint(dev_template())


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


def test_search_build_requires_opt_in_and_complete_coordinates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VM metadata alone cannot authorize builds, even after a rollback."""
    target = {"project": "test", "region": "us-east1", "job": "ge-search-v2-build"}
    for name, value in target.items():
        monkeypatch.setenv(f"GE_SEARCH_V2_BUILD_{name.upper()}", value)
    switch = "GE_SEARCH_V2_BUILD_ENABLED"
    monkeypatch.setenv(switch, "true")
    assert getattr(Settings(_env_file=None), "search_v2_build_target", None) == target
    for name in target:
        with monkeypatch.context() as env:
            key = f"GE_SEARCH_V2_BUILD_{name.upper()}"
            env.delenv(key)
            assert Settings(_env_file=None).search_v2_build_target is None
            env.setenv(key, "  ")
            assert Settings(_env_file=None).search_v2_build_target is None
    monkeypatch.delenv(switch)
    assert Settings(_env_file=None).search_v2_build_target is None
    for value in ("false", "", "  "):
        monkeypatch.setenv(switch, value)
        settings = Settings(_env_file=None)
        assert settings.search_v2_build_target is None
        assert settings.search_v2_build_coordinates == target
