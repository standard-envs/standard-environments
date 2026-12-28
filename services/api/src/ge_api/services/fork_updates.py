"""Updating a fork to its origin's newer accepted version: the origin's changes
land, owner edits stay, and a file both changed takes the origin's copy unless kept."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    DraftRevision,
    EnvironmentImage,
    ForkCatchup,
    Task,
    TaskDraft,
    TaskEnvironmentImage,
)
from ge_api.services.benchmark_access import benchmark_access, lock_in_id_order
from ge_api.services.bundles import (
    BundleError,
    PreparedBundle,
    TaskIdentityInAuthoring,
    harbor_content_digest_from_entries,
    index_prepared_bundle,
    lock_task_identities,
    parse_bundle_off_loop,
)
from ge_api.services.controlled_taxonomy import inherit_task_taxonomy
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkNotFound,
    member_rows_query,
    moves_on_save,
    repoint_members,
)
from ge_api.services.forks import ForkRefused, fork_state, renamed_task_toml
from ge_api.services.owner_trust import contributor_authored_lineage
from ge_api.services.task_access import (
    benchmark_grant,
    public_benchmark,
    public_task,
    runnable_to,
    visible_to,
)
from ge_api.services.task_images import inherit_image_bindings
from ge_api.services.task_reads import (
    followed_origin,
    fork_origins,
    fork_origins_query,
)
from ge_api.services.visibility import fork_lineage_publishable
from ge_core.bundle import (
    CorruptBundleObject,
    LegacyTarballBundle,
    bundle_entries,
    derive_bundle,
    parse_view,
    read_bundle_files,
)
from ge_core.layer_manifest import LayerEntry, LayerManifestError, digest_bytes
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import CorruptObject, TooLarge

logger = logging.getLogger(__name__)

FileSource = Literal["origin", "fork", "conflict"]
TASK_TOML = "task.toml"
#: What a stored bundle can fail with while an update reads or rebuilds it.
_UNBUILDABLE = (
    BundleError,
    CorruptBundleObject,
    ForkRefused,
    LayerManifestError,
    LegacyTarballBundle,
    TooLarge,
)


class ForkUpdateMissing(LookupError):
    """The fork is absent, or the caller cannot open it."""


class ForkUpdateForbidden(PermissionError):
    """Someone other than the fork's owner asked to update it."""


class ForkUpdateRefused(RuntimeError):
    """No update applies to the fork now, or the one asked for cannot land."""


class ForkUpdateCurrent(ForkUpdateRefused):
    """The fork already follows the newest origin version visible to its owner."""


class ForkUpdateInvalid(ValueError):
    """The request keeps the fork's copy of a file that is no conflict."""


@dataclass(frozen=True, slots=True)
class PathMerge:
    """A path's entries in the fork and the newer origin version, and who changed it
    since the fork's origin version: None if neither did or both made the same edit."""

    fork: LayerEntry | None
    origin: LayerEntry | None
    source: FileSource | None
    is_file: bool
    #: The file/folder clash this path lies under, whose chosen side decides this path.
    under: str | None = None


@dataclass(frozen=True, slots=True)
class ForkUpdatePlan:
    """The fork, the origin versions it moves between, and each path's merge."""

    fork: Task
    base: Task
    target: Task
    paths: Mapping[str, PathMerge]
    #: The newer origin version's task.toml under the fork's name.
    origin_toml: bytes

    @property
    def files(self) -> list[tuple[str, FileSource]]:
        """Each file the update changes, by path, with who changed it."""
        return [
            (path, merge.source)
            for path, merge in sorted(self.paths.items())
            if merge.is_file and merge.source is not None and merge.under is None
        ]

    @property
    def conflicts(self) -> set[str]:
        """Files both sides changed differently, whose fork copy the owner may keep."""
        return {path for path, source in self.files if source == "conflict"}


def _is_file(entry: LayerEntry | None) -> bool:
    """Whether *entry* is a file rather than a folder or nothing."""
    return entry is not None and not entry.directory


@dataclass(slots=True)
class _MergeNode:
    """One path component, with folder and edit flags aggregated from its children."""

    parent: int = 0
    children: dict[str, int] = field(default_factory=dict)
    path: str | None = None
    fork_file: bool = False
    origin_file: bool = False
    fork_folder: bool = False
    origin_folder: bool = False
    fork_edited: bool = False
    origin_edited: bool = False
    root: str | None = None


