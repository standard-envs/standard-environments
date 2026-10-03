"""Whether an EC2 trial session still has a VM, for the stdlib-only evidence shim,
which runs this module as a subprocess the way it runs `docker ps`."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import Any

from ge_core.config import Ec2Settings

#: Every EC2 state but `terminated`: any of them could still run the agent.
UNTERMINATED = ["pending", "running", "shutting-down", "stopping", "stopped"]


def session_state(
    session_id: str, settings: Ec2Settings, session: Callable[[Ec2Settings], Any]
) -> str:
    """`live` while any instance carries the Harbor session tag, else `absent`."""
    from botocore.config import Config

    ec2 = session(settings).client(
        "ec2", config=Config(connect_timeout=5, read_timeout=5)
    )
    reply = ec2.describe_instances(
        Filters=[
            {"Name": "tag:harbor:session", "Values": [session_id]},
            {"Name": "instance-state-name", "Values": UNTERMINATED},
        ]
    )
    live = any(r.get("Instances") for r in reply.get("Reservations", []))
    return "live" if live else "absent"


def main(argv: list[str] | None = None) -> int:
    """Print the state; any failure exits non-zero and the shim reads `unknown`."""
    from ge_core.aws_federation import session

    parser = argparse.ArgumentParser(prog="python -m ge_core.ec2_session_probe")
    for name in ("session", "region", "role-arn", "audience"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    settings = Ec2Settings(
        region=args.region, role_arn=args.role_arn, web_identity_audience=args.audience
    )
    print(session_state(args.session, settings, session))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
