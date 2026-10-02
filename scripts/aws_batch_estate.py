"""Bootstrap, plan and apply the AWS Batch estate in whichever account STS reports.

Quotas are read, never requested (principal, 2026-09-08); see docs/implementation."""

from __future__ import annotations

import argparse
import configparser
import json
import os
import subprocess
import tempfile
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[1]
GLOBAL = ROOT / "infra/awsbatch/global"
REGION = ROOT / "infra/awsbatch/region"
ESTATES = ROOT / ".ge-data" / "aws-estates"
#: mise.lock's Terraform resolved from this checkout, never PATH's, wherever this runs.
TERRAFORM = ["mise", "--cd", str(ROOT), "exec", "--", "terraform"]
WORKER = "ge-awsbatch-worker"
#: Resource types a plan may never contain: nothing here asks AWS for more.
FORBIDDEN_RESOURCE_PREFIXES = ("aws_servicequotas_", "aws_support")
#: Substring AWS returns when the account already has the EC2 Fleet service-linked role.
EC2_FLEET_ROLE_TAKEN = "AWSServiceRoleForEC2Fleet"


def service_linked_role_arn(account: str) -> str:
    """The EC2 Fleet service-linked role's import id, an account has at most one."""
    return (
        f"arn:aws:iam::{account}:role/aws-service-role/"
        "ec2fleet.amazonaws.com/AWSServiceRoleForEC2Fleet"
    )


def _terraform_environment(work: Path) -> dict[str, str]:
    """The estate's data dir, trusting this checkout's mise.toml so a fresh worktree
    runs the pinned Terraform without `mise trust`."""
    return {
        **os.environ,
        "TF_DATA_DIR": str(work / "terraform-data"),
        "MISE_TRUSTED_CONFIG_PATHS": str(ROOT),
    }


def terraform(module: Path, work: Path, *args: str, capture: bool = False) -> str:
    environment = _terraform_environment(work)
    result = subprocess.run(
        [*TERRAFORM, f"-chdir={module}", *args],
        env=environment,
        check=True,
        text=True,
        capture_output=capture,
    )
    return result.stdout if capture else ""


