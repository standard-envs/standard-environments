"""One committed eval's files, read from its owner's repository at the default branch's
newest commit, as the Eval library shows them beside the build's own files."""

from __future__ import annotations

import asyncio
import codecs
from contextlib import aclosing
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from pydantic import AfterValidator
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RepoSource
from ge_api.services.bundle_stream import unsafe_path
from ge_api.services.repo_sources import (
    RepoSourceNotFound,
    authorize_source,
    list_repo_sources,
)
from ge_cli_core.scrub_cuts import before_open_match
from ge_cli_core.scrubber import scrub
from ge_cli_core.secret_scan import secret_name
from ge_core.github_app import GithubApp, TreeEntry
from ge_core.ports.identity import Principal
from ge_core.repo_tasks import REGULAR_MODES

#: How much of a file is shown: the cut the build's own files are kept with
#: (`TASK_FILE_MAX` in trace-to-skill), so both versions end at the same place.
SHOWN_BYTES = 256 * 1024
#: Read past the cut, so a credential across it is masked whole.
READ_BYTES = 2 * SHOWN_BYTES
#: Where a NUL makes a file binary, as for the build's own files.
BINARY_PROBE_BYTES = 8192
#: What makes a folder under `evals/` an eval.
TASK_FILE = "task/task.toml"


class EvalTreeMissing(LookupError):
    """The branch has no such eval, or the eval lists no such file."""


class EvalTreeMoved(RuntimeError):
    """The branch is not at the asked revision, or GitHub cannot list its files."""


def eval_folder(value: str) -> str:
    """*value* as `evals/<name>`, the one folder a publication writes, or ValueError."""
    if unsafe_path(value) or value.count("/") != 1 or not value.startswith("evals/"):
        raise ValueError("must be an eval's folder, such as evals/web")
    return value


EvalFolder = Annotated[str, AfterValidator(eval_folder)]


@dataclass(frozen=True, slots=True)
class Published:
    """Where a publication receipt says an eval went. A receipt from before ids were
    kept has only the repository's name; with an id, the name is not read."""

    path: str
    repository_id: int | None
    repository: str | None


@dataclass(frozen=True, slots=True)
class EvalTree:
    """An eval's readable files at one commit, by path inside its folder."""

    source_id: UUID
    full_name: str
    path: str
    revision: str
    files: dict[str, TreeEntry]


@dataclass(frozen=True, slots=True)
class EvalFile:
    """One file as shown: masked text cut at `SHOWN_BYTES`, or None for a binary."""

    path: str
    size: int
    binary: bool
    truncated: bool
    text: str | None


async def _published_source(
    session: AsyncSession, principal: Principal, published: Published
) -> RepoSource:
    """The caller's own source a receipt names, or `RepoSourceNotFound`."""
    if published.repository_id is not None:
        row = await session.scalar(
            sa.select(RepoSource).where(
                RepoSource.owner_id == principal.user_id,
                RepoSource.github_repo_id == published.repository_id,
            )
        )
        rows = [] if row is None else [row]
    else:
        rows = await list_repo_sources(
            session, principal, full_name=published.repository
        )
    # Two of one stored name mean one was renamed: the receipt does not say which.
    if len(rows) != 1:
        raise RepoSourceNotFound("this eval's repository is not one you connected")
    return rows[0]


def _readable(entry: TreeEntry, path: str) -> bool:
    """Whether *entry*, at *path* in its eval, is a regular file safe to show; no name
    on its whole path may mean a credential, in any letter case."""
    names = entry.path.lower()
    return (
        entry.kind == "blob"
        and entry.mode in REGULAR_MODES
        and not unsafe_path(path)
        and not secret_name(names)
        # A folder named like a dotenv file hides what it holds too.
        and not any(p.startswith(".env") and secret_name(p) for p in names.split("/"))
    )


async def _open(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp,
    published: Published,
    revision: str | None,
) -> tuple[str, EvalTree]:
    """A token for the eval's repository, and the eval's tree at the newest commit."""
    source = await _published_source(session, principal, published)
    # Release the database connection while GitHub answers, then save a rename.
    await session.commit()
    token = await authorize_source(session, source, github)
    await session.commit()
    # The stored name is GitHub's own by now; an old one may since name another.
    if (
        published.repository_id is None
        and source.full_name.lower() != (published.repository or "").lower()
    ):
        raise RepoSourceNotFound("this eval's repository is not one you connected")
    head = await github.head_commit(token, source.full_name, source.default_branch)
    # Only the branch's own commit: GitHub serves a fork's and an unmerged branch's
    # commits through the repository as well.
    if revision is not None and revision != head:
        raise EvalTreeMoved(f"{source.default_branch} has moved to {head}")
    try:
        entries = await github.tree(token, source.full_name, head)
    except ValueError as exc:
        raise EvalTreeMoved(str(exc)) from exc
    root = f"{published.path}/"
    files = {
        path: entry
        for entry in entries
        if entry.path.startswith(root)
        and _readable(entry, path := entry.path.removeprefix(root))
    }
    if TASK_FILE not in files:
        raise EvalTreeMissing(f"no eval at {published.path} on {source.default_branch}")
    return token, EvalTree(
        source.source_id, source.full_name, published.path, head, files
    )


async def read_eval_tree(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp,
    published: Published,
    revision: str | None = None,
) -> EvalTree:
    """The eval's files at the default branch's newest commit, which must be *revision*
    when one is given."""
    _, tree = await _open(session, principal, github, published, revision)
    return tree


def _shown(path: str, size: int, data: bytes) -> EvalFile:
    """*data*, a file's first bytes, as the library shows it."""
    if b"\0" in data[:BINARY_PROBE_BYTES]:
        return EvalFile(path, size, binary=True, truncated=False, text=None)
    cut = size > len(data)
    raw = codecs.getincrementaldecoder("utf-8")("replace").decode(data, final=not cut)
    if cut:
        # No rule masks part of a credential, so one the read's end leaves open is left
        # out. A span open for half the read is no credential, such as a lone quote's.
        raw = raw[: before_open_match(raw, len(raw), len(raw) // 2)]
    text = scrub(raw).encode()
    return EvalFile(
        path,
        size,
        binary=False,
        truncated=cut or len(text) > SHOWN_BYTES,
        text=text[:SHOWN_BYTES].decode("utf-8", errors="ignore"),
    )


async def read_eval_file(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp,
    published: Published,
    revision: str,
    path: str,
) -> EvalFile:
    """One listed file at *revision*, read by the blob id Git gave for it, so *path*
    reaches nothing the list leaves out."""
    token, tree = await _open(session, principal, github, published, revision)
    entry = tree.files.get(path)
    if entry is None:
        raise EvalTreeMissing(f"no file {path} in {published.path}")
    data = bytearray()
    async with aclosing(github.blob(token, tree.full_name, entry.sha)) as chunks:
        async for chunk in chunks:
            data += chunk
            if len(data) >= READ_BYTES:
                break
    # Masking half a megabyte took up to 4 s (2026-12-29), so not on the event loop.
    # Review (PR 5081) shown invalid: no slot per user or in total bounds these reads,
    # as a limit needs a measured incident (Code rule 12).
    return await asyncio.to_thread(_shown, path, entry.size, bytes(data[:READ_BYTES]))
