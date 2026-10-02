"""Keyless AWS credentials for the EC2 lane: this host's Google identity token is
exchanged for the lane role's session, so no AWS key is ever stored (OQ4)."""

from __future__ import annotations

import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ge_core.config import Ec2Settings

#: The GCE metadata server's identity endpoint for the attached service account.
IDENTITY_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts"
    "/default/identity"
)
_SESSION_NAME = "ge-ec2-worker"


def identity_token(audience: str, *, timeout: float = 5.0) -> str:
    """A Google-signed identity token for this host's service account."""
    query = urllib.parse.urlencode({"audience": audience, "format": "full"})
    request = urllib.request.Request(
        f"{IDENTITY_URL}?{query}", headers={"Metadata-Flavor": "Google"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as reply:  # noqa: S310
        return reply.read().decode()


def bounded_config() -> Any:
    """Two-second connect and read timeouts and one attempt, for a caller that waits."""
    from botocore.config import Config

    return Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 1})


def _sts(region: str, config: Any | None = None) -> Any:
    """An unsigned STS client: AssumeRoleWithWebIdentity takes no AWS credentials."""
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config

    unsigned = Config(signature_version=UNSIGNED)
    return boto3.client(
        "sts",
        region_name=region,
        config=unsigned.merge(config) if config is not None else unsigned,
    )


def assume(
    settings: Ec2Settings,
    *,
    token_source: Callable[[str], str] = identity_token,
    sts: Any | None = None,
) -> dict[str, Any]:
    """The lane role's session in the `credential_process` JSON shape."""
    if not settings.role_arn or not settings.web_identity_audience:
        raise RuntimeError("the EC2 lane names no role or identity audience")
    reply = (sts or _sts(settings.region)).assume_role_with_web_identity(
        RoleArn=settings.role_arn,
        RoleSessionName=_SESSION_NAME,
        WebIdentityToken=token_source(settings.web_identity_audience),
        DurationSeconds=3600,
    )
    credentials = reply["Credentials"]
    expiration = credentials["Expiration"]
    return {
        "Version": 1,
        "AccessKeyId": credentials["AccessKeyId"],
        "SecretAccessKey": credentials["SecretAccessKey"],
        "SessionToken": credentials["SessionToken"],
        "Expiration": expiration.isoformat()
        if isinstance(expiration, datetime)
        else str(expiration),
    }


def session(
    settings: Ec2Settings,
    *,
    fetch: Callable[[], dict[str, Any]] | None = None,
    sts_config: Any | None = None,
) -> Any:
    """A boto3 session that re-assumes the role before each hour runs out; its STS
    calls use `sts_config` when given (`bounded_config` for readiness)."""
    import boto3
    import botocore.session
    from botocore.credentials import RefreshableCredentials

    def metadata() -> dict[str, Any]:
        """The current session in botocore's refreshable-credential shape."""
        granted = (
            fetch or (lambda: assume(settings, sts=_sts(settings.region, sts_config)))
        )()
        return {
            "access_key": granted["AccessKeyId"],
            "secret_key": granted["SecretAccessKey"],
            "token": granted["SessionToken"],
            "expiry_time": granted["Expiration"],
        }

    core = botocore.session.get_session()
    core._credentials = RefreshableCredentials.create_from_metadata(  # noqa: SLF001
        metadata=metadata(),
        refresh_using=metadata,
        method="sts-assume-role-with-web-identity",
    )
    core.set_config_variable("region", settings.region)
    return boto3.Session(botocore_session=core)
