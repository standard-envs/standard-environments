#!/usr/bin/env python
"""Validate an explicitly reviewed subject-to-owner mapping; default is read-only."""

import argparse
import asyncio
import json
from pathlib import Path

from pydantic import TypeAdapter

from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.services.identity_lifecycle import IdentityLifecycle, OwnerMapping
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import Settings


async def run(path: Path, apply: bool) -> None:
    rows = TypeAdapter(list[OwnerMapping]).validate_json(path.read_text())
    if not rows or len(rows) > 1000:
        raise ValueError("Mapping must contain between 1 and 1000 explicit owners")
    provider = workos_provider(Settings().identity)
    try:
        results = await IdentityLifecycle(get_sessionmaker(), provider).map_owners(
            rows, apply=apply
        )
        print(
            json.dumps(
                {
                    "applied": apply,
                    "provider": provider,
                    "add": results.count("add"),
                    "existing": results.count("existing"),
                }
            )
        )
    finally:
        await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mapping", type=Path)
    parser.add_argument(
        "--apply", action="store_true", help="Insert the reviewed mappings atomically"
    )
    args = parser.parse_args()
    asyncio.run(run(args.mapping, args.apply))


if __name__ == "__main__":
    main()
