"""The credential check on a streamed upload, after its files are stored and before
anything indexes them: `se push`'s rules for files, with nested archives left to it."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ContentScan
from ge_api.services.bundle_stream import StreamedBundle, UploadRefused
from ge_cli_core.secret_scan import (
    ARCHIVE_SUFFIXES,
    AllowWorkSpent,
    Findings,
    LeakScan,
    add_finding,
    allow_limits_refusal,
    name_matters,
    platform_key,
    refusal_summary,
    scan_rules,
    secret_name,
    task_toml_refusal,
    toml_secrets,
)
from ge_core.config import get_settings
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import STREAM_CHUNK_BYTES, run_blocking


class SecretsRefused(UploadRefused):
    """The upload holds what looks like a credential and no `allow` glob covers it."""


#: Stored files one credential check reads at once.
FILES_IN_FLIGHT = 8

#: The server decodes no archive a task holds: each is one finding, which `X!*` allows.
NESTED_NOT_SCANNED = (
    "nested archive not scanned on the server; scan locally with se push or allow it"
)


class _Unscanned:
    """A file left unread because its declared size is refused anyway; flagged, so a
    file that turns out not to be the root task.toml still needs an `allow`."""

    def feed(self, chunk: bytes) -> None:
        """Read nothing."""

    def close(self) -> bool:
        """Flagged."""
        return True


def member_scan(
    key_prefix: str, allow: Sequence[str] = ()
) -> Callable[[str, int], LeakScan | _Unscanned]:
    """The byte check `store_streamed_bundle` runs on each file as it streams in;
    *allow* is refused up front."""
    if refusal := allow_limits_refusal(list(allow)):
        raise UploadRefused(refusal)
    platform = platform_key(key_prefix)

    def scan(path: str, size: int) -> LeakScan | _Unscanned:
        """A scan of *path*, or none for a root task.toml its size already refuses."""
        # The root is `task.toml` or, in a wrapped bundle, `<folder>/task.toml`.
        root_toml = path.count("/") <= 1 and path.rpartition("/")[2] == "task.toml"
        if root_toml and task_toml_refusal(size):
            return _Unscanned()
        return LeakScan(path, platform)

    return scan


def _reasons(
    storage: ObjectStorage,
    entries: Sequence[LayerEntry],
    flagged: AbstractSet[str],
    allow: Sequence[str] = (),
    archives: bool = True,
) -> Findings:
    """Every finding for the stored *entries* as `se push` words them, *flagged* ones
    holding credential-shaped bytes, sorted by *allow*; archives only if *archives*."""
    out = Findings(allow)
    for entry in entries:
        if entry.directory or entry.digest is None:
            continue
        path, size = entry.path, entry.size or 0
        if secret_name(path):
            add_finding(out, path, "credential file name")
            continue
        is_archive = path.lower().endswith(ARCHIVE_SUFFIXES)
        if is_archive and not archives:
            continue
        if path in flagged:
            add_finding(out, path, "looks like a credential")
        if is_archive:
            add_finding(out, path, NESTED_NOT_SCANNED)
        if path == "task.toml":
            # Refused, not a finding: no glob may let it reach the unbounded parse.
            if refusal := task_toml_refusal(size):
                raise UploadRefused(refusal)
            data = storage.read_range(entry.digest, 0, size - 1) if size else b""
            # Refused unreadable: an analysis or overlay never parses it again.
            if refusal := toml_secrets(data, out):
                raise UploadRefused(refusal)
    return out


async def check_upload_secrets(
    storage: ObjectStorage,
    streamed: StreamedBundle,
    *,
    allow: Sequence[str] = (),
    archives: bool = True,
) -> list[str]:
    """Refuse *streamed* when a finding matches no *allow* glob; returns the findings
    the globs allowed. Without *archives*, an archive the upload holds is no finding."""
    return await check_entry_secrets(
        storage, streamed.entries, streamed.flagged, allow, archives=archives
    )


async def check_entry_secrets(
    storage: ObjectStorage,
    entries: Sequence[LayerEntry],
    flagged: AbstractSet[str],
    allow: Sequence[str],
    *,
    archives: bool,
) -> list[str]:
    """Apply the same findings policy to bundles and separate history trees."""
    patterns = list(allow)
    if refusal := allow_limits_refusal(patterns):
        raise UploadRefused(refusal)
    try:
        reasons = await asyncio.to_thread(
            _reasons, storage, entries, flagged, patterns, archives
        )
    except AllowWorkSpent as exc:
        raise UploadRefused(str(exc)) from exc
    if reasons:
        raise SecretsRefused(
            "the upload looks like it holds credentials (allow a path you checked "
            "with se push --allow, or in the manifest's [scan] allow for an import: "
            "se.toml, or the ge.toml a repository has not renamed yet; a ge "
            "from before the server check does not send --allow, so update it): "
            + refusal_summary(reasons)
        )
    return reasons.allowed


def _stored_leaks(
    storage: ObjectStorage, entry: LayerEntry, platform: re.Pattern[str]
) -> bool:
    """Whether *entry*'s stored bytes look like a credential; blocking."""
    assert entry.digest is not None
    scan = LeakScan(entry.path, platform)
    try:
        with storage.open_reader(entry.digest, expected_size=entry.size or 0) as reader:
            while chunk := reader.read(STREAM_CHUNK_BYTES):
                scan.feed(chunk)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"{entry.path}: {entry.digest} is not in the content store"
        ) from exc
    return scan.close()


