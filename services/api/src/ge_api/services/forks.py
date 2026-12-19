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

**The bytes are not copied at all.** Only the parent's small parse files are
read (`parse_view`); the fork's manifest reuses every other entry by digest, so a
fork of a 25 MB apex task stores one changed `task.toml` and a manifest and
downloads none of the `environment/` directory that is 99% of it.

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
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    TaskDraft,
)
from ge_api.services.benchmark_access import benchmark_grant, lock_in_id_order
from ge_api.services.bundles import (
    IngestResult,
    PreparedBundle,
    TaskComposeRefused,
    TaskIdentityInAuthoring,
    TaskOrgRefused,
    harbor_content_digest_from_entries,
    index_prepared_bundle,
    lock_task_identities,
    parse_bundle_off_loop,
)
from ge_api.services.controlled_taxonomy import inherit_task_taxonomy
from ge_api.services.custom_benchmarks import (
    BenchmarkFields,
    CustomBenchmarkConflict,
    append_forks,
    create_custom_benchmark,
    load_owned,
    require_live,
    require_members,
)
from ge_api.services.fork_admission import admit_fork
from ge_api.services.orgs import fork_org
from ge_api.services.task_access import is_published, public_benchmark
from ge_api.services.task_images import inherit_image_bindings
from ge_api.services.visibility import runnable_to
from ge_core.bundle import (
    CorruptBundleObject,
    LegacyTarballBundle,
    derive_bundle,
    parse_view,
)
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge
from ge_core.task_tree import TaskPath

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
_UNSAFE_RUN = re.compile(r"[^A-Za-z0-9._-]+")


class ForkRefused(RuntimeError):
    """The task cannot be forked as asked.

    Raised rather than degraded: a fork that silently became something other
    than a copy of the version the caller named is worse than no fork, because
    everything downstream -- the gate, the trial, the diagnostics join -- reads
    it as lineage that was checked.
    """

    #: The parent refused, when a batch forked several.
    task_id: UUID | None = None


class ForkSetChanged(ValueError):
    """A parent or fork name fell outside the identities the caller locked first."""


def rewrite_task_name(task_toml: TaskPath, qualified_name: str) -> None:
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
    task_toml.write_bytes(
        renamed_task_toml(task_toml.read_bytes(), qualified_name, label=str(task_toml))
    )


def renamed_task_toml(
    original: bytes, qualified_name: str, *, label: str = "task.toml"
) -> bytes:
    """*original* with `[task] name` set to *qualified_name* and nothing else changed;
    refused unless the result parses to that name (`rewrite_task_name` says why)."""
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
        raise ForkRefused(f"{label} has no [task] name to rewrite")
    renamed = b"".join(out)

    try:
        parsed = tomllib.loads(renamed.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ForkRefused(
            f"rewriting [task] name produced invalid TOML: {exc}"
        ) from exc
    landed = parsed.get("task") or {}
    if landed.get("name") != qualified_name:
        raise ForkRefused(
            f"[task] name reads {landed.get('name')!r} after the rewrite, not "
            f"{qualified_name!r}; refusing to fork a task.toml this cannot edit"
        )
    return renamed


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
    name: str,
    org: str | None = None,
    organization_id: UUID | None = None,
) -> IngestResult:
    """Copy `parent`'s bundle under a new name as a fork; `org` defaults to the
    parent's and `organization_id` is the policy's checked billing org."""
    if not parent.archive_digest:
        raise ForkRefused(
            f"task {parent.task_id} has no archive_digest; there are no bytes to fork"
        )
    # Both halves, against the same conservative charset. Checking only `name`
    # is not half a check, it is none: `org` is joined with a slash and
    # `parse_bundle` splits on the *first* one, so a slash in `org` re-splits
    # the identity and the fork lands under an org and a name nobody asked for.
    resolved_org, name = fork_identity(
        parent,
        name=name,
        org=org or await fork_org(session, principal.user_id, parent.org),
    )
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

    try:
        async with parse_view(storage, parent.archive_digest) as opened:
            rewrite_task_name(opened.root / "task.toml", qualified)
            metadata = await parse_bundle_off_loop(
                opened.root, allow_unresolved_review_defaults=True
            )
            stored, entries = await derive_bundle(
                storage, opened.entries, opened.changes()
            )
            prepared = PreparedBundle(
                metadata=metadata,
                digest=harbor_content_digest_from_entries(opened.root, entries),
                stored=stored,
            )
    except (TaskComposeRefused, TooLarge) as exc:
        # A task published before admission checked Compose, or with a file over a
        # view's cap; its fork stops here.
        raise ForkRefused(f"{qualified} cannot be forked: {exc}") from exc
    try:
        result = await index_prepared_bundle(
            session,
            principal,
            prepared,
            forked_from_digest=parent.digest,
            provenance=parent.provenance,
            organization_id=organization_id,
        )
    except TaskOrgRefused as exc:
        raise ForkRefused(str(exc)) from exc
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

    await inherit_image_bindings(session, parent.task_id, result.task.task_id)
    await inherit_task_taxonomy(session, parent.task_id, result.task)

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


