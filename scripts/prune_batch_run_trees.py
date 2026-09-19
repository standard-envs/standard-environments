"""445 S5: one-off cleanup of batch phase trees an older worker left on this host.

Dry run by default; the database is only read. Run from the repository root, on the
host that holds the trees:
    uv run --env-file .env python scripts/prune_batch_run_trees.py [--apply]
"""

from __future__ import annotations

import argparse
import asyncio

from ge_api.db.session import get_sessionmaker
from ge_api.services.job_logs import lane_output_storage_for
from ge_api.services.run_outputs import prunable_batch_trees
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.batch_scratch import discard_phase_trees
from ge_core.config import get_settings


async def main(apply: bool) -> None:
    settings = get_settings()
    # Only trees whose shipped objects answer `exists` in the bucket are listed.
    storage = lane_output_storage_for(
        settings, LocalFileSecretStore(settings.secrets_root)
    )
    async with get_sessionmaker()() as session:
        trees = await prunable_batch_trees(session, lane_output_storage=storage)
    freed = 0
    for tree in trees:
        removed = discard_phase_trees(tree.job_dir) if apply else []
        survivors = [p.name for p in tree.job_dir.iterdir() if p.is_dir()]
        gone = apply and not {"agent", "grader"} & set(survivors)
        freed += tree.size_bytes if gone or not apply else 0
        note = removed or ("" if not apply else f"NOT removed: {survivors}")
        print(f"{tree.size_bytes / 2**20:10.1f} MiB  {tree.job_dir}  {note}")
    verb = "freed" if apply else "would free (dry run; pass --apply)"
    print(f"{len(trees)} batch jobs, {freed / 2**30:.2f} GiB {verb}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="delete the trees")
    asyncio.run(main(parser.parse_args().apply))
