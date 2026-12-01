"""scripts/gateway_plan_guard.py: which gateway plans Deploy may apply on its own."""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
SERVICE = "google_cloud_run_v2_service.gateway"
PROXY = "google_cloud_run_v2_service.runtime_proxy"
PROJECT = "projects/general-envs-poc-20260824/secrets/"


def _guard():
    """Load the guard script by path."""
    spec = importlib.util.spec_from_file_location(
        "gateway_plan_guard", ROOT / "scripts" / "gateway_plan_guard.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _service(actions: list[str]) -> dict[str, Any]:
    """The service's change as `terraform show -json` gave it on 2026-11-30."""
    volumes = [
        {"name": "config", "secret": [{"secret": "ge-litellm-poc-config"}]},
        {"name": "cloudsql", "secret": []},
        {"name": "callbacks", "secret": [{"secret": "ge-litellm-poc-callbacks"}]},
    ]
    return {
        "address": SERVICE,
        "type": "google_cloud_run_v2_service",
        "change": {"actions": actions, "after": {"template": [{"volumes": volumes}]}},
    }


def _version(name: str, secret: str, actions: list[str]) -> dict[str, Any]:
    """A secret version's change, its secret named by full path as the plan does,
    and abandoned rather than destroyed as `main.tf` declares it."""
    values = {"secret": PROJECT + secret, "deletion_policy": "ABANDON"}
    return {
        "address": f"google_secret_manager_secret_version.{name}",
        "type": "google_secret_manager_secret_version",
        "change": {"actions": actions, "before": values, "after": values},
    }


def _other(address: str, actions: list[str]) -> dict[str, Any]:
    """Any other resource's change."""
    return {
        "address": address,
        "type": address.split(".")[0],
        "change": {"actions": actions, "before": {}, "after": {}},
    }


#: The 2026-11-30 plan: three mounted files replaced, the service updated in place.
STALE_CALLBACK = [
    _service(["update"]),
    _version("callbacks", "ge-litellm-poc-callbacks", ["delete", "create"]),
    _version("call_records", "ge-litellm-poc-callbacks", ["delete", "create"]),
    _version("config", "ge-litellm-poc-config", ["delete", "create"]),
    _version("cache_rules", "ge-litellm-poc-callbacks", ["no-op"]),
    _version("openrouter_api_key", "ge-litellm-poc-openrouter-api-key", ["no-op"]),
    _other("google_sql_database_instance.litellm", ["no-op"]),
]


def _run(
    changes: list[dict[str, Any]], capsys: pytest.CaptureFixture[str], *flags: str
):
    """Run the guard's CLI on a plan and return its exit code, stdout and stderr."""
    guard = _guard()
    stdin = sys.stdin
    sys.stdin = io.StringIO(json.dumps({"resource_changes": changes}))
    try:
        code = guard.main(["--service", SERVICE, *flags])
    finally:
        sys.stdin = stdin
    out = capsys.readouterr()
    return code, out.out.strip(), out.err


def test_the_stale_callback_plan_is_applied(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """New versions of mounted files and the service's new revision are admitted."""
    assert _run(STALE_CALLBACK, capsys)[:2] == (0, "apply=true")


def test_a_plan_that_changes_nothing_applies_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With every change a no-op there is nothing to apply and no refusal."""
    quiet = [_service(["no-op"]), STALE_CALLBACK[4], STALE_CALLBACK[6]]
    assert _run(quiet, capsys)[:2] == (0, "apply=false")


@pytest.mark.parametrize(
    "change",
    [
        _version("openrouter_api_key", "ge-litellm-poc-openrouter-api-key", ["create"]),
        _version("database_url", "ge-litellm-poc-database-url", ["delete", "create"]),
        _version("database_url", "ge-litellm-poc-database-url", ["update"]),
        _other("google_sql_database_instance.litellm", ["update"]),
        _other("google_storage_bucket.call_records", ["delete"]),
        _service(["delete", "create"]),
    ],
)
def test_any_other_change_is_refused_with_the_runbook(
    change: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """A provider key, the database, a bucket or a new service goes by hand."""
    plan = [c for c in STALE_CALLBACK if c["address"] != change["address"]] + [change]
    code, out, err = _run(plan, capsys)
    assert (code, out) == (1, "")
    assert change["address"] in err
    assert "okf/runbooks/platform-gateway-cloud-run.md" in err


@pytest.mark.parametrize(
    ("name", "secret"),
    [
        ("config", "ge-litellm-poc-config"),
        # Review finding 2026-11-30: -target pulls in the service's depends_on, so the
        # env-var secrets' versions are in the gateway job's plan too.
        ("database_url", "ge-litellm-poc-database-url"),
    ],
)
def test_abandoning_any_secret_version_is_applied(
    name: str, secret: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A new `deletion_policy` on any secret version only rewrites the state, so Deploy
    applies it; any other in-place change to that version still goes by hand."""
    abandon = _version(name, secret, ["update"])
    secret = abandon["change"]["before"]
    abandon["change"]["before"] = {**secret, "deletion_policy": "DELETE"}
    abandon["change"]["after"] = {**secret, "deletion_policy": "ABANDON"}
    disabled = copy.deepcopy(abandon)
    disabled["change"]["after"]["enabled"] = False
    unchanged = copy.deepcopy(abandon)
    unchanged["change"]["after"]["deletion_policy"] = "DELETE"
    # Review finding 2026-11-30: a state-only change back to DELETE is refused too.
    lowered = copy.deepcopy(abandon)
    lowered["change"]["before"]["deletion_policy"] = "ABANDON"
    lowered["change"]["after"]["deletion_policy"] = "DELETE"
    rest = [c for c in STALE_CALLBACK if c["address"] != abandon["address"]]

    assert _run(rest + [abandon], capsys)[:2] == (0, "apply=true")
    for refused in (disabled, unchanged, lowered):
        code, _, err = _run(rest + [refused], capsys)
        assert code == 1 and abandon["address"] in err


def test_a_replace_while_the_state_still_destroys_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Terraform destroys a replaced version with the policy in its state, so a replace
    of a version still on DELETE (the 2026-11-30 apply) goes by hand."""
    plan = copy.deepcopy(STALE_CALLBACK)
    plan[1]["change"]["before"] = {
        **plan[1]["change"]["before"],
        "deletion_policy": "DELETE",
    }

    code, _, err = _run(plan, capsys)

    assert code == 1 and plan[1]["address"] in err


def test_a_plan_without_the_service_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A plan that never reached the service is not this step's plan."""
    code, _, err = _run(STALE_CALLBACK[1:], capsys)
    assert code == 1 and f"{SERVICE} is not in the plan" in err


def _proxy(actions: list[str]) -> dict[str, Any]:
    """The runtime facade's change: a new image and no mounted files."""

    def template(image: str) -> dict[str, Any]:
        """A service template running *image*."""
        return {"template": [{"containers": [{"image": image}]}]}

    return {
        "address": PROXY,
        "type": "google_cloud_run_v2_service",
        "change": {
            "actions": actions,
            "before": template("gateway-runtime@sha256:67d64307"),
            "after": template("gateway-runtime@sha256:170994f4"),
        },
    }


def test_the_runtime_proxys_new_image_is_applied_with_the_gateway(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """2026-12-01: #2479's runtime_proxy image sat unapplied for ten days, since Deploy
    only warned of it; an in-place update of either named service is now admitted."""
    both = ("--service", PROXY)

    assert _run(STALE_CALLBACK + [_proxy(["update"])], capsys, *both)[:2] == (
        0,
        "apply=true",
    )
    code, _, err = _run(STALE_CALLBACK + [_proxy(["delete", "create"])], capsys, *both)
    assert code == 1 and PROXY in err
    code, _, err = _run(STALE_CALLBACK, capsys, *both)
    assert code == 1 and f"{PROXY} is not in the plan" in err


def test_deploy_reads_from_state_exactly_the_variables_with_no_value() -> None:
    """The plan needs every variable that has no default and no tfvars value; Deploy
    supplies those, and only those, from the state's provider-key versions."""
    tf = ROOT / "infra" / "litellm" / "gcp"
    declared = re.findall(
        r'variable "(\w+)" \{(.*?)\n\}', (tf / "variables.tf").read_text(), re.S
    )
    no_default = {name for name, body in declared if "default" not in body}
    given = {
        line.split("=")[0].strip()
        for path in tf.glob("*.auto.tfvars")
        for line in path.read_text().splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    keys = (ROOT / "scripts" / "gateway_provider_keys.sh").read_text()
    loop = re.search(r"for name in ([\w ]+); do", keys)
    assert loop is not None
    assert set(loop.group(1).split()) == no_default - given