def _clashes(
    paths: list[str],
    base: Mapping[str, LayerEntry],
    fork: Mapping[str, LayerEntry],
    compared: Mapping[str, LayerEntry],
) -> dict[str, str]:
    """Map paths to their outermost file/folder clash using one component tree;
    each input component and tree node is visited a fixed number of times."""
    nodes = [_MergeNode()]
    for path in paths:
        index = 0
        for part in path.split("/"):
            child = nodes[index].children.get(part)
            if child is None:
                child = len(nodes)
                nodes[index].children[part] = child
                nodes.append(_MergeNode(parent=index))
            index = child
        node = nodes[index]
        node.path = path
        was, mine, theirs = base.get(path), fork.get(path), compared.get(path)
        node.fork_file, node.origin_file = _is_file(mine), _is_file(theirs)
        node.fork_folder = mine is not None and mine.directory
        node.origin_folder = theirs is not None and theirs.directory
        node.fork_edited, node.origin_edited = mine != was, theirs != was
    for node in reversed(nodes[1:]):
        parent = nodes[node.parent]
        parent.fork_folder |= node.fork_folder or node.fork_file
        parent.origin_folder |= node.origin_folder or node.origin_file
        parent.fork_edited |= node.fork_edited
        parent.origin_edited |= node.origin_edited
    roots: dict[str, str] = {}
    for node in nodes[1:]:
        node.root = nodes[node.parent].root
        if (
            node.root is None
            and node.fork_edited
            and node.origin_edited
            and (
                (node.fork_file and node.origin_folder)
                or (node.origin_file and node.fork_folder)
            )
        ):
            node.root = node.path
        if node.path is not None and node.root is not None:
            roots[node.path] = node.root
    return roots


def merge_paths(
    base: Mapping[str, LayerEntry],
    fork: Mapping[str, LayerEntry],
    origin: Mapping[str, LayerEntry],
    *,
    compared_origin: Mapping[str, LayerEntry] | None = None,
) -> dict[str, PathMerge]:
    """Three-way merge against *base*, reading *compared_origin* (default *origin*) so
    a renamed task.toml matches; a file/folder clash is one conflict on its subtree."""
    compared = origin if compared_origin is None else compared_origin
    paths = sorted(base.keys() | fork.keys() | compared.keys())
    roots = _clashes(paths, base, fork, compared)
    merged: dict[str, PathMerge] = {}
    for path in paths:
        was, mine, theirs = base.get(path), fork.get(path), compared.get(path)
        source: FileSource | None = None
        if mine != was and theirs != was:
            source = "conflict" if mine != theirs else None
        elif mine != was:
            source = "fork"
        elif theirs != was:
            source = "origin"
        root = roots.get(path)
        merged[path] = PathMerge(
            fork=mine,
            origin=origin.get(path),
            source="conflict" if root == path else source,
            is_file=root == path or any(_is_file(e) for e in (was, mine, theirs)),
            under=root if root not in (None, path) else None,
        )
    return merged


def _update_benchmarks(
    fork: Task, target: Task, principal: Principal
) -> tuple[sa.ColumnElement[bool], sa.ColumnElement[bool]]:
    """The benchmarks an update locks, and which exclusively: the owner's that hold the
    fork, and those opening *target* to the caller (Edit grants, not publications)."""

    def holding(task: Task) -> sa.Select[tuple[UUID]]:
        """The benchmarks holding *task*."""
        return sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == task.task_id
        )

    mine = sa.and_(
        CustomBenchmark.owner_id == fork.contributor_id,
        CustomBenchmark.benchmark_id.in_(holding(fork)),
    )
    if principal.is_admin or target.contributor_id == principal.user_id:
        return mine, sa.true()
    edit = benchmark_grant(principal, CustomBenchmark.benchmark_id, edit=True)
    sources = sa.and_(
        CustomBenchmark.benchmark_id.in_(holding(target)),
        sa.or_(edit, public_benchmark()),
    )
    return sa.or_(mine, sources), sa.or_(mine, edit)


