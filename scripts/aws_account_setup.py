"""Read the execution estate's EC2 quota and any open requests. Read-only.

Quota increases are never requested from here (principal, 2026-09-08): the
previous account was suspended after automated capacity and region requests.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

STANDARD_CPUS = "L-1216C47A"


def aws(*args: str, region: str) -> dict | list:
    result = subprocess.run(
        ["aws", *args, "--region", region, "--output", "json", "--no-cli-pager"],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout or "{}")


def inspect_region(region: str) -> dict:
    quota = aws(
        "service-quotas",
        "get-service-quota",
        "--service-code",
        "ec2",
        "--quota-code",
        STANDARD_CPUS,
        region=region,
    )["Quota"]
    history = aws(
        "service-quotas",
        "list-requested-service-quota-change-history-by-quota",
        "--service-code",
        "ec2",
        "--quota-code",
        STANDARD_CPUS,
        region=region,
    )["RequestedQuotas"]
    return {
        "region": region,
        "approved_vcpus": quota["Value"],
        "open_requests": [
            {k: r.get(k) for k in ("Id", "DesiredValue", "Status", "CaseId")}
            for r in history
            if r["Status"] in ("PENDING", "CASE_OPENED")
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--regions", nargs="+", default=["us-east-2"])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    identity = aws("sts", "get-caller-identity", region=args.regions[0])
    rows = [inspect_region(region) for region in args.regions]
    for row in rows:
        print(json.dumps(row), flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps({"account": identity["Account"], "regions": rows}, indent=2)
    )


if __name__ == "__main__":
    main()
