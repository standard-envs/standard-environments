"""Forking a task we already hold (SPEC 8.4g, ticket 008; 015 is its first user).

008 landed the *lineage* -- `tasks.forked_from_digest`, its partial index, and
the trigger that lands any row carrying one as `private` whatever the parent
was. Nothing has ever written that column, so the guarantee has never been
exercised end to end. This module is the operation the column was for: take a
task in the index, and produce a second task that is a copy of its content
under a new name, pointing back at the version it came from.

**A fork is a new identity, not a second row over the same bytes.** Identity is
Harbor's content digest and `tasks.digest` is UNIQUE, so a copy that changed
nothing would collide with its parent -- correctly, because it *is* its parent.
The one thing a fork must change is therefore the only thing that names it:
`[task] name` in `task.toml`. Everything else travels byte for byte, which is
what makes the fork runnable the moment it exists and what keeps the diff
against the parent readable.

**The bytes are not copied twice.** The parent's bundle is materialised from
the store and re-ingested layered, so every unchanged file resolves to the blob
that is already there (SPEC 12, D23). On this corpus a fork of a 25 MB apex
task adds the one changed `task.toml` and a manifest; the `environment/`
directory that is 99% of it costs nothing.

**Two defaults are narrowed rather than inherited, and one is inherited rather
than defaulted.** Visibility is the trigger's business and lands `private`.
`provenance` is passed through from the parent on purpose: a fork of a
`benchmark_reference` task is still benchmark-derived, and letting it default
to `contributed` would turn "I forked a benchmark task to learn from it" into a
row the database is willing to put in a listing (SPEC 8.6).
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.services.bundles import IngestResult, ingest_bundle
from ge_api.services.gate import materialise_bundle
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: A TOML table header, e.g. `[task]` or `[[environment.mcp_servers]]`.
_SECTION = re.compile(r"^\s*\[\[?([^]]+)\]\]?\s*$")
#: `name = "..."`, single or double quoted, at the top level of whatever
#: section is currently open.
_NAME = re.compile(r'^(\s*name\s*=\s*)(["\']).*?\2(\s*(?:#.*)?)$')


class ForkRefused(RuntimeError):
    """The task cannot be forked as asked.

    Raised rather than degraded: a fork that silently became something other
    than a copy of the version the caller named is worse than no fork, because
    everything downstream -- the gate, the trial, the diagnostics join -- reads
    it as lineage that was checked.
    """


def rewrite_task_name(task_toml: Path, qualified_name: str) -> None:
    """Point `[task] name` at `qualified_name`, touching nothing else.

    A line rewrite rather than a TOML round-trip because `tomllib` is read-only
    and any writer we could add would reformat the file -- and reformatting is
    not free here: `tasks.digest` hashes the bytes, so a re-emitted task.toml
    makes the fork differ from its parent everywhere instead of in one field,
    and the comments that carry this corpus's hard-won gotchas (why
    `*_FORCE_OAUTH` is absent, why `tests/` must be baked into the image) would
    be dropped on the floor.

    Section-aware because `name` is not unique in the file: every
    `[[environment.mcp_servers]]` entry has one, and a blind substitution would
    rename the agent's MCP servers instead of the task.
    """
    section: str | None = None
    out: list[str] = []
    replaced = False
    for line in task_toml.read_text(encoding="utf-8").splitlines(keepends=True):
        header = _SECTION.match(line)
        if header:
            section = header.group(1).strip()
        elif section == "task" and not replaced:
            match = _NAME.match(line.rstrip("\n"))
            if match:
                newline = "\n" if line.endswith("\n") else ""
                prefix, quote, suffix = match.group(1), match.group(2), match.group(3)
                line = f"{prefix}{quote}{qualified_name}{quote}{suffix}{newline}"
                replaced = True
        out.append(line)

    if not replaced:
        raise ForkRefused(f"{task_toml} has no [task] name to rewrite")
    task_toml.write_text("".join(out), encoding="utf-8")


async def fork_task(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    parent: Task,
    *,
    bundle_root: Path,
    name: str,
    org: str | None = None,
    layered: bool = True,
) -> IngestResult:
    """Copy `parent`'s bundle under a new name and index it as a fork.

    `org` defaults to the parent's, because the common fork is "the same task,
    my version of it" and re-orging is a separate decision. `layered` defaults
    to True here rather than False as in `ingest_bundle`: a fork is by
    construction almost entirely bytes the store already holds, so the layered
    path is the only one that does not double the corpus every time someone
    learns from a task.
    """
    if not parent.archive_digest:
        raise ForkRefused(
            f"task {parent.task_id} has no archive_digest; there are no bytes to fork"
        )
    if "/" in name:
        raise ForkRefused(f"fork name {name!r} must not contain '/'; pass --org")

    qualified = f"{org or parent.org}/{name}"
    if qualified == parent.qualified_name:
        raise ForkRefused(
            f"fork would reuse the parent's name {qualified}; a fork needs its own"
        )

    source = await materialise_bundle(storage, parent.archive_digest, bundle_root)
    with tempfile.TemporaryDirectory(prefix="ge-fork-") as tmp:
        work = Path(tmp) / "bundle"
        shutil.copytree(source, work, symlinks=True)
        rewrite_task_name(work / "task.toml", qualified)
        result = await ingest_bundle(
            session,
            storage,
            principal,
            work,
            layered=layered,
            forked_from_digest=parent.digest,
            provenance=parent.provenance,
        )

    # Read the row back before handing it out. `Task.visibility` has a
    # Python-side default (`default_visibility_for_new_tasks`, today
    # `benchmark`) and the privatising trigger runs BEFORE INSERT inside the
    # database, so the in-memory object still holds the value we *sent* rather
    # than the one that was stored. Every caller of this function is asking
    # about lineage and visibility specifically, so returning the pre-trigger
    # value would be a confidently wrong answer to the one question a fork is
    # asked -- the CLI would print `benchmark` over a row that is private.
    await session.refresh(result.task)

    logger.info(
        "forked %s (%s) -> %s (%s)",
        parent.qualified_name,
        parent.digest,
        result.task.qualified_name,
        result.digest,
    )
    return result
