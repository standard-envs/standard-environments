"""Rewrite `world/github.graphql`, GitHub's public GraphQL schema that the `gh` fake runs documents against,
from GitHub's docs: `uv run python packages/plugins/alert-triage/evals/generator/fetch_github_schema.py`."""

from __future__ import annotations

import hashlib
import urllib.request
from pathlib import Path

SOURCE = "https://docs.github.com/public/fpt/schema.docs.graphql"
TARGET = Path(__file__).resolve().parent / "world" / "github.graphql"


def header(modified: str, digest: str) -> str:
    """The comment lines above the schema: where it came from, when GitHub last changed it, and its hash."""
    return (
        "# GitHub's public GraphQL schema, which the eval world's `gh` fake (fake_github_gh.py) runs documents on.\n"
        f"# Source: {SOURCE}\n"
        f"# Last-Modified: {modified}\n"
        f"# sha256 of the source, without these lines: {digest}\n"
        "# Rewritten by evals/generator/fetch_github_schema.py; never edited by hand.\n"
    )


def main() -> None:
    """Download the schema and write it under its header."""
    with urllib.request.urlopen(SOURCE, timeout=60) as answer:
        body, modified = answer.read(), answer.headers.get("Last-Modified", "unknown")
    TARGET.write_bytes(header(modified, hashlib.sha256(body).hexdigest()).encode() + body)
    print(f"wrote {TARGET} ({len(body)} bytes, Last-Modified {modified})")


if __name__ == "__main__":
    main()