def terraform_stream(module: Path, work: Path, *args: str) -> str:
    """Like terraform(), but prints each line as it arrives (a multi-minute
    apply must show progress, not go silent until it exits)."""
    environment = _terraform_environment(work)
    process = subprocess.Popen(
        [*TERRAFORM, f"-chdir={module}", *args],
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    lines = []
    assert process.stdout is not None
    for line in process.stdout:
        print(line, end="")
        lines.append(line)
    process.wait()
    output = "".join(lines)
    if process.returncode:
        raise subprocess.CalledProcessError(
            process.returncode, args, output=output, stderr=output
        )
    return output


def backend_args(bucket: str, key: str, home_region: str) -> list[str]:
    return [
        f"-backend-config=bucket={bucket}",
        f"-backend-config=key={key}",
        f"-backend-config=region={home_region}",
        "-backend-config=encrypt=true",
        "-backend-config=use_lockfile=true",
    ]


def plan_summary(module: Path, work: Path, plan: Path, region: str) -> dict:
    """Counts per action; refuses quota, support or foreign-region resources."""
    document = json.loads(
        terraform(module, work, "show", "-json", str(plan), capture=True)
    )
    counts: dict[str, int] = {}
    offending = []
    for change in document.get("resource_changes", []):
        for action in change["change"]["actions"]:
            counts[action] = counts.get(action, 0) + 1
        if change["type"].startswith(FORBIDDEN_RESOURCE_PREFIXES):
            offending.append(change["address"])
        after = change["change"].get("after") or {}
        if isinstance(after, dict) and after.get("region") not in (None, region):
            offending.append(f"{change['address']} targets {after['region']}")
    if offending:
        plan.unlink(missing_ok=True)
        raise SystemExit(f"plan refused; forbidden changes: {offending}")
    summary = {"region": region, "actions": counts, "plan": str(plan)}
    print(json.dumps(summary))
    return summary


def recover_existing_service_linked_role(work: Path, account: str) -> None:
    """Imports a pre-existing EC2_FLEET_ROLE_TAKEN role into the active state.

    Must run before the caller's `finally` restores backend.tf: the local
    backend override is still in effect here, so this lands in the same
    state the retried apply will read."""
    try:
        terraform(
            GLOBAL,
            work,
            "import",
            "aws_iam_service_linked_role.ec2_fleet",
            service_linked_role_arn(account),
            capture=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr or exc.stdout or str(exc)
        raise SystemExit(
            "aws_iam_service_linked_role.ec2_fleet already exists and the "
            "automatic import failed; resolve the error below and rerun "
            "`global` (it retries the import automatically):\n" + detail
        ) from exc


def bootstrap_global(
    session,
    account: str,
    home_region: str,
    regions: list[str],
    work: Path,
    *,
    plan_only: bool = False,
    runner_image_repositories: list[str] | None = None,
) -> str:
    """Create the state bucket with local state, then migrate that state into it."""
    bucket = f"ge-awsbatch-{account}-state-{home_region}"
    exists = True
    try:
        session.client("s3").head_bucket(Bucket=bucket)
    except session.client("s3").exceptions.ClientError:
        exists = False
    variables = work / "variables.auto.tfvars.json"
    variables.write_text(
        json.dumps(
            {
                "account_id": account,
                "home_region": home_region,
                "regions": regions,
                "runner_image_repositories": runner_image_repositories or [],
            }
        )
    )
    override = GLOBAL / "backend_override.tf"
    remote = GLOBAL / "backend.tf"
    plan = work / "global.tfplan"
    if not exists:
        # No S3 yet: park the S3 backend block and apply with local state.
        remote.rename(remote.with_suffix(".tf.disabled"))
        override.write_text(
            'terraform {\n  backend "local" {\n    path = "%s"\n  }\n}\n'
            % (work / "global.tfstate")
        )
        try:
            terraform(GLOBAL, work, "init", "-input=false", "-reconfigure")
            terraform(
                GLOBAL,
                work,
                "plan",
                "-input=false",
                f"-var-file={variables}",
                f"-out={plan}",
            )
            plan_summary(GLOBAL, work, plan, home_region)
            if plan_only:
                return bucket
            try:
                terraform_stream(GLOBAL, work, "apply", "-input=false", str(plan))
            except subprocess.CalledProcessError as exc:
                output = exc.output or exc.stderr or ""
                if EC2_FLEET_ROLE_TAKEN not in output or "has been taken" not in output:
                    raise
                recover_existing_service_linked_role(work, account)
                terraform(
                    GLOBAL,
                    work,
                    "plan",
                    "-input=false",
                    f"-var-file={variables}",
                    f"-out={plan}",
                )
                plan_summary(GLOBAL, work, plan, home_region)
                terraform_stream(GLOBAL, work, "apply", "-input=false", str(plan))
        finally:
            override.unlink(missing_ok=True)
            remote.with_suffix(".tf.disabled").rename(remote)
    if (work / "global.tfstate").is_file():
        # Local state from a first apply (complete or interrupted) moves to S3.
        terraform(
            GLOBAL,
            work,
            "init",
            "-input=false",
            "-migrate-state",
            "-force-copy",
            *backend_args(bucket, "global/terraform.tfstate", home_region),
        )
        (work / "global.tfstate").unlink(missing_ok=True)
        (work / "global.tfstate.backup").unlink(missing_ok=True)
    terraform(
        GLOBAL,
        work,
        "init",
        "-input=false",
        "-reconfigure",
        *backend_args(bucket, "global/terraform.tfstate", home_region),
    )
    terraform(
        GLOBAL, work, "plan", "-input=false", f"-var-file={variables}", f"-out={plan}"
    )
    plan_summary(GLOBAL, work, plan, home_region)
    if not plan_only:
        terraform(GLOBAL, work, "apply", "-input=false", str(plan))
    return bucket


def worker_profile(session, account: str) -> None:
    """One access key for the Terraform-owned worker user, kept only in ~/.aws."""
    iam = session.client("iam")
    credentials = Path.home() / ".aws" / "credentials"
    config = configparser.RawConfigParser()
    config.read(credentials)
    if config.has_section(WORKER):
        existing = boto3.Session(profile_name=WORKER)
        holder = existing.client("sts").get_caller_identity()["Account"]
        if holder != account:
            raise SystemExit(
                f"profile {WORKER} belongs to account {holder}, not {account}; "
                "remove that section from ~/.aws/credentials and rerun"
            )
        print(f"profile {WORKER} already exists for {account}; kept its credentials")
        return
    if iam.list_access_keys(UserName=WORKER)["AccessKeyMetadata"]:
        raise SystemExit(
            f"{WORKER} has keys but no local profile; refusing another key"
        )
    key = iam.create_access_key(UserName=WORKER)["AccessKey"]
    config[WORKER] = {
        "aws_access_key_id": key["AccessKeyId"],
        "aws_secret_access_key": key["SecretAccessKey"],
    }
    credentials.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=credentials.parent, delete=False
    ) as file:
        config.write(file)
    os.chmod(file.name, 0o600)
    os.replace(file.name, credentials)
    print(f"created profile {WORKER} for account {account}; no root keys copied")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["global", "worker-profile", "plan", "apply", "outputs"]
    )
    parser.add_argument("--regions", nargs="+")
    parser.add_argument(
        "--profile",
        default=None,
        help="Named profile; omit to use the ambient chain (env first).",
    )
    parser.add_argument("--home-region", default="us-east-2")
    parser.add_argument("--runner-image")
    parser.add_argument("--egress-sidecar-image")
    parser.add_argument("--registry-config", type=Path)
    parser.add_argument("--cidr", default="10.200.0.0/16")
    parser.add_argument("--disk-gib", type=int)
    parser.add_argument("--instance-types", nargs="+")
    parser.add_argument(
        "--plan-only", action="store_true", help="global: print the plan, do not apply"
    )
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=args.home_region)
    account = session.client("sts").get_caller_identity()["Account"]
    home_region = args.home_region
    estate = ESTATES / account
    estate.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.profile:
        os.environ["AWS_PROFILE"] = args.profile
    state_bucket = f"ge-awsbatch-{account}-state-{home_region}"
    if args.action == "global":
        work = estate / "global"
        work.mkdir(exist_ok=True, mode=0o700)
        # The worker may acquire hosts only in home plus the regions asked for.
        regions = sorted({home_region, *(args.regions or [])})
        configuration = estate / "configuration.json"
        previous = (
            json.loads(configuration.read_text()) if configuration.is_file() else {}
        )
        images = [region.get("runner_image") for region in previous.get("regions", [])]
        if args.runner_image:
            images.append(args.runner_image)
        from ge_core.runner_images import repository_of

        repositories = sorted({repository_of(image) for image in images if image})
        bootstrap_global(
            session,
            account,
            home_region,
            regions,
            work,
            plan_only=args.plan_only,
            runner_image_repositories=repositories,
        )
        verb = "planned" if args.plan_only else "applied"
        print(f"global estate {verb} in {account}; state bucket {state_bucket}")
        return
    if args.action == "worker-profile":
        worker_profile(session, account)
        return
    enabled = sorted(
        r["RegionName"] for r in session.client("ec2").describe_regions()["Regions"]
    )
    supported = set(session.get_available_regions("batch"))
    regions = args.regions or [home_region]
    if not set(regions) <= set(enabled) & supported:
        raise SystemExit("requested region is not enabled and supported by AWS Batch")
    configuration_path = estate / "configuration.json"
    previous = (
        json.loads(configuration_path.read_text())
        if configuration_path.is_file()
        else {}
    )
    configurations = {
        r["region"]: {key: value for key, value in r.items() if key != "images"}
        for r in previous.get("regions", [])
    }
    for region in regions:
        work = estate / region
        work.mkdir(exist_ok=True, mode=0o700)
        terraform(
            REGION,
            work,
            "init",
            "-input=false",
            "-reconfigure",
            *backend_args(
                state_bucket, f"regions/{region}/terraform.tfstate", home_region
            ),
        )
        plan = work / "estate.tfplan"
        if args.action == "plan":
            outputs = json.loads(
                terraform(REGION, work, "output", "-json", capture=True)
            )
            current = outputs.get("configuration", {}).get("value", {})
            image = current.get("runner_image") or ""
            variables = {"region": region, "account_id": account, "cidr": args.cidr}
            variables["disk_gib"] = args.disk_gib or current.get("disk_gib", 100)
            if args.instance_types or current.get("instance_types"):
                variables["instance_types"] = (
                    args.instance_types or current["instance_types"]
                )
            if image and ".pkg.dev/" not in image and not args.runner_image:
                raise SystemExit(
                    "cutover requires an explicit --runner-image AR digest"
                )
            if args.runner_image or ".pkg.dev/" in image:
                variables["runner_image"] = args.runner_image or image
            egress = current.get("egress_sidecar_image") or ""
            if egress and ".pkg.dev/" not in egress and not args.egress_sidecar_image:
                raise SystemExit(
                    "cutover requires an explicit --egress-sidecar-image AR digest"
                )
            if args.egress_sidecar_image or ".pkg.dev/" in egress:
                variables["egress_sidecar_image"] = args.egress_sidecar_image or egress
            if variables.get("runner_image") or variables.get("egress_sidecar_image"):
                for role in ("runner", "egress_sidecar"):
                    if not variables.get(role + "_image"):
                        flag = "--" + role.replace("_", "-") + "-image"
                        raise SystemExit(
                            f"cutover requires an explicit {flag} AR digest"
                        )
            path = work / "variables.auto.tfvars.json"
            path.write_text(json.dumps(variables))
            terraform(
                REGION,
                work,
                "plan",
                "-input=false",
                f"-var-file={path}",
                f"-out={plan}",
            )
            plan_summary(REGION, work, plan, region)
        elif args.action == "apply":
            if not plan.is_file():
                raise SystemExit(f"{region} has no saved plan; plan it first")
            terraform(REGION, work, "apply", "-input=false", str(plan))
        if args.action != "plan":
            configuration = json.loads(
                terraform(
                    REGION, work, "output", "-json", "configuration", capture=True
                )
            )
            configurations[region] = configuration
    if configurations:
        exported = {
            "account_id": account,
            "home_region": home_region,
            "enabled": False,
            "profile": WORKER,
            "regions": [configurations[r] for r in sorted(configurations)],
        }
        if args.registry_config:
            from ge_core.aws_batch.models import RegistrySettings

            exported["registry"] = RegistrySettings.model_validate_json(
                args.registry_config.read_text()
            ).model_dump()
        elif "registry" in previous:
            exported["registry"] = previous["registry"]
        configuration_path.write_text(json.dumps(exported, indent=2))
        print(f"Saved disabled application configuration: {configuration_path}")
        print("Enable with: GE_AWSBATCH='<that JSON with enabled: true>'")


if __name__ == "__main__":
    main()