def fork_state(fork: Task, parent: Task) -> ReviewState:
    """Use the refreshed mark to keep generated forks in draft for review."""
    return (
        ReviewState.ACCEPTED
        if parent.state is ReviewState.ACCEPTED and fork.generated_origin is None
        else ReviewState.DRAFT
    )


class ForkSourceMissing(LookupError):
    """A requested parent is absent or not visible to the caller."""


@dataclass(frozen=True, slots=True)
class ForkBatch:
    """The forks one request made, and the benchmark they joined, if any."""

    forks: list[Task]
    benchmark: CustomBenchmark | None


def _fork_stem(parent_name: str) -> str:
    """The parent's name in the fork identifier charset; other runs become a dash."""
    return _UNSAFE_RUN.sub("-", parent_name).strip("._-") or "task"


# Reviewed (2026-09-30): naming is one query per parent however many names are held;
# the principal chose no per-owner fork quota, as a whole 12k-task benchmark may be
# forked, and a request already carries at most 50 ids.
async def _free_fork_name(
    session: AsyncSession,
    org: str,
    parent_name: str,
    *,
    reserved: set[str] | None = None,
) -> str:
    """`<stem>-fork`, then `-fork-2` and up with no ceiling, past every identity held.
    One query reads every name under the stem, however many there are."""
    stem = _fork_stem(parent_name)

    def candidate(n: int) -> str:
        """The nth name; a long stem is cut so the whole name fits in 128."""
        suffix = "-fork" if n == 1 else f"-fork-{n}"
        return stem[: 128 - len(suffix)] + suffix

    # Every candidate starts with the stem cut for the longest suffix in use.
    prefix = stem[: 128 - len("-fork-") - 12]
    taken = set(
        await session.scalars(
            sa.union(
                sa.select(Task.name).where(
                    Task.org == org, Task.name.startswith(prefix, autoescape=True)
                ),
                sa.select(TaskDraft.name).where(
                    TaskDraft.org == org,
                    TaskDraft.name.startswith(prefix, autoescape=True),
                    TaskDraft.base_task_id.is_(None),
                ),
            )
        )
    )
    taken.update(reserved or ())
    n = 1
    while candidate(n) in taken:
        n += 1
    return candidate(n)


async def fork_names(
    session: AsyncSession, user_id: str, sources: Sequence[tuple[UUID, str]]
) -> dict[UUID, str]:
    """Each (task id, name) source's free fork name under `user_id`, none shared."""
    names: dict[UUID, str] = {}
    reserved: set[str] = set()
    for task_id, name in sorted(sources, key=lambda row: (_fork_stem(row[1]), row[0])):
        names[task_id] = await _free_fork_name(
            session, user_id, name, reserved=reserved
        )
        reserved.add(names[task_id])
    return names


