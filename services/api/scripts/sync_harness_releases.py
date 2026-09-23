#!/usr/bin/env python
"""Sync every harness CLI's npm releases into `harness_releases`; upserts only.
Exits non-zero naming any harness that failed; the rest still commit."""

import asyncio

import httpx

from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.services.harness_releases import sync_harness_releases


async def run() -> int:
    async with httpx.AsyncClient(timeout=15.0) as http:
        report = await sync_harness_releases(get_sessionmaker(), http=http)
    for outcome in report.outcomes:
        if outcome.error is None:
            print(f"{outcome.harness}: synced {outcome.synced} release(s)")
        else:
            print(f"{outcome.harness}: FAILED -- {outcome.error}")
    if report.failed:
        print(f"harness_releases sync failed for: {', '.join(report.failed)}")
        return 1
    return 0


def main() -> None:
    try:
        code = asyncio.run(run())
    finally:
        asyncio.run(dispose_engine())
    raise SystemExit(code)


if __name__ == "__main__":
    main()
