"""Mint only ephemeral build-service-account registry auth inside a managed worker."""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
from typing import Any
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

METADATA_TOKEN = (
    "http://metadata.google.internal/computeMetadata/v1/"
    "instance/service-accounts/default/token"
)


class NoRedirect(HTTPRedirectHandler):
    """Metadata credentials cannot be redirected to a different endpoint."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        """The default HTTP error path refuses every redirected response."""
        return None


def configure(
    registry: str | list[str], directory: Path, minimum_lifetime: int
) -> None:
    """Write bounded build-SA token auth before any source-selected code executes."""
    try:
        request = Request(METADATA_TOKEN, headers={"Metadata-Flavor": "Google"})
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=20) as response:
            data = json.load(response)
        token = data.get("access_token")
        if (
            not isinstance(token, str)
            or not token
            or data.get("token_type") != "Bearer"
            or not isinstance(data.get("expires_in"), int)
            or data["expires_in"] < minimum_lifetime
        ):
            raise ValueError("invalid build token")
        auth = base64.b64encode(("oauth2accesstoken:" + token).encode()).decode()
        target = directory / "config.json"
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            hosts = [registry] if isinstance(registry, str) else registry
            json.dump({"auths": {host: {"auth": auth} for host in hosts}}, stream)
    except Exception:
        raise RuntimeError("managed build registry authentication failed") from None


def main() -> None:
    """Accept only trusted generated arguments; never print token or response data."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", required=True, action="append")
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--minimum-lifetime", type=int, required=True)
    args = parser.parse_args()
    configure(args.registry, args.directory, args.minimum_lifetime)


if __name__ == "__main__":
    main()
