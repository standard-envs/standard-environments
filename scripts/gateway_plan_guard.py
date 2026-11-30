"""Admit a gateway plan Deploy may apply: new versions of the secrets the gateway
service mounts as files, and that service rolled to a revision mounting them."""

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
        if change["address"] == service and actions == ["update"]:
            continue
        if (
            change["type"] == SECRET_VERSION
            and actions in VERSION_ACTIONS
            and _secret_id(change) in mounted
        ):
            continue
        refused.append(f"{change['address']} ({'/'.join(actions)})")
    return changing, refused


def main(argv: list[str] | None = None) -> int:
    """Read `terraform show -json <plan>` on stdin and print apply=true|false."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", required=True, help="the service's address")
    args = parser.parse_args(argv)
    changing, refused = judge(json.load(sys.stdin), args.service)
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
