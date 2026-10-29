"""The credential check on a streamed upload, after its files are stored and before
anything indexes them: `ge push`'s rules for files, with nested archives left to it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
from collections.abc import Set as AbstractSet

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import text_array
from ge_api.db.tables import CredentialScan
from ge_api.services.bundle_stream import StreamedBundle, UploadRefused
from ge_core.config import get_settings
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.storage import ObjectStorage
from ge_core.secret_scan import (
    ARCHIVE_SUFFIXES,
    AllowWorkSpent,
    Findings,
    LeakScan,
    OverBudget,
    ScanTime,
    add_finding,
    allow_limits_refusal,
    platform_key,
    refusal_summary,
    secret_name,
    task_toml_refusal,
    toml_secrets,
)
from ge_core.storage_stream import STREAM_CHUNK_BYTES


class SecretsRefused(UploadRefused):
    """The upload holds what looks like a credential and no `allow` glob covers it."""


#: The server decodes no archive a task holds: each is one finding, which `X!*` allows.
NESTED_NOT_SCANNED = (
    "nested archive not scanned on the server; scan locally with ge push or allow it"
)


class _UploadScan(LeakScan):
    """A file's scan charged to its whole upload's scan time, refused past it."""

    def _check(self) -> None:
        """Scan the window, refusing the upload once the scan time is spent."""
        try:
            super()._check()
        except OverBudget as exc:
            raise UploadRefused(str(exc)) from exc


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
    """The byte check `store_streamed_bundle` runs on each file as it streams in, all
    of one upload's files sharing one scan-time budget; *allow* is refused up front."""
    if refusal := allow_limits_refusal(list(allow)):
        raise UploadRefused(refusal)
    platform = platform_key(key_prefix)
    spent = ScanTime()

    def scan(path: str, size: int) -> LeakScan | _Unscanned:
        """A scan of *path*, or none for a root task.toml its size already refuses."""
        # The root is `task.toml` or, in a wrapped bundle, `<folder>/task.toml`.
        root_toml = path.count("/") <= 1 and path.rpartition("/")[2] == "task.toml"
        if root_toml and task_toml_refusal(size):
            return _Unscanned()
        return _UploadScan(path, platform, spent)

    return scan


def _reasons(
    storage: ObjectStorage,
    entries: Sequence[LayerEntry],
    flagged: AbstractSet[str],
    allow: Sequence[str] = (),
    archives: bool = True,
) -> Findings:
    """Every finding for the stored *entries* as `ge push` words them, *flagged* ones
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
    patterns = list(allow)
    if refusal := allow_limits_refusal(patterns):
        raise UploadRefused(refusal)
    try:
        reasons = await asyncio.to_thread(
            _reasons, storage, streamed.entries, streamed.flagged, patterns, archives
        )
    except AllowWorkSpent as exc:
        raise UploadRefused(str(exc)) from exc
    if reasons:
        raise SecretsRefused(
            "the upload looks like it holds credentials (allow a path you checked "
            "with ge push --allow; a ge from before the server check does not send "
            "--allow, so update it): " + refusal_summary(reasons)
        )
    return reasons.allowed


def stored_flags(
    storage: ObjectStorage,
    entries: Sequence[LayerEntry],
    key_prefix: str,
    *,
    by_name: bool = True,
    spent: ScanTime | None = None,
) -> set[str]:
    """Paths among *entries* whose stored bytes look like a credential, each read under
    its own name, or by its bytes alone when not *by_name*; blocking, one budget."""
    platform = platform_key(key_prefix)
    spent = spent or ScanTime()
    found = set()
    for entry in entries:
        if entry.directory or entry.digest is None:
            continue
        scan = _UploadScan(entry.path if by_name else "", platform, spent)
        size = entry.size or 0
        try:
            with storage.open_reader(entry.digest, expected_size=size) as reader:
                while chunk := reader.read(STREAM_CHUNK_BYTES):
                    scan.feed(chunk)
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"{entry.path}: {entry.digest} is not in the content store"
            ) from exc
        if scan.close():
            found.add(entry.path)
    return found


async def check_written_files(
    storage: ObjectStorage, entries: Sequence[LayerEntry]
) -> None:
    """Refuse stored files an author wrote outside an upload, such as in the editor,
    on any finding: there is no `allow` glob to name it."""

    def reasons() -> Findings:
        """The findings for *entries*, their bytes read from *storage*."""
        prefix = get_settings().identity.api_key_prefix
        return _reasons(storage, entries, stored_flags(storage, entries, prefix))

    if found := await asyncio.to_thread(reasons):
        raise SecretsRefused(
            "the file looks like it holds a credential: " + refusal_summary(found)
        )


async def clean_digests(session: AsyncSession, digests: Iterable[str]) -> set[str]:
    """Those of *digests* whose bytes a scan already read whole and found clean."""
    wanted = set(digests)
    if not wanted:
        return set()
    rows = await session.scalars(
        sa.select(CredentialScan.digest).where(
            CredentialScan.digest == sa.any_(text_array(wanted))
        )
    )
    return set(rows)


async def record_clean(session: AsyncSession, digests: Iterable[str]) -> None:
    """Note that a scan read *digests* whole and found nothing; a racing note wins."""
    rows = sorted(set(digests))
    if rows:
        listed = sa.select(sa.func.unnest(text_array(rows)))
        await session.execute(
            pg_insert(CredentialScan)
            .from_select(["digest"], listed)
            .on_conflict_do_nothing()
        )
