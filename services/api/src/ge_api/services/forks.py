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
import tomllib
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.services.bundles import (
    IngestResult,
    TaskIdentityInAuthoring,
    ingest_bundle,
)
from ge_api.services.gate import materialise_bundle
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: A TOML table header, e.g. `[task]` or `[[environment.mcp_servers]]`. The
#: trailing comment is allowed for the same reason `_NAME` allows one: this
#: corpus comments nearly every table, and a header this pattern fails to
#: recognise leaves the section tracker stale, which is worse than not tracking
#: at all -- it renames a key under the *next* table.
_SECTION = re.compile(r"^\s*\[\[?([^]]+)\]\]?\s*(?:#.*)?$")
#: `name = "..."`, single or double quoted, at the top level of whatever
#: section is currently open.
_NAME = re.compile(r'^(\s*name\s*=\s*)(["\']).*?\2(\s*(?:#.*)?)$')
#: What may appear in the org or name half of a fork's identity. Deliberately
#: narrower than TOML allows: the value is interpolated into a TOML basic
#: string, and it becomes a path component in `org/name`. A newline would close
#: the string and inject tables; `..` would be a traversal shape; a slash would
#: re-split the identity in `parse_bundle`. None of those are things a caller
#: needs, so the charset says no rather than the writer escaping after the fact.
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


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

    **Read and written as bytes.** `read_text`/`write_text` translate line
    endings, so a CRLF task.toml would come back LF -- every line changed,
    which is the outcome this function exists to avoid, and the
    one-line-differs test would still pass because `splitlines` decodes the
    difference away.

    **The result is parsed back and checked.** A line scanner does not model
    TOML string state, so a `name = "..."` line inside a multi-line string
    could absorb the rewrite and leave the real `[task] name` untouched, with
    nothing raised. Rather than grow a TOML parser here, the postcondition is
    verified with the one already in the standard library: if the file that
    lands does not read as the name we asked for, this raises instead of
    returning a fork that is quietly a second copy of its parent's identity.
    """
    original = task_toml.read_bytes()
    section: str | None = None
    out: list[bytes] = []
    replaced = False
    for raw in original.splitlines(keepends=True):
        line = raw.decode("utf-8")
        stripped = line.rstrip("\r\n")
        header = _SECTION.match(stripped)
        if header:
            section = header.group(1).strip()
        elif section == "task" and not replaced:
            match = _NAME.match(stripped)
            if match:
                ending = line[len(stripped) :]
                prefix, quote, suffix = match.group(1), match.group(2), match.group(3)
                line = f"{prefix}{quote}{qualified_name}{quote}{suffix}{ending}"
                replaced = True
        out.append(line.encode("utf-8"))

    if not replaced:
        raise ForkRefused(f"{task_toml} has no [task] name to rewrite")
    task_toml.write_bytes(b"".join(out))

    try:
        parsed = tomllib.loads(task_toml.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        task_toml.write_bytes(original)
        raise ForkRefused(
            f"rewriting [task] name produced invalid TOML: {exc}"
        ) from exc
    landed = parsed.get("task") or {}
    if landed.get("name") != qualified_name:
        task_toml.write_bytes(original)
        raise ForkRefused(
            f"[task] name reads {landed.get('name')!r} after the rewrite, not "
            f"{qualified_name!r}; refusing to fork a task.toml this cannot edit"
        )


def fork_identity(
    parent: Task, *, name: str, org: str | None = None
) -> tuple[str, str]:
    """Return a safe, distinct ``(org, name)`` for a fork of ``parent``."""
    resolved_org = org or parent.org
    for label, value in (("org", resolved_org), ("name", name)):
        if not _IDENTIFIER.match(value):
            raise ForkRefused(
                f"fork {label} {value!r} is not a valid identifier: letters, "
                "digits, dot, dash and underscore, starting with a letter or digit"
            )
    qualified = f"{resolved_org}/{name}"
    if qualified == parent.qualified_name:
        raise ForkRefused(
            f"fork would reuse the parent's name {qualified}; a fork needs its own"
        )
    return resolved_org, name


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
    # Both halves, against the same conservative charset. Checking only `name`
    # is not half a check, it is none: `org` is joined with a slash and
    # `parse_bundle` splits on the *first* one, so a slash in `org` re-splits
    # the identity and the fork lands under an org and a name nobody asked for.
    resolved_org, name = fork_identity(parent, name=name, org=org)
    qualified = f"{resolved_org}/{name}"

    # **A fork never lands as version N+1 of somebody else's task.** Without
    # this, `ingest_bundle` derives the next version under (org, name) and
    # supersedes whatever held it -- and because the default catalog read
    # filters on `superseded_by_task_id IS NULL`, forking into an occupied name
    # would make the incumbent disappear for everyone while the replacement is
    # private and visible only to the forker. Refused rather than versioned:
    # a fork is a new thing, and new versions of an existing task arrive by
    # re-ingesting it.
    occupied = await session.scalar(
        sa.select(Task.task_id)
        .where(Task.org == resolved_org, Task.name == name)
        .limit(1)
    )
    if occupied is not None:
        raise ForkRefused(
            f"{qualified} already exists ({occupied}); pick a name nothing holds"
        )

    source = await materialise_bundle(storage, parent.archive_digest, bundle_root)
    with tempfile.TemporaryDirectory(prefix="ge-fork-") as tmp:
        work = Path(tmp) / "bundle"
        shutil.copytree(source, work, symlinks=True)
        rewrite_task_name(work / "task.toml", qualified)
        try:
            result = await ingest_bundle(
                session,
                storage,
                principal,
                work,
                layered=layered,
                forked_from_digest=parent.digest,
                provenance=parent.provenance,
            )
        except TaskIdentityInAuthoring as exc:
            raise ForkRefused(f"{qualified} is unavailable; pick another name") from exc

    # **A fork that resolved to an existing row is not a fork.**
    # `ingest_bundle` returns early on a digest it already holds, before the
    # INSERT that would have applied `forked_from_digest`, `provenance` and the
    # privatising trigger. Fork bytes are a pure function of (parent bytes,
    # qualified name), so a repeat of the same fork -- by anyone -- reproduces
    # the digest and would otherwise hand the caller somebody else's row, with
    # whatever visibility and owner it carries, logged as a successful fork.
    if not result.created:
        raise ForkRefused(
            f"{qualified} already resolves to task {result.task.task_id} "
            f"({result.digest}); its lineage and visibility are that row's, not "
            "this fork's"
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
