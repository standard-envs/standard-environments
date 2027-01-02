"""Create a trial repository and local identities on a fresh Fullsend service."""

import argparse
import importlib.util
import json
import os
import secrets
import sys
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "fullsend_adapter", Path(__file__).resolve().parents[1] / "server.py"
)
assert _SPEC is not None and _SPEC.loader is not None
ADAPTER = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ADAPTER)


def identity(login: str) -> str:
    """Provision a synthetic user and return the local token to the operator."""
    ADAPTER.request(
        "POST",
        "/admin/users",
        {"login": login, "password": secrets.token_urlsafe()},
        token="",
    )
    return str(
        ADAPTER.request(
            "POST", "/admin/tokens", {"login": login, "scopes": ["repo"]}, token=""
        )["token"]
    )


def seed(org: str, repo: str, writers: list[str], readers: list[str]) -> dict[str, str]:
    """Use a separate organization owner to grant access and protect main."""
    owner = identity("owner-" + secrets.token_hex(6))
    ADAPTER.request("POST", "/orgs", {"login": org}, token=owner)
    namespace = ADAPTER.segment(org)
    ADAPTER.request(
        "POST",
        f"/orgs/{namespace}/repos",
        {"name": repo, "auto_init": True, "default_branch": "main"},
        token=owner,
    )
    root = f"/repos/{namespace}/{ADAPTER.segment(repo)}"
    tokens = {}
    for login in writers + readers:
        tokens[login] = identity(login)
        ADAPTER.request(
            "PUT",
            f"{root}/collaborators/{ADAPTER.segment(login)}",
            {"permission": "push" if login in writers else "pull"},
            token=owner,
        )
    rule = {"dismiss_stale_reviews": True, "required_approving_review_count": 1}
    ADAPTER.request(
        "PUT",
        root + "/branches/main/protection",
        {"required_pull_request_reviews": rule, "enforce_admins": True},
        token=owner,
    )
    return tokens


def main(arguments: list[str] | None = None) -> int:
    """Write a new operator-only file mapping seat logins to trial tokens."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("org")
    parser.add_argument("repo")
    parser.add_argument("output", type=Path)
    parser.add_argument("--writer", action="append", required=True)
    parser.add_argument("--reader", action="append", default=[])
    args = parser.parse_args(arguments)
    if len(set(args.writer)) < 2:
        parser.error("Provide at least two distinct --writer logins for PR approval")
    # Fullsend 344fa298 compares logins exactly, including case.
    logins = args.writer + args.reader
    if len(set(logins)) != len(logins):
        parser.error("Specify each login only once across writers and readers")
    try:
        with os.fdopen(
            os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
        ) as output:
            json.dump(seed(args.org, args.repo, args.writer, args.reader), output)
    except ADAPTER.AdapterError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, LookupError, TypeError, ValueError):
        print("Cannot create token file or read Fullsend response", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
