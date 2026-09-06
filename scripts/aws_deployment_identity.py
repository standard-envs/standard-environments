"""Bootstrap the deployment identity while preserving the default profile."""

from __future__ import annotations

import configparser
import json
import os
import subprocess
import tempfile
from pathlib import Path

USER = "ge-awsbatch-deployer"
ACCOUNT = "304104589301"


def aws(*args: str) -> dict:
    response = subprocess.run(
        ["aws", "--profile", "default", *args, "--output", "json", "--no-cli-pager"],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(response.stdout or "{}")


def main() -> None:
    if aws("sts", "get-caller-identity")["Account"] != ACCOUNT:
        raise SystemExit("unexpected AWS account")
    users = aws("iam", "list-users")["Users"]
    if not any(user["UserName"] == USER for user in users):
        aws(
            "iam",
            "create-user",
            "--user-name",
            USER,
            "--tags",
            "Key=ge:managed,Value=awsbatch",
        )
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["ec2:*", "batch:*", "ecs:*", "ecr:*"],
                "Resource": "*",
            },
            {
                "Effect": "Allow",
                "Action": ["s3:*"],
                "Resource": [
                    f"arn:aws:s3:::ge-awsbatch-{ACCOUNT}-*",
                    f"arn:aws:s3:::ge-awsbatch-{ACCOUNT}-*/*",
                ],
            },
            {"Effect": "Allow", "Action": ["s3:ListAllMyBuckets"], "Resource": "*"},
            {
                "Effect": "Allow",
                "Action": ["logs:*"],
                "Resource": f"arn:aws:logs:*:{ACCOUNT}:log-group:/ge/awsbatch/*",
            },
            {"Effect": "Allow", "Action": ["logs:DescribeLogGroups"], "Resource": "*"},
            {
                "Effect": "Allow",
                "Action": ["secretsmanager:*"],
                "Resource": f"arn:aws:secretsmanager:*:{ACCOUNT}:secret:ge/awsbatch/*",
            },
            {
                "Effect": "Allow",
                "Action": ["ssm:GetParameter", "ssm:GetParameters"],
                "Resource": "arn:aws:ssm:*::parameter/aws/service/ecs/*",
            },
            {
                "Effect": "Allow",
                "Action": ["iam:*"],
                "Resource": [
                    f"arn:aws:iam::{ACCOUNT}:role/ge-awsbatch-*",
                    f"arn:aws:iam::{ACCOUNT}:instance-profile/ge-awsbatch-*",
                ],
            },
            {
                "Effect": "Allow",
                "Action": ["iam:CreateServiceLinkedRole"],
                "Resource": "*",
                "Condition": {
                    "StringEquals": {
                        "iam:AWSServiceName": [
                            "batch.amazonaws.com",
                            "ecs.amazonaws.com",
                            "spot.amazonaws.com",
                            "spotfleet.amazonaws.com",
                        ]
                    }
                },
            },
            {
                "Effect": "Allow",
                "Action": [
                    "servicequotas:GetServiceQuota",
                    "servicequotas:ListServiceQuotas",
                    "sts:GetCallerIdentity",
                ],
                "Resource": "*",
            },
        ],
    }
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as file:
        json.dump(policy, file)
        file.flush()
        aws(
            "iam",
            "put-user-policy",
            "--user-name",
            USER,
            "--policy-name",
            "ge-awsbatch-estate",
            "--policy-document",
            f"file://{file.name}",
        )
    credentials = Path.home() / ".aws" / "credentials"
    config = configparser.RawConfigParser()
    config.read(credentials)
    if config.has_section(USER):
        print("Deployment profile already exists; kept its credentials.")
        return
    keys = aws("iam", "list-access-keys", "--user-name", USER)["AccessKeyMetadata"]
    if keys:
        raise SystemExit(
            "deployment user has keys but no local profile; refusing another key"
        )
    key = aws("iam", "create-access-key", "--user-name", USER)["AccessKey"]
    config[USER] = {
        "aws_access_key_id": key["AccessKeyId"],
        "aws_secret_access_key": key["SecretAccessKey"],
    }
    credentials.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=credentials.parent, delete=False
    ) as file:
        name = file.name
        config.write(file)
    os.chmod(name, 0o600)
    os.replace(name, credentials)
    print("Created service-scoped ge-awsbatch-deployer profile; no root keys copied.")


if __name__ == "__main__":
    main()
