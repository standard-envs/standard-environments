"""Admit a gateway plan Deploy may apply: new versions of the files the gateway mounts,
state-only changes to any secret version, and in-place updates of the service."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

SECRET_VERSION = "google_secret_manager_secret_version"
#: Terraform replaces a version whose data changed; a new file is a create.
VERSION_ACTIONS = (["create"], ["delete", "create"], ["create", "delete"])
#: The policy a replaced version must hold in state, so a replace never destroys it.
KEPT = "ABANDON"
#: What a plan shows for a resource it leaves alone or a data source it reads.
UNCHANGED = (["no-op"], ["read"])
#: Fields only Terraform's state holds: changing one calls no API.
STATE_ONLY = frozenset({"deletion_policy"})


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
    """Whether an in-place update changes nothing but fields Terraform keeps in its
    own state, so applying it rewrites the state and leaves the resource alone."""
    before = change["change"].get("before") or {}
    after = change["change"].get("after") or {}
    if any((change["change"].get("after_unknown") or {}).values()):
        return False
    fields = (before.keys() | after.keys()) - STATE_ONLY
    if any(before.get(field) != after.get(field) for field in fields):
        return False
    return any(before.get(field) != after.get(field) for field in STATE_ONLY)


def _abandons(change: dict[str, Any]) -> bool:
    """Whether the change leaves the version on ABANDON, never lowering it to a
    policy that would destroy or disable the version on a later replace."""
    return (change["change"].get("after") or {}).get("deletion_policy") == KEPT


def _kept(change: dict[str, Any]) -> bool:
    """Whether a replace leaves the old version alone: Terraform destroys with the
    policy in state, so a version still on DELETE would strand its revision."""
    if "delete" not in change["change"]["actions"]:
        return True
    return (change["change"]["before"] or {}).get("deletion_policy") == KEPT


def judge(plan: dict[str, Any], service: str) -> tuple[bool, list[str]]:
    """Whether the plan changes anything, and each change outside the files and
    revision this step owns; an empty refusal list admits the plan."""
    changes = plan.get("resource_changes") or []
    found = [c for c in changes if c["address"] == service]
    if not found:
        return False, [f"{service} is not in the plan"]
    mounted = mounted_secrets(found[0])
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
        if change["address"] == service and actions == ["update"]:
            continue
        if change["type"] == SECRET_VERSION and (
            (
                _secret_id(change) in mounted
                and actions in VERSION_ACTIONS
                and _kept(change)
            )
            # Any version: -target also pulls in the env-var secrets in depends_on.
            or (actions == ["update"] and _state_only(change) and _abandons(change))
        ):
            continue
        refused.append(f"{change['address']} ({'/'.join(actions)})")
    return changing, refused


def main(argv: list[str] | None = None) -> int:
    """Read `terraform show -json <plan>` on stdin and print apply=true|false, or with
    `--pending` warn of each change an untargeted plan leaves for a hand apply."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", required=True, help="the service's address")
    parser.add_argument(
        "--pending", action="store_true", help="warn of changes Deploy leaves alone"
    )
    args = parser.parse_args(argv)
    changing, refused = judge(json.load(sys.stdin), args.service)
    if args.pending:
        for change in refused:
            print(
                "::warning::infra/litellm/gcp change left for a hand apply "
                f"(okf/runbooks/platform-gateway-cloud-run.md section 1): {change}"
            )
        return 0
    if refused:
        print(
            "gateway: the plan changes more than the gateway's files and revision; "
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
