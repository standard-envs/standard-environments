"""Admit a gateway plan Deploy may apply: new versions of the files the services mount,
state-only changes to secret versions, and in-place updates of the services and jobs."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

SECRET_VERSION = "google_secret_manager_secret_version"
#: Terraform replaces a version whose data changed; a new file is a create.
VERSION_ACTIONS = (["create"], ["delete", "create"], ["create", "delete"])
#: What a plan shows for a resource it leaves alone or a data source it reads.
UNCHANGED = (["no-op"], ["read"])
#: Fields only Terraform's state holds: changing one calls no API.
STATE_ONLY = frozenset({"deletion_policy"})
DIRECT_GRANT = (
    'google_secret_manager_secret_iam_member.gateway_reads["direct-database-url"]'
)


def mounted_secrets(service: dict[str, Any]) -> set[str]:
    """Secret ids the service's planned revision mounts as file volumes."""
    after = service["change"]["after"] or {}
    return {
        secret["secret"]
        for template in after.get("template") or []
        for volume in template.get("volumes") or []
        for secret in volume.get("secret") or []
    }


def _secret_id(change: dict[str, Any]) -> str:
    """The short secret id a version belongs to, from `projects/<p>/secrets/<id>`."""
    values = change["change"]["after"] or change["change"]["before"] or {}
    return str(values.get("secret", "")).rsplit("/secrets/", 1)[-1]


def _state_only(change: dict[str, Any]) -> bool:
    """Whether an in-place update changes only fields Terraform keeps in its own state;
    the provider also re-sends `:enable`, a no-op on an enabled version."""
    before = change["change"].get("before") or {}
    after = change["change"].get("after") or {}
    if any((change["change"].get("after_unknown") or {}).values()):
        return False
    fields = (before.keys() | after.keys()) - STATE_ONLY
    if any(before.get(field) != after.get(field) for field in fields):
        return False
    return any(before.get(field) != after.get(field) for field in STATE_ONLY)


def _direct_url_change(change: dict[str, Any], gateway: dict[str, Any]) -> bool:
    """Admit the direct URL secret, its versions, and the gateway's accessor grant."""
    service = gateway.get("change", {}).get("after") or {}
    name, project = service.get("name"), service.get("project")
    templates = service.get("template") or []
    if (
        not isinstance(name, str)
        or not name
        or not isinstance(project, str)
        or not project
        or len(templates) != 1
    ):
        return False
    account = f"{name}@{project}.iam.gserviceaccount.com"
    if templates[0].get("service_account") != account:
        return False
    short_id = f"{name}-direct-database-url"
    secret_id = f"projects/{project}/secrets/{short_id}"
    address, kind = change["address"], change["type"]
    actions = change["change"]["actions"]
    after = change["change"].get("after") or {}
    if address == 'google_secret_manager_secret.gateway["direct-database-url"]':
        return (
            kind == "google_secret_manager_secret"
            and actions == ["create"]
            and after.get("project") == project
            and after.get("secret_id") == short_id
        )
    if address == "google_secret_manager_secret_version.direct_database_url":
        return (
            kind == SECRET_VERSION
            and actions in VERSION_ACTIONS
            and after.get("secret") == secret_id
            and after.get("enabled") is True
        )
    if address == DIRECT_GRANT:
        return (
            kind == "google_secret_manager_secret_iam_member"
            and actions == ["create"]
            and after.get("secret_id") == secret_id
            and after.get("role") == "roles/secretmanager.secretAccessor"
            and after.get("member") == f"serviceAccount:{account}"
        )
    return False


def judge(plan: dict[str, Any], services: list[str]) -> tuple[bool, list[str]]:
    """Whether the plan changes anything, and each change outside the files and
    revisions this step owns; an empty refusal list admits the plan."""
    changes = plan.get("resource_changes") or []
    found = {c["address"]: c for c in changes if c["address"] in services}
    missing = [f"{s} is not in the plan" for s in services if s not in found]
    if missing:
        return False, missing
    mounted = set().union(*(mounted_secrets(c) for c in found.values()))
    refused: list[str] = []
    changing = False
    for change in changes:
        actions = change["change"]["actions"]
        if actions in UNCHANGED:
            continue
        changing = True
        # Review finding 2026-11-30 (admit volume changes only): that would refuse the
        # first apply, which also carries #2479's image and #1892's cpu_idle. A merged
        # PR is the review for a revision change, as it is for an image release.
        if change["address"] in services and actions == ["update"]:
            continue
        if _direct_url_change(
            change, found.get("google_cloud_run_v2_service.gateway", {})
        ):
            continue
        # terraform_roots.py check-plan, run on this plan first, already refused any
        # version it destroys or leaves on a policy other than ABANDON (review
        # 2026-12-01: test_the_plan_step_refuses_a_file_version_on_delete fails if
        # the step drops that check, so the guard keeps no copy of it).
        if change["type"] == SECRET_VERSION and (
            (_secret_id(change) in mounted and actions in VERSION_ACTIONS)
            # Any version: -target also pulls in the env-var secrets in depends_on.
            or (actions == ["update"] and _state_only(change))
        ):
            continue
        refused.append(f"{change['address']} ({'/'.join(actions)})")
    return changing, refused


def main(argv: list[str] | None = None) -> int:
    """Read `terraform show -json <plan>` on stdin and print apply=true|false."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--service", action="append", required=True, help="a service or job's address"
    )
    args = parser.parse_args(argv)
    changing, refused = judge(json.load(sys.stdin), args.service)
    if refused:
        print(
            "gateway: the plan changes more than the services, jobs and mounted files; "
            "apply it by hand (okf/runbooks/platform-gateway-cloud-run.md section 1): "
            + ", ".join(refused),
            file=sys.stderr,
        )
        return 1
    print(f"gateway: {'applying' if changing else 'nothing to apply'}", file=sys.stderr)
    print(f"apply={'true' if changing else 'false'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
