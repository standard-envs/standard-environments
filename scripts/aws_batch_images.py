"""Mirror pinned task images into regional ECR without changing the GCP catalog."""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import tempfile
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

ACCOUNT = "304104589301"


def mirror(args) -> None:
    mapping = json.loads(args.images.read_text())
    if not isinstance(mapping, dict) or any(
        not isinstance(k, str)
        or not isinstance(v, str)
        or not re.fullmatch(r"[^@]+@sha256:[0-9a-f]{64}", v)
        for k, v in mapping.items()
    ):
        raise ValueError(
            "image map must contain local names and pinned source references"
        )
    session = boto3.Session(profile_name=args.profile, region_name="us-east-2")
    if session.client("sts").get_caller_identity()["Account"] != ACCOUNT:
        raise ValueError("unexpected AWS account")
    result = {}
    with tempfile.TemporaryDirectory(prefix="ge-aws-images-") as directory:
        config = Path(directory) / "config.json"
        config.write_text(
            json.dumps(
                {
                    "credHelpers": {
                        ref.split("/", 1)[0]: "gcloud"
                        for ref in mapping.values()
                        if ref.split("/", 1)[0].endswith(".pkg.dev")
                    }
                }
            )
        )
        config.chmod(0o600)
        docker = ["docker", "--config", directory, "--host", args.docker_host]

        def login(registry: str, region: str) -> None:
            authorization = session.client(
                "ecr", region_name=region
            ).get_authorization_token()["authorizationData"][0]
            username, password = (
                base64.b64decode(authorization["authorizationToken"])
                .decode()
                .split(":", 1)
            )
            subprocess.run(
                [
                    *docker,
                    "login",
                    "--username",
                    username,
                    "--password-stdin",
                    registry,
                ],
                input=password,
                text=True,
                capture_output=True,
                check=True,
            )

        for source in mapping.values():
            registry = source.split("/", 1)[0]
            match = re.fullmatch(
                r"[0-9]{12}\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com", registry
            )
            if match:
                login(registry, match[1])
        pulled = set()
        for region in args.regions:
            ecr = session.client("ecr", region_name=region)
            registry = f"{ACCOUNT}.dkr.ecr.{region}.amazonaws.com"
            login(registry, region)
            regional = {}
            for local, source in mapping.items():
                tag = "mirror-" + source.rsplit(":", 1)[-1]
                try:
                    detail = ecr.describe_images(
                        repositoryName="ge-awsbatch", imageIds=[{"imageTag": tag}]
                    )["imageDetails"][0]
                except ClientError as exc:
                    if exc.response["Error"]["Code"] != "ImageNotFoundException":
                        raise
                    if source not in pulled:
                        subprocess.run(
                            [*docker, "pull", "--platform", "linux/amd64", source],
                            check=True,
                        )
                        arch = subprocess.run(
                            [
                                *docker,
                                "image",
                                "inspect",
                                source,
                                "--format",
                                "{{.Architecture}}",
                            ],
                            check=True,
                            capture_output=True,
                            text=True,
                        ).stdout.strip()
                        if arch != "amd64":
                            raise ValueError(
                                "AWS estate requires amd64 images"
                            ) from None
                        pulled.add(source)
                    target = f"{registry}/ge-awsbatch:{tag}"
                    subprocess.run([*docker, "tag", source, target], check=True)
                    subprocess.run(
                        [*docker, "push", "--platform", "linux/amd64", target],
                        check=True,
                    )
                    detail = ecr.describe_images(
                        repositoryName="ge-awsbatch", imageIds=[{"imageTag": tag}]
                    )["imageDetails"][0]
                regional[local] = f"{registry}/ge-awsbatch@{detail['imageDigest']}"
            result[region] = regional
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2))
    print(f"Saved regional immutable image map: {args.output}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--regions", nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--profile", default="ge-awsbatch-deployer")
    parser.add_argument("--docker-host", default="ssh://beast")
    mirror(parser.parse_args())


if __name__ == "__main__":
    main()
