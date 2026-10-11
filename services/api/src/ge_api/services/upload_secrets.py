"""The credential check on a streamed upload, after its files are stored and before
anything indexes them: `ge push`'s rules for files, with nested archives left to it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence

from ge_api.services.bundle_stream import StreamedBundle, UploadRefused
from ge_core.ports.storage import ObjectStorage
from ge_core.secret_scan import (
    ARCHIVE_SUFFIXES,
    Findings,
    LeakScan,
    add_finding,
    allow_limits_refusal,
    platform_key,
    refusal_summary,
    secret_name,
    toml_secrets,
)
from ge_core.storage_stream import SMALL_OBJECT_BYTES


class SecretsRefused(UploadRefused):
    """The upload holds what looks like a credential and no `allow` glob covers it."""


#: The server decodes no archive a task holds: each is one finding, which `X!*` allows.
NESTED_NOT_SCANNED = (
    "nested archive not scanned on the server; scan locally with ge push or allow it"
)


def member_scan(key_prefix: str) -> Callable[[str], LeakScan]:
    """The byte check `store_streamed_bundle` runs on each file as it streams in."""
    platform = platform_key(key_prefix)
    return lambda path: LeakScan(path, platform)


def _reasons(
    storage: ObjectStorage,
    streamed: StreamedBundle,
    key_prefix: str,
    allow: Sequence[str] = (),
) -> Findings:
    """Every finding for the stored files as `ge push` words them, sorted by *allow*;
    it runs on a worker thread and opens no archive the task holds."""
    out = Findings(allow)
    for entry in streamed.entries:
        if entry.directory or entry.digest is None:
            continue
        path, size = entry.path, entry.size or 0
        if secret_name(path):
            add_finding(out, f"{path}: credential file name")
            continue
        if path in streamed.flagged:
            add_finding(out, f"{path}: looks like a credential")
        if path.lower().endswith(ARCHIVE_SUFFIXES):
            add_finding(out, f"{path}: {NESTED_NOT_SCANNED}")
        # A task.toml past the parse cap is refused by name when it is parsed.
        if path == "task.toml" and 0 < size <= SMALL_OBJECT_BYTES:
            toml_secrets(storage.read_range(entry.digest, 0, size - 1), out)
    return out


async def check_upload_secrets(
    storage: ObjectStorage,
    streamed: StreamedBundle,
    *,
    key_prefix: str,
    allow: Sequence[str] = (),
) -> list[str]:
    """Refuse *streamed* when a finding matches no *allow* glob; returns the findings
    the globs allowed."""
    patterns = list(allow)
    if refusal := allow_limits_refusal(patterns):
        raise UploadRefused(refusal)
    reasons = await asyncio.to_thread(_reasons, storage, streamed, key_prefix, patterns)
    if reasons:
        raise SecretsRefused(
            "the upload looks like it holds credentials (allow a path you checked "
            "with ge push --allow; a ge from before the server check does not send "
            "--allow, so update it): " + refusal_summary(reasons)
        )
    return reasons.allowed