async def lock_fork_sources(
    session: AsyncSession,
    principal: Principal,
    task_ids: Sequence[UUID],
    *,
    benchmark_id: UUID | None = None,
) -> dict[UUID, Task]:
    """Lock source tasks, granting/target benchmarks, and recheck runnable access."""
    parents = {
        task.task_id: task
        for task in await session.scalars(
            sa.select(Task)
            .where(Task.task_id.in_(task_ids))
            .order_by(Task.task_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    }
    edit_source = benchmark_grant(principal, CustomBenchmark.benchmark_id, edit=True)
    source_benchmarks = sa.and_(
        CustomBenchmark.benchmark_id.in_(
            sa.select(CustomBenchmarkTask.benchmark_id).where(
                CustomBenchmarkTask.task_id.in_(list(parents))
            )
        ),
        sa.or_(edit_source, public_benchmark()),
    )
    exclusive: sa.ColumnElement[bool] = edit_source
    if benchmark_id is not None:
        await load_owned(session, principal, benchmark_id)
        target = CustomBenchmark.benchmark_id == benchmark_id
        source_benchmarks = sa.or_(source_benchmarks, target)
        exclusive = sa.or_(exclusive, target)
    # Lock the source/target union in one id order (per-task order can invert in bulk);
    # a source reached only through publication is share-locked, so launches go on.
    await lock_in_id_order(session, source_benchmarks, exclusive)
    # A fork creates an owned runnable copy; benchmark View alone cannot authorize it.
    visible = set(
        await session.scalars(
            sa.select(Task.task_id).where(
                Task.task_id.in_(list(parents)), runnable_to(principal)
            )
        )
    )
    missing = [str(task_id) for task_id in task_ids if task_id not in visible]
    if missing:
        raise ForkSourceMissing(f"no visible task {', '.join(missing)}")
    return parents


async def fork_for_user(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task_ids: Sequence[UUID],
    *,
    benchmark_id: UUID | None = None,
    new_benchmark: BenchmarkFields | None = None,
    expected_task_ids: Sequence[UUID] | None = None,
    within: frozenset[tuple[str, str]] | None = None,
    organization_id: UUID | None = None,
    check_fork_policy: bool = True,
) -> ForkBatch:
    """Fork runnable tasks under the caller's org, optionally into a benchmark holding
    exactly `expected_task_ids`. Accepted only from an accepted, ungenerated parent."""
    sources = list(
        await session.scalars(sa.select(Task).where(Task.task_id.in_(task_ids)))
    )
    names = await fork_names(
        session, principal.user_id, [(task.task_id, task.name) for task in sources]
    )
    if within is not None:
        outside = [
            task
            for task in sources
            if (task.org, task.name) not in within
            or (principal.user_id, names[task.task_id]) not in within
        ]
        if outside:
            # A parent or fork name outside the caller's lock set fails the whole call;
            # a retry locks again from what it reads then.
            ids = ", ".join(sorted(str(task.task_id) for task in outside))
            raise ForkSetChanged(f"tasks {ids} changed; build again")
    identities = {(task.org, task.name) for task in sources}
    identities.update((principal.user_id, name) for name in names.values())
    await lock_task_identities(session, identities)
    # Identity precedes task rows, matching deletion and authoring lock order.
    parents = await lock_fork_sources(
        session, principal, task_ids, benchmark_id=benchmark_id
    )
    if check_fork_policy:
        organization_id = await admit_fork(session, user_id=principal.user_id)

    # A savepoint, so a refused parent undoes this call's benchmark and forks.
    async with session.begin_nested():
        benchmark: CustomBenchmark | None = None
        if benchmark_id is not None:
            benchmark = await load_owned(
                session, principal, benchmark_id, for_update=True
            )
            require_live(benchmark)
            if is_published(benchmark):
                raise CustomBenchmarkConflict(
                    "This benchmark is published. Choose a private benchmark."
                )
            # Review (PR 1331): the builder is the only caller and always names a
            # benchmark, so this set never arrives without one and stays a parameter.
            if expected_task_ids is not None:
                await require_members(session, benchmark_id, expected_task_ids)
        elif new_benchmark is not None:
            # Marked by append_forks below, once the forks' queued scores are projected.
            benchmark = await create_custom_benchmark(
                session,
                principal,
                new_benchmark,
                mark=False,
                organization_id=organization_id,
            )
            # Review finding (STA-70 pre-push: this insert holds the owner's account row
            # until the batch commits) stands: stored keys change in the writer's own
            # transaction, and only writes to that one account wait (harness and CLI
            # model edits, a grant to it, its tombstone); reads and sign-in do not.

        # Forked in the new names' order (stem, then id), so any two batches take the
        # identity locks those names need in one order, whichever parents they name.
        made: dict[UUID, Task] = {}
        for task_id in sorted(
            task_ids, key=lambda task_id: (_fork_stem(parents[task_id].name), task_id)
        ):
            parent = parents[task_id]
            # Reviewed (2026-09-30): the org is the user id, a uuid4 string from
            # identity.py (dev ids are slugs), so it always fits the identifier
            # charset; My tasks uses the same default org for a new draft.
            name = names[task_id]
            try:
                fork = (
                    await fork_task(
                        session,
                        storage,
                        principal,
                        parent,
                        name=name,
                        org=principal.user_id,
                        organization_id=organization_id,
                    )
                ).task
            except ForkRefused as exc:
                exc.task_id = parent.task_id
                raise
            except (CorruptBundleObject, LegacyTarballBundle) as exc:
                refused = ForkRefused(f"cannot fork task {parent.task_id}: {exc}")
                refused.task_id = parent.task_id
                raise refused from exc
            fork.state = fork_state(fork, parent)
            made[task_id] = fork
        forks = [made[task_id] for task_id in task_ids]
        await session.flush()
        if benchmark is not None:
            # append_forks' member marks project the forks' queued scores, owner locked.
            # Review finding (an empty batch skips that projection) cannot happen:
            # `ForkRequest` asks for one task at least, and the builder forks only while
            # some remain.
            # Review finding (the member insert's summary-ask trigger fires before the
            # projection) takes no lock: it reads `run_groups` plainly and appends to
            # `run_group_summary_asks`, which has no foreign key, as other member
            # writes do.
            await append_forks(session, benchmark, forks)
    return ForkBatch(forks=forks, benchmark=benchmark)
