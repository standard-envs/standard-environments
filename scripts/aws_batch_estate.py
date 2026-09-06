"""Plan/apply isolated regional estates using the shared, locked S3 backend."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

import boto3

ACCOUNT = "304104589301"
HOME_REGION = "us-east-2"
ROOT = Path(__file__).resolve().parents[1]


def terraform(region: str, work: Path, *args: str, capture: bool = False) -> str:
    environment = {**os.environ, "TF_DATA_DIR": str(work / "terraform-data")}
    result = subprocess.run(
        ["terraform", f"-chdir={ROOT / 'infra/awsbatch/region'}", *args],
        env=environment,
        check=True,
        text=True,
        capture_output=capture,
    )
    return result.stdout if capture else ""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "apply", "outputs"])
    parser.add_argument("--regions", nargs="+")
    parser.add_argument("--profile", default="ge-awsbatch-deployer")
    parser.add_argument("--runner-digest")
    parser.add_argument("--egress-sidecar-digest")
    parser.add_argument("--cidr", default="10.200.0.0/16")
    parser.add_argument("--disk-gib", type=int)
    parser.add_argument("--image-map", type=Path)
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=HOME_REGION)
    if session.client("sts").get_caller_identity()["Account"] != ACCOUNT:
        raise SystemExit("refusing an unexpected AWS account")
    enabled = sorted(
        r["RegionName"] for r in session.client("ec2").describe_regions()["Regions"]
    )
    supported = set(session.get_available_regions("batch"))
    regions = args.regions or [r for r in enabled if r in supported]
    if not set(regions) <= set(enabled) & supported:
        raise SystemExit("requested region is not enabled and supported by AWS Batch")
    configuration_path = ROOT / ".ge-data" / "aws-estates" / "configuration.json"
    previous = (
        json.loads(configuration_path.read_text())
        if configuration_path.is_file()
        else {}
    )
    configurations = {r["region"]: r for r in previous.get("regions", [])}
    image_map = (
        json.loads(args.image_map.read_text())
        if args.image_map
        else {name: r.get("images", {}) for name, r in configurations.items()}
    )
    os.environ["AWS_PROFILE"] = args.profile
    for region in regions:
        work = ROOT / ".ge-data" / "aws-estates" / region
        work.mkdir(parents=True, exist_ok=True, mode=0o700)
        terraform(
            region,
            work,
            "init",
            "-input=false",
            "-reconfigure",
            f"-backend-config=bucket=ge-awsbatch-{ACCOUNT}-state-{HOME_REGION}",
            f"-backend-config=key=regions/{region}/terraform.tfstate",
            f"-backend-config=region={HOME_REGION}",
            "-backend-config=encrypt=true",
            "-backend-config=use_lockfile=true",
        )
        plan = work / "estate.tfplan"
        if args.action == "plan":
            outputs = json.loads(
                terraform(region, work, "output", "-json", capture=True)
            )
            current = outputs.get("configuration", {}).get("value", {})
            image = current.get("runner_image", "")
            digest = args.runner_digest or (
                image.split("@", 1)[1] if "@" in image else None
            )
            variables = {"region": region, "account_id": ACCOUNT, "cidr": args.cidr}
            variables["disk_gib"] = args.disk_gib or current.get("disk_gib", 100)
            if digest:
                variables["runner_digest"] = digest
            egress = current.get("egress_sidecar_image", "")
            egress_digest = args.egress_sidecar_digest or (
                egress.split("@", 1)[1] if "@" in egress else None
            )
            if egress_digest:
                variables["egress_sidecar_digest"] = egress_digest
            path = work / "variables.auto.tfvars.json"
            path.write_text(json.dumps(variables))
            terraform(
                region,
                work,
                "plan",
                "-input=false",
                f"-var-file={path}",
                f"-out={plan}",
            )
        elif args.action == "apply":
            if not plan.is_file():
                raise SystemExit(f"{region} has no saved plan; plan it first")
            terraform(region, work, "apply", "-input=false", str(plan))
        if args.action != "plan":
            configuration = json.loads(
                terraform(
                    region, work, "output", "-json", "configuration", capture=True
                )
            )
            configuration["images"] = image_map.get(region, {})
            configurations[region] = configuration
    if configurations:
        path = ROOT / ".ge-data" / "aws-estates" / "configuration.json"
        path.write_text(
            json.dumps(
                {
                    "account_id": ACCOUNT,
                    "home_region": HOME_REGION,
                    "enabled": False,
                    "profile": args.profile,
                    "regions": [configurations[r] for r in sorted(configurations)],
                },
                indent=2,
            )
        )
        print(f"Saved disabled application configuration: {path}")


if __name__ == "__main__":
    main()
