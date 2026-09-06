"""Inventory AWS and idempotently request the execution estate's quotas."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
from pathlib import Path

ACCOUNT = "304104589301"
STANDARD_CPUS = "L-1216C47A"


def aws(*args: str, region: str = "us-east-2") -> dict | list:
    result = subprocess.run(
        ["aws", *args, "--region", region, "--output", "json", "--no-cli-pager"],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout or "{}")


def inspect_region(region: str, target: int, request: bool) -> dict:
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
    pending = [r for r in history if r["Status"] in ("PENDING", "CASE_OPENED")]
    row = {
        "region": region,
        "approved_vcpus": quota["Value"],
        "target_vcpus": target,
        "requests": [
            {k: r.get(k) for k in ("Id", "DesiredValue", "Status", "CaseId")}
            for r in pending
        ],
    }
    if request and quota["Value"] < target and not pending:
        response = aws(
            "service-quotas",
            "request-service-quota-increase",
            "--service-code",
            "ec2",
            "--quota-code",
            STANDARD_CPUS,
            "--desired-value",
            str(target),
            region=region,
        )["RequestedQuota"]
        row["requests"].append(
            {k: response.get(k) for k in ("Id", "DesiredValue", "Status", "CaseId")}
        )
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request-quotas", action="store_true")
    parser.add_argument("--request-region", default="us-east-2")
    parser.add_argument("--target-vcpus", type=int, default=2000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    identity = aws("sts", "get-caller-identity")
    if identity["Account"] != ACCOUNT:
        raise SystemExit("refusing setup in a different AWS account")
    regions = sorted(r["RegionName"] for r in aws("ec2", "describe-regions")["Regions"])
    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            pool.submit(
                inspect_region,
                r,
                args.target_vcpus,
                args.request_quotas and r == args.request_region,
            ): r
            for r in regions
        }
        for future in concurrent.futures.as_completed(futures):
            region = futures[future]
            try:
                row = future.result()
            except Exception as exc:
                row = {"region": region, "error": str(exc)}
            rows.append(row)
            print(json.dumps(row), flush=True)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps({"account": ACCOUNT, "regions": rows}, indent=2)
            )
    if any("error" in row for row in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