def _flagged(storage: ObjectStorage, entries: Sequence[LayerEntry]) -> set[str]:
    """Paths among *entries* whose stored bytes look like a credential; blocking."""
    platform = platform_key(get_settings().identity.api_key_prefix)
    return {
        entry.path
        for entry in entries
        if not entry.directory
        and entry.digest is not None
        and _stored_leaks(storage, entry, platform)
    }


async def flagged_stored(
    session: AsyncSession,
    storage: ObjectStorage,
    entries: Sequence[LayerEntry],
    key_prefix: str,
) -> frozenset[str]:
    """Paths among stored *entries* whose bytes look like a credential; a digest with no
    verdict under the current rules is read, after *session* commits, and recorded."""
    platform = platform_key(key_prefix)
    rules = scan_rules(platform)
    # Bytes alone decide most verdicts; a name with rules of its own is read each time.
    # Review note: this split is by path, so a template or config path is read even when
    # a plain path recorded a clean verdict for the same digest; `name_matters` covers
    # `.env.example` (`test_only_configs_and_templates_are_judged_by_name`).
    by_name: list[LayerEntry] = []
    by_bytes: dict[tuple[str, int], list[LayerEntry]] = {}
    for e in entries:
        if e.directory or e.digest is None:
            continue
        if name_matters(e.path):
            by_name.append(e)
        else:
            by_bytes.setdefault((e.digest, e.size or 0), []).append(e)
    table = ContentScan.__table__
    digests = sorted({digest for digest, _ in by_bytes})
    # Core, not ORM: thousands of rows come back as plain tuples.
    rows = await (await session.connection()).execute(
        sa.select(table.c.digest, table.c.size_bytes, table.c.flagged).where(
            table.c.rules == rules,
            table.c.digest == sa.any_(sa.literal(digests, sa.ARRAY(sa.Text))),
        )
    )
    # A verdict holds at the size it was read at; another declared size is read, and
    # the store's reader refuses bytes that are not that size (`CorruptObject`).
    # Review note: only `content-store-sweep --delete --writers-stopped` deletes stored
    # bytes, and it drops their verdicts in the same transaction; a sweep that dies
    # before committing keeps them, the window `content_store_sweep`'s own note names.
    known = {(digest, size): flagged for digest, size, flagged in rows.tuples()}
    # End the lookup's transaction so no connection waits on the reads below. A
    # verdict describes bytes, so a folder refused afterwards keeps it.
    await session.commit()
    unread = sorted(key for key in by_bytes if key not in known)
    work = [by_bytes[key][0] for key in unread] + by_name
    verdicts = [False] * len(work)
    pending = iter(enumerate(work))
    refused = asyncio.Event()

    async def reader() -> None:
        """Read entries in turn on the storage pool, off the default one launch and
        cancel calls share, until one fails."""
        for at, entry in pending:
            if refused.is_set():
                return
            try:
                verdicts[at] = await run_blocking(
                    _stored_leaks, storage, entry, platform
                )
            except Exception:
                refused.set()
                raise

    try:
        # A failed read cancels its peers' reads, so a refused folder reads no more.
        async with asyncio.TaskGroup() as readers:
            for _ in range(FILES_IN_FLIGHT):
                readers.create_task(reader())
    except ExceptionGroup as group:
        raise group.exceptions[0] from None
    read = dict(zip(unread, verdicts[: len(unread)], strict=True))
    named = verdicts[len(unread) :]
    await record_verdicts(session, rules, read)
    known |= read
    return frozenset(
        [e.path for key, same in by_bytes.items() if known[key] for e in same]
        + [e.path for e, found in zip(by_name, named, strict=True) if found]
    )


async def record_verdicts(
    session: AsyncSession, rules: str, read: Mapping[tuple[str, int], bool]
) -> None:
    """Record whether the bytes each (digest, size) in *read* names look like a
    credential under scanner *rules*; an existing verdict stands."""
    if not read:
        return
    keys = sorted(read)
    await session.execute(
        insert(ContentScan)
        .from_select(
            ["digest", "rules", "size_bytes", "flagged"],
            # In digest order, so folders sharing digests lock them in one order.
            sa.select(
                sa.func.unnest(sa.literal([d for d, _ in keys], sa.ARRAY(sa.Text))),
                sa.literal(rules),
                sa.func.unnest(
                    sa.literal([n for _, n in keys], sa.ARRAY(sa.BigInteger))
                ),
                sa.func.unnest(
                    sa.literal([read[key] for key in keys], sa.ARRAY(sa.Boolean))
                ),
            ),
        )
        .on_conflict_do_nothing()
    )


async def check_written_files(
    storage: ObjectStorage, entries: Sequence[LayerEntry]
) -> None:
    """Refuse stored files an author wrote outside an upload, such as in the editor,
    on any finding: there is no `allow` glob to name it."""

    def reasons() -> Findings:
        """The findings for *entries*, their bytes read from *storage*."""
        return _reasons(storage, entries, _flagged(storage, entries))

    if found := await asyncio.to_thread(reasons):
        raise SecretsRefused(
            "the file looks like it holds a credential: " + refusal_summary(found)
        )
