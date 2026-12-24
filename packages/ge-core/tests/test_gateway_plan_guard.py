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
from unittest.mock import patch

import pytest
import yaml

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/litellm/gcp/*.auto.tfvars",)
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


def _roots():
    """Load the plan check that runs immediately before the gateway guard."""
    spec = importlib.util.spec_from_file_location(
        "terraform_roots", ROOT / "scripts" / "terraform_roots.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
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


def _direct_url_plan() -> list[dict[str, Any]]:
    """A gateway and the one new secret, version and accessor it needs."""
    service = _service(["update"])
    gateway = service["change"]["after"]
    gateway["name"] = "ge-litellm-poc"
    gateway["project"] = "general-envs-poc-20260824"
    gateway["template"][0]["service_account"] = (
        "ge-litellm-poc@general-envs-poc-20260824.iam.gserviceaccount.com"
    )
    secret = _other(
        'google_secret_manager_secret.gateway["direct-database-url"]', ["create"]
    )
    secret["change"]["after"] = {
        "secret_id": "ge-litellm-poc-direct-database-url",
        "project": "general-envs-poc-20260824",
    }
    version = _version(
        "direct_database_url", "ge-litellm-poc-direct-database-url", ["create"]
    )
    version["mode"] = "managed"
    version["change"]["after"]["enabled"] = True
    version["change"]["before"] = copy.deepcopy(version["change"]["after"])
    grant = _other(
        'google_secret_manager_secret_iam_member.gateway_reads["direct-database-url"]',
        ["create"],
    )
    grant["change"]["after"] = {
        "secret_id": PROJECT + "ge-litellm-poc-direct-database-url",
        "role": "roles/secretmanager.secretAccessor",
        "member": "serviceAccount:" + gateway["template"][0]["service_account"],
    }
    return [service, secret, version, grant]


def test_direct_url_secret_and_gateway_grant_are_admitted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Deploy can create the socket URL secret and grant it to the gateway."""
    assert _run(_direct_url_plan(), capsys)[:2] == (0, "apply=true")


@pytest.mark.parametrize(
    ("index", "field", "value"),
    [
        (1, "secret_id", "ge-litellm-poc-neighbor"),
        (1, "secret_id", None),
        (1, "project", "another-project"),
        (2, "secret", PROJECT + "ge-litellm-poc-neighbor"),
        (2, "enabled", False),
        (3, "secret_id", PROJECT + "ge-litellm-poc-neighbor"),
        (3, "member", "serviceAccount:other@example.iam.gserviceaccount.com"),
        (3, "role", "roles/secretmanager.admin"),
    ],
)
def test_direct_url_rejects_neighbor_resources(
    index: int, field: str, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A neighboring secret, project, grantee or broader role remains refused."""
    plan = _direct_url_plan()
    plan[index]["change"]["after"][field] = value
    code, _, error = _run(plan, capsys)
    assert code == 1 and plan[index]["address"] in error


@pytest.mark.parametrize("index", [1, 3])
@pytest.mark.parametrize(
    "actions", [["update"], ["delete"], ["delete", "create"], ["create", "delete"]]
)
def test_direct_url_secret_and_grant_only_allow_creation(
    index: int, actions: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """The gateway job refuses updates, deletions and replacements."""
    plan = _direct_url_plan()
    change = plan[index]["change"]
    change["actions"] = actions
    change["before"] = copy.deepcopy(change["after"])
    if actions == ["delete"]:
        change["after"] = None
    code, _, error = _run(plan, capsys)
    assert code == 1 and plan[index]["address"] in error


def test_direct_url_rejects_a_different_gateway_identity(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Changing the service and grant together cannot admit another account."""
    plan = _direct_url_plan()
    account = "other@general-envs-poc-20260824.iam.gserviceaccount.com"
    plan[0]["change"]["after"]["template"][0]["service_account"] = account
    plan[3]["change"]["after"]["member"] = f"serviceAccount:{account}"
    code, _, error = _run(plan, capsys)
    assert code == 1 and plan[3]["address"] in error


def test_direct_url_version_replacement_keeps_the_old_version(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Version rotation cannot destroy a secret used by an older revision."""
    plan = _direct_url_plan()
    version = plan[2]["change"]
    version["actions"] = ["delete", "create"]
    assert _run(plan, capsys)[:2] == (0, "apply=true")
    assert _roots().lost_versions({"resource_changes": plan}) == []
    version["before"]["deletion_policy"] = "DELETE"
    assert plan[2]["address"] in _roots().lost_versions({"resource_changes": plan})[0]


def test_direct_url_version_must_be_planned_on_abandon() -> None:
    """The preceding plan check refuses a version planned with DELETE."""
    plan = _direct_url_plan()
    plan[2]["change"]["after"]["deletion_policy"] = "DELETE"
    assert plan[2]["address"] in _roots().lost_versions({"resource_changes": plan})[0]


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
    rest = [c for c in STALE_CALLBACK if c["address"] != abandon["address"]]

    assert _run(rest + [abandon], capsys)[:2] == (0, "apply=true")
    for refused in (disabled, unchanged):
        code, _, err = _run(rest + [refused], capsys)
        assert code == 1 and abandon["address"] in err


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


def test_deploy_updates_every_cloud_run_resource_of_the_gateway_root() -> None:
    """STA-1500: a new image merged for a job Deploy does not name never reaches it, and
    the drift check then fails the release."""
    root = ROOT / "infra" / "litellm" / "gcp"
    declared = {
        ".".join(found)
        for path in root.glob("*.tf")
        for found in re.findall(
            r'^resource "(google_cloud_run_v2_(?:service|job))" "(\w+)"',
            path.read_text(),
            re.M,
        )
    }
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "deploy.yml").read_text()
    )
    assert {SERVICE, PROXY} < declared
    assert set(workflow["jobs"]["gateway"]["env"]["SERVICES"].split()) == declared


def test_a_sync_jobs_new_image_is_applied_with_the_gateway(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A job's in-place update is admitted; replacing the job is refused."""
    address = "google_cloud_run_v2_job.catalog_sync"

    def job(actions: list[str]) -> dict[str, Any]:
        """The job's change, its containers one template deeper than a service's."""
        containers = [{"image": "catalog-sync@sha256:44f271fb"}]
        after = {"template": [{"template": [{"containers": containers}]}]}
        kind = "google_cloud_run_v2_job"
        change = {"actions": actions, "after": after}
        return {"address": address, "type": kind, "change": change}

    named = ("--service", address)
    assert _run([_service(["no-op"]), job(["update"])], capsys, *named)[:2] == (
        0,
        "apply=true",
    )
    code, _, err = _run(
        [_service(["no-op"]), job(["delete", "create"])], capsys, *named
    )
    assert code == 1 and address in err


def test_deploy_reads_from_state_exactly_the_variables_with_no_value() -> None:
    """The plan needs every variable with no default or tfvars value; Deploy supplies
    them via the gateway job's TF_VAR_* env and the state provider-key script."""
    tf = ROOT / "infra" / "litellm" / "gcp"
    declared = re.findall(
        r'variable "(\w+)" \{(.*?)\n\}', (tf / "variables.tf").read_text(), re.S
    )
    no_default = {name for name, body in declared if "default" not in body}
    given = {
        line.split("=")[0].strip()
        for path in scanned_files(ROOT, SCANS, untracked=True)
        for line in path.read_text().splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "deploy.yml").read_text()
    )
    gateway_env = workflow["jobs"]["gateway"]["env"]
    workflow_vars = {
        key.removeprefix("TF_VAR_") for key in gateway_env if key.startswith("TF_VAR_")
    }
    assert workflow_vars <= no_default - given
    keys = (ROOT / "scripts" / "gateway_provider_keys.sh").read_text()
    loop = re.search(r"for name in ([\w ]+); do", keys)
    assert loop is not None
    state_vars = set(loop.group(1).split())
    assert state_vars.isdisjoint(workflow_vars)
    assert state_vars == no_default - given - workflow_vars