async def _followed(session: AsyncSession, principal: Principal, fork: Task) -> Task:
    """The origin version *fork* follows, as the task pages read it."""
    followed = await session.scalar(
        sa.select(followed_origin()).where(Task.task_id == fork.task_id)
    )
    base = await session.scalar(
        sa.select(Task)
        .where(Task.digest == followed, visible_to(principal))
        .execution_options(populate_existing=True)
    )
    if base is None:
        raise ForkUpdateRefused(
            "this fork's origin version is not one you can open, so it has no update"
        )
    return base


async def _sources(
    session: AsyncSession, principal: Principal, fork_task_id: UUID, *, lock: bool
) -> tuple[Task, Task, Task]:
    """The fork, its origin version and the newer one, read by the task pages' rule;
    a write takes fork_for_user's lock order: identities, rows, benchmark grants."""
    fork = await session.scalar(
        sa.select(Task)
        .where(Task.task_id == fork_task_id, visible_to(principal))
        .execution_options(populate_existing=True)
    )
    if fork is None:
        raise ForkUpdateMissing(f"no task {fork_task_id}")
    if fork.contributor_id != principal.user_id:
        raise ForkUpdateForbidden("only the fork's owner may update it")
    if fork.forked_from_digest is None:
        raise ForkUpdateRefused(
            f"{fork.qualified_name} is no fork, so it has no origin to update from"
        )
    base = await _followed(session, principal, fork)
    if lock:
        await lock_task_identities(
            session, {(fork.org, fork.name), (base.org, base.name)}
        )
        fork = await session.scalar(
            sa.select(Task)
            .where(Task.task_id == fork_task_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if fork is None:
            raise ForkUpdateMissing(f"no task {fork_task_id}")
        # A catch-up committed during the wait moves the followed origin, not the fork
        # row, so this read stays; it adds only a newer version of the same line.
        base = await _followed(session, principal, fork)
    if fork.superseded_by_task_id is not None:
        raise ForkUpdateRefused("a newer version of this fork exists; update that one")
    newest = (
        sa.select(Task)
        .where(
            Task.org == base.org,
            Task.name == base.name,
            Task.version > base.version,
            Task.state == ReviewState.ACCEPTED,
            visible_to(principal),
        )
        .order_by(Task.version.desc())
        .limit(1)
    )
    target = await session.scalar(
        (newest.with_for_update(key_share=True) if lock else newest).execution_options(
            populate_existing=True
        )
    )
    if target is None:
        raise ForkUpdateCurrent(
            f"{fork.qualified_name} is current with its origin; nothing to update"
        )
    # Updating still requires run access to the newer version. Lock benchmark grants
    # in the same order as repoint_members.
    if lock:
        await lock_in_id_order(session, *_update_benchmarks(fork, target, principal))
    if not await session.scalar(
        sa.select(
            sa.exists().where(Task.task_id == target.task_id, runnable_to(principal))
        )
    ):
        raise ForkUpdateRefused(
            f"you may read version {target.version} of the origin but not run it, so "
            "it cannot be copied into your fork"
        )
    return fork, base, target


def _holding(entry: LayerEntry, data: bytes) -> LayerEntry:
    """*entry* holding *data*: a task.toml as it reads under the fork's name."""
    return replace(entry, digest=digest_bytes(data), size=len(data))


async def _merge(
    storage: ObjectStorage, fork: Task, base: Task, target: Task
) -> ForkUpdatePlan:
    """Read the three versions' manifests and merge them, comparing each task.toml under
    the fork's name so the fork's own rename is not counted as an edit."""
    stored: dict[UUID, str] = {}
    for task in (fork, base, target):
        if task.archive_digest is None:
            raise ForkUpdateRefused(f"task {task.task_id} has no stored files")
        stored[task.task_id] = task.archive_digest
    try:
        entries = {
            task_id: {entry.path: entry for entry in await bundle_entries(storage, at)}
            for task_id, at in stored.items()
        }
        named = {}
        for task in (base, target):
            files = await read_bundle_files(storage, stored[task.task_id], [TASK_TOML])
            named[task.task_id] = renamed_task_toml(
                files[TASK_TOML], fork.qualified_name
            )
    except (*_UNBUILDABLE, KeyError) as exc:
        raise ForkUpdateRefused(f"the update cannot read its files: {exc}") from exc

    def renamed(task: Task) -> dict[str, LayerEntry]:
        """*task*'s entries with its task.toml as it reads under the fork's name."""
        held = dict(entries[task.task_id])
        held[TASK_TOML] = _holding(held[TASK_TOML], named[task.task_id])
        return held

    return ForkUpdatePlan(
        fork=fork,
        base=base,
        target=target,
        paths=merge_paths(
            renamed(base),
            entries[fork.task_id],
            entries[target.task_id],
            compared_origin=renamed(target),
        ),
        origin_toml=named[target.task_id],
    )


async def holds_origin_files(
    session: AsyncSession, principal: Principal, storage: ObjectStorage, fork: Task
) -> bool:
    """Whether *fork* holds exactly the files of the origin version its lineage names;
    an origin the caller cannot open or a file that cannot be read counts as no."""
    base = await session.scalar(
        sa.select(Task).where(
            Task.digest == fork.forked_from_digest, visible_to(principal)
        )
    )
    if base is None:
        return False
    try:
        # Review finding shown invalid: _merge reads each manifest once (keyed by task),
        # so base == target costs one extra task.toml read; Update's own code is kept.
        plan = await _merge(storage, fork, base, base)
    except (ForkUpdateRefused, FileNotFoundError, CorruptObject):
        return False
    return not any(m.is_file and m.source is not None for m in plan.paths.values())


@dataclass(frozen=True, slots=True)
class BehindFork:
    """An owned member and the origin versions an update would move between."""

    task_id: UUID
    org: str
    name: str
    from_version: int
    to_version: int


def _fork_candidates(benchmark_id: UUID, principal: Principal) -> sa.Select:
    """Project current owned fork members without loading task or membership objects."""
    return (
        member_rows_query(benchmark_id, principal)
        .with_only_columns(
            CustomBenchmarkTask.ordinal,
            Task.task_id,
            Task.org,
            Task.name,
            followed_origin().label("origin_digest"),
        )
        .where(
            Task.contributor_id == principal.user_id,
            Task.forked_from_digest.is_not(None),
            Task.superseded_by_task_id.is_(None),
        )
    )


async def behind_forks(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    limit: int,
    cursor: int | None = None,
) -> tuple[list[BehindFork], int | None, datetime]:
    """Scan one candidate page with its benchmark revision in the same SQL snapshot;
    current or unrunnable origins still advance the ordinal cursor."""
    query = _fork_candidates(benchmark_id, principal).limit(limit + 1)
    if cursor is not None:
        query = query.where(CustomBenchmarkTask.ordinal > cursor)
    candidates = query.cte("fork_candidates")
    result = await session.execute(
        sa.select(CustomBenchmark.updated_at, candidates)
        .select_from(CustomBenchmark)
        .outerjoin(candidates, sa.true())
        .where(
            CustomBenchmark.benchmark_id == benchmark_id,
            benchmark_access(principal),
        )
        .order_by(candidates.c.ordinal)
    )
    rows = result.tuples().all()
    if not rows:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    revision = rows[0][0]
    projected = [row[1:] for row in rows if row[1] is not None]
    members = projected[:limit]
    next_cursor = members[-1][0] if len(projected) > limit else None
    found = await fork_origins(
        session, principal, {parent or "" for _, _, _, _, parent in members}
    )
    behind: list[BehindFork] = []
    for _, task_id, org, name, parent in members:
        version, latest, runnable = found.get(parent or "", (0, None, False))
        if runnable and latest is not None:
            behind.append(BehindFork(task_id, org, name, version, latest))
    return behind, next_cursor, revision


async def has_behind_forks(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> bool:
    """Answer whether any owned member can update, with one SQL boolean and no list."""
    candidates = (
        _fork_candidates(benchmark_id, principal).order_by(None).cte("fork_candidates")
    )
    origins = fork_origins_query(
        principal, sa.select(candidates.c.origin_digest)
    ).subquery()
    has_updates = await session.scalar(
        sa.select(
            sa.select(1)
            .select_from(origins)
            .where(
                origins.c.latest.is_not(None), origins.c.latest == origins.c.runnable
            )
            .exists()
        )
        .select_from(CustomBenchmark)
        .where(
            CustomBenchmark.benchmark_id == benchmark_id,
            benchmark_access(principal),
        )
    )
    if has_updates is None:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    return has_updates


async def plan_update(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    fork_task_id: UUID,
) -> ForkUpdatePlan:
    """What updating the fork to its origin's newest accepted version would change;
    refused as the update would be while the fork's draft holds unsaved edits."""
    fork, base, target = await _sources(session, principal, fork_task_id, lock=False)
    await _require_saved_draft(session, fork, lock=False)
    return await _merge(storage, fork, base, target)


async def _require_saved_draft(
    session: AsyncSession, fork: Task, *, lock: bool
) -> TaskDraft | None:
    """The fork's draft, refused while it holds edits no version has, since a draft of a
    superseded version never saves."""
    query = sa.select(TaskDraft).where(TaskDraft.base_task_id == fork.task_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    draft = await session.scalar(query)
    if draft is None:
        return None
    revision = await session.get(DraftRevision, draft.current_revision_id)
    if revision is None or revision.manifest_digest != fork.archive_digest:
        raise ForkUpdateRefused(
            "your draft of this fork has unsaved edits: "
            "save or discard your draft first"
        )
    return draft


async def _follow_draft(
    session: AsyncSession,
    principal: Principal,
    draft: TaskDraft,
    new: Task,
    manifest_digest: str,
) -> None:
    """Move a clean draft to the new version, as a save does, with that version's files
    as its next revision, so the owner's next edit in it saves after the update."""
    current = await session.get(DraftRevision, draft.current_revision_id)
    assert current is not None, "_require_saved_draft read this revision"
    revision = DraftRevision(
        revision_id=uuid4(),
        draft_id=draft.draft_id,
        parent_revision_id=current.revision_id,
        sequence=current.sequence + 1,
        manifest_digest=manifest_digest,
        harbor_digest=new.digest,
        created_by=principal.user_id,
    )
    session.add(revision)
    draft.current_revision_id = revision.revision_id
    draft.base_task_id = new.task_id


def _complete_folders(chosen: dict[str, LayerEntry]) -> None:
    """Add missing parent directories, stopping at entries whose parents have their
    own turn, so existing directory chains are never expanded again."""
    for path in list(chosen):
        parent = path.rpartition("/")[0]
        while parent and parent not in chosen:
            chosen[parent] = LayerEntry(path=parent, directory=True)
            parent = parent.rpartition("/")[0]


async def _prepare(
    storage: ObjectStorage, plan: ForkUpdatePlan, keep: Collection[str]
) -> tuple[PreparedBundle, bool]:
    """Store the merged manifest, renaming the origin's task.toml when it is taken; the
    flag is True when any file is the owner's own rather than the origin's."""
    chosen: dict[str, LayerEntry] = {}
    owned = rename = False
    for path, merge in plan.paths.items():
        kept = (path if merge.under is None else merge.under) in keep
        mine = kept or (merge.under is None and merge.source in (None, "fork"))
        rename = rename or (path == TASK_TOML and not mine)
        entry, origin = merge.fork if mine else merge.origin, merge.origin
        if path == TASK_TOML and origin is not None:
            origin = _holding(origin, plan.origin_toml)
        # Unless the owner kept their copy, where the chosen entry has the newer origin
        # version's bytes (task.toml as _merge compares it), write its entry and mode.
        if not kept and entry and origin and replace(entry, mode=origin.mode) == origin:
            entry = origin
        # Only a file counts as the owner's edit: the task digest hashes files alone
        # (collect_hashed_files), so a directory with no file under it changes no task.
        owned = owned or (
            merge.is_file and mine and merge.source is not None and entry != origin
        )
        if entry is not None:
            chosen[path] = entry
    _complete_folders(chosen)
    # derive_bundle rejects a directory task.toml override, but these stored tasks
    # have already parsed task.toml as a file, so that ValueError cannot arise here.
    try:
        stored, _ = await derive_bundle(
            storage, chosen.values(), {TASK_TOML: plan.origin_toml} if rename else {}
        )
        async with parse_view(storage, stored.digest) as opened:
            metadata = await parse_bundle_off_loop(
                opened.root, allow_unresolved_review_defaults=True
            )
            digest = harbor_content_digest_from_entries(opened.root, opened.entries)
    except _UNBUILDABLE as exc:
        raise ForkUpdateRefused(f"the updated files do not form a task: {exc}") from exc
    if (metadata.org, metadata.name) != (plan.fork.org, plan.fork.name):
        raise ForkUpdateRefused(
            f"the updated task.toml names {metadata.qualified_name}, not "
            f"{plan.fork.qualified_name}"
        )
    return PreparedBundle(metadata=metadata, digest=digest, stored=stored), owned


async def _bind_images(
    session: AsyncSession, fork: Task, target: Task, new: Task
) -> None:
    """Bind each image the new version names from one source: the newer origin version
    where it binds that reference, the fork's old version otherwise."""
    references = new.runtime_image_references or []
    await inherit_image_bindings(
        session, target.task_id, new.task_id, references=references
    )
    origin_bound = set(
        await session.scalars(
            sa.select(EnvironmentImage.reference)
            .join(
                TaskEnvironmentImage,
                TaskEnvironmentImage.image_id == EnvironmentImage.image_id,
            )
            .where(TaskEnvironmentImage.task_id == target.task_id)
        )
    )
    await inherit_image_bindings(
        session,
        fork.task_id,
        new.task_id,
        references=[ref for ref in references if ref not in origin_bound],
    )


async def _catch_up(session: AsyncSession, fork: Task, target: Task) -> Task:
    """Record that *fork* follows *target* from its own version on, and return it
    unchanged; the same origin again leaves the row as it is."""
    assert fork.forked_from_digest is not None, "_sources refuses a fork with no origin"
    row = pg_insert(ForkCatchup).values(
        org=fork.org,
        name=fork.name,
        forked_from_digest=fork.forked_from_digest,
        from_version=fork.version,
        origin_digest=target.digest,
    )
    await session.execute(
        row.on_conflict_do_update(
            constraint="pk_fork_catchups",
            set_={"origin_digest": target.digest, "caught_up_at": sa.func.now()},
            where=ForkCatchup.origin_digest != target.digest,
        )
    )
    logger.info(
        "fork %s v%d now follows origin v%d",
        fork.qualified_name,
        fork.version,
        target.version,
    )
    return fork


async def _differs_from_fork(
    storage: ObjectStorage, plan: ForkUpdatePlan, prepared: PreparedBundle
) -> bool:
    """Whether any path's stored entry (content, size, mode) differs between the merge
    and the fork; a manifest's format version is none of these."""
    own = {path: merge.fork for path, merge in plan.paths.items() if merge.fork}
    merged = {
        entry.path: entry
        for entry in await bundle_entries(storage, prepared.archive_digest)
    }
    return any(own.get(p) != merged.get(p) for p in own.keys() | merged.keys())


async def _refuse_kept(session: AsyncSession, principal: Principal, fork: Task) -> None:
    """Refuse writing files onto a version a benchmark holds that a save would leave on
    it (repoint_members); the reason names it only to a caller who can open it."""
    # An admin reads every benchmark: ordered by label, as ORDER BY takes no bare true.
    readable = benchmark_access(principal).label("readable")
    pinning = (
        await session.execute(
            sa.select(CustomBenchmark.name, readable)
            .join(
                CustomBenchmarkTask,
                CustomBenchmarkTask.benchmark_id == CustomBenchmark.benchmark_id,
            )
            .where(
                CustomBenchmarkTask.task_id == fork.task_id,
                ~moves_on_save(
                    principal, fork.contributor_id, new_task_id=fork.task_id
                ),
            )
            .order_by(readable.desc(), CustomBenchmark.benchmark_id)
            .limit(1)
        )
    ).first()
    if pinning is not None:
        name, seen = pinning
        named = f'the benchmark "{name}"' if seen else "a benchmark"
        raise ForkUpdateRefused(
            f"{named} keeps this version, so this update cannot change its files "
            "in place"
        )


class PreparedUpdateStale(Exception):
    """The prepared inputs changed before the update acquired its locks."""


@dataclass(frozen=True, slots=True)
class PreparedForkUpdate:
    """Immutable update inputs and the content-addressed bundle prepared from them."""

    fork_task_id: UUID
    to_version: int
    snapshot: tuple[tuple[object, ...], ...]
    bundle: PreparedBundle
    owned: bool
    differs: bool


def _source_snapshot(tasks: tuple[Task, Task, Task]) -> tuple[tuple[object, ...], ...]:
    """Copy the source identity and file fields before refreshing ORM rows."""
    return tuple(
        (
            task.task_id,
            task.org,
            task.name,
            task.version,
            task.digest,
            task.archive_digest,
        )
        for task in tasks
    )


async def prepare_update(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    fork_task_id: UUID,
    *,
    to_version: int,
    keep_fork: Collection[str] = (),
) -> PreparedForkUpdate:
    """Prepare a fork update from a read-only snapshot without acquiring write locks."""
    fork, base, target = await _sources(session, principal, fork_task_id, lock=False)
    if target.version != to_version:
        raise ForkUpdateRefused(
            f"the origin's newest accepted version is now {target.version}, not "
            f"{to_version}; review the update again"
        )
    snapshot = _source_snapshot((fork, base, target))
    plan = await _merge(storage, fork, base, target)
    conflicts, kept = plan.conflicts, set[str]()
    for path in keep_fork:
        if path not in conflicts:
            raise ForkUpdateInvalid(
                f"only a file both sides changed can keep your copy: {path}"
            )
        kept.add(path)
    await _require_saved_draft(session, fork, lock=False)
    bundle, owned = await _prepare(storage, plan, kept)
    differs = (
        bundle.digest == fork.digest
        and bundle.archive_digest != fork.archive_digest
        and await _differs_from_fork(storage, plan, bundle)
    )
    return PreparedForkUpdate(
        fork_task_id, to_version, snapshot, bundle, owned, differs
    )


async def _check_in_place_update(
    session: AsyncSession,
    principal: Principal,
    fork: Task,
    target: Task,
    *,
    differs: bool,
) -> None:
    """Check the locked version's audience before changing files or update sources."""
    from ge_api.services.canonical_task_counts import lock_task_writes

    # Membership and run returns can take a key share on the locked task. Take their
    # evidence key after _sources locks benchmarks and before reading the audience.
    await lock_task_writes(session, keys=[fork.task_id])
    if fork.visibility is TaskVisibility.PUBLIC_FORK or await session.scalar(
        sa.select(public_task()).where(Task.task_id == fork.task_id)
    ):
        if differs:
            raise ForkUpdateRefused(
                "While publication is active, you cannot change files in place. "
                "Choose changes that create a new version."
            )
        # Check the proposed source alongside the current ones, even on a first update.
        if not await fork_lineage_publishable(
            session,
            publisher_id=principal.user_id,
            task_digest=fork.digest,
            extra_origins=(target.digest,),
        ):
            raise ForkUpdateRefused(
                "The current and proposed sources do not meet the publication "
                "rules for this version. Choose changes that create a new version."
            )
        return

    # Replacing this version's catch-up can erase a private source of kept files.
    prior = await session.scalar(
        sa.select(ForkCatchup.origin_digest).where(
            ForkCatchup.org == fork.org,
            ForkCatchup.name == fork.name,
            ForkCatchup.forked_from_digest == fork.forked_from_digest,
            ForkCatchup.from_version == fork.version,
        )
    )
    if (
        prior is not None
        and prior != target.digest
        and not await fork_lineage_publishable(
            session, publisher_id=principal.user_id, task_digest=fork.digest
        )
    ):
        raise ForkUpdateRefused(
            "This update would replace a source needed to check publication "
            "of this version. Choose changes that create a new version."
        )


async def apply_prepared_update(
    session: AsyncSession,
    principal: Principal,
    *,
    prepared: PreparedForkUpdate,
) -> Task:
    """Save a prepared update and mark the boards of moved benchmarks."""
    # Review finding shown invalid: Postgres releases transaction advisory locks
    # acquired inside this savepoint on rollback; the retry test checks both identities.
    async with session.begin_nested():
        fork, base, target = await _sources(
            session, principal, prepared.fork_task_id, lock=True
        )
        if target.version != prepared.to_version:
            raise ForkUpdateRefused(
                f"the origin's newest accepted version is now {target.version}, "
                f"not {prepared.to_version}; review the update again"
            )
        if _source_snapshot((fork, base, target)) != prepared.snapshot:
            raise PreparedUpdateStale
        draft = await _require_saved_draft(session, fork, lock=True)
    bundle = prepared.bundle
    # Review finding shown invalid: storing before this check adds no real cost;
    # _prepare writes one content-addressed manifest over objects already stored, and
    # the digest compared here is read from that stored view, so it is not known first.
    if bundle.digest == fork.digest:
        await _check_in_place_update(
            session, principal, fork, target, differs=prepared.differs
        )
        # The task digest skips modes and files outside its hashed folders, so a merge
        # differing only there goes onto this version, since tasks.digest is unique.
        if prepared.differs:
            await _refuse_kept(session, principal, fork)
            # Review finding shown invalid: this manifest holds only this version's
            # entries and those of the accepted origin version (_prepare). The Harbor
            # digest is equal, so no file Harbor hashes changes, and limiting this to
            # drafts would leave accepted forks without the origin's modes.
            fork.archive_digest = bundle.stored.digest
            if draft is not None:
                await _follow_draft(
                    session, principal, draft, fork, fork.archive_digest
                )
        return await _catch_up(session, fork, target)
    held = await session.scalar(
        sa.select(Task.version).where(Task.digest == bundle.digest)
    )
    # tasks.digest is unique, so content an earlier version of this fork holds cannot be
    # stored again; the refusal names that version and the fork stays behind.
    if held is not None:
        raise ForkUpdateRefused(
            f"version {held} of this fork already has exactly this content"
        )
    assert fork.forked_from_digest is not None, "_sources requires a fork"
    retain_parent = prepared.owned and not (
        await contributor_authored_lineage(
            session,
            user_id=principal.user_id,
            contributor_id=fork.contributor_id,
            state=fork.state,
            visibility=fork.visibility,
            forked_from_digest=fork.forked_from_digest,
        )
        and await fork_lineage_publishable(
            session,
            publisher_id=principal.user_id,
            task_digest=fork.digest,
        )
    )
    try:
        result = await index_prepared_bundle(
            session,
            principal,
            bundle,
            forked_from_digest=fork.forked_from_digest
            if retain_parent
            else target.digest,
            provenance=fork.provenance,
            extend_line=True,
        )
    except TaskIdentityInAuthoring as exc:
        raise ForkUpdateRefused(str(exc)) from exc
    new = result.task
    # The privatising trigger ran inside the database; read back what it stored.
    await session.refresh(new)
    # An owner's edit makes a draft, as a private save does; an all-origin version takes
    # the stored generated-origin mark set by the insert trigger.
    new.state = ReviewState.DRAFT if prepared.owned else fork_state(new, target)
    if retain_parent:
        await _catch_up(session, new, target)
    await _bind_images(session, fork, target, new)
    # The new version holds the newer origin version's files, so it takes that
    # version's labels as a fork takes its parent's, and the fork's own otherwise.
    if not await inherit_task_taxonomy(session, target.task_id, new):
        await inherit_task_taxonomy(session, fork.task_id, new)
    await repoint_members(session, principal, fork, new)
    if draft is not None:
        await _follow_draft(session, principal, draft, new, bundle.stored.digest)
    await session.flush()
    logger.info(
        "updated fork %s v%d to origin v%d as v%d (%s)",
        new.qualified_name,
        fork.version,
        target.version,
        new.version,
        new.state,
    )
    return new


async def apply_update(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    fork_task_id: UUID,
    *,
    to_version: int,
    keep_fork: Collection[str] = (),
) -> Task:
    """Prepare and save a fork update, retrying if its source snapshot changed."""
    # Review finding shown invalid: a retry requires a changed source tuple; an
    # unchanged snapshot cannot raise stale, and a newer target is refused.
    while True:
        prepared = await prepare_update(
            session,
            storage,
            principal,
            fork_task_id,
            to_version=to_version,
            keep_fork=keep_fork,
        )
        try:
            return await apply_prepared_update(session, principal, prepared=prepared)
        except PreparedUpdateStale:
            continue
