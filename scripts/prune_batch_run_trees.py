"""445 S5: one-off cleanup of batch phase trees an older worker left on this host.

Dry run by default; the database is only read. Run on the host that holds the trees:
    cd services/api && uv run --env-file ../../.env \\
        python ../../scripts/prune_batch_run_trees.py [--apply]
"""

from __future__ import annotations

import argparse
import asyncio

from ge_api.db.session import get_sessionmaker
from ge_api.services.run_outputs import prunable_batch_trees
from ge_core.batch_scratch import discard_phase_trees


async def main(apply: bool) -> None:
    async with get_sessionmaker()() as session:
        trees = await prunable_batch_trees(session)
    for tree in trees:
        removed = discard_phase_trees(tree.job_dir) if apply else []
        print(f"{tree.size_bytes / 2**20:10.1f} MiB  {tree.job_dir}  {removed or ''}")
    total = sum(tree.size_bytes for tree in trees) / 2**30
    verb = "freed" if apply else "would free (dry run; pass --apply)"
    print(f"{len(trees)} batch jobs, {total:.2f} GiB {verb}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="delete the trees")
    asyncio.run(main(parser.parse_args().apply))
