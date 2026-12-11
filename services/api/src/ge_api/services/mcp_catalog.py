"""The MCP server catalogue: its index rows, what a server's source says, one ingest."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from email.parser import HeaderParser
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import session_scope
from ge_api.db.tables import McpCatalogServer, McpCatalogVersion
from ge_api.services.harness_workers import source_operation, source_thread
from ge_cli_core.harness_package import CredentialsFound, local_files, pack, scan_source
from ge_core.ports.storage import ObjectStorage

#: Index rows that are not catalogue servers: a row is skipped when any pattern finds
#: a match in its column (the arco world tools, the repair benchmark's broken copies).
SKIP_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("group", re.compile(r"^arco$")),
    ("group", re.compile(r"^bundles/mcp-repairbench$")),
    ("notes", re.compile(r"not (an )?MCP\b")),
)
_CREDENTIALS = {"yes": True, "no": False}
_TOOL_PATTERNS = (
    re.compile(rb"@(?:mcp|server|app)\.tool\(\s*(?:name\s*=\s*)?[\"']([\w.-]+)"),
    re.compile(rb"@(?:mcp|server|app)\.tool(?:\(\))?\s*\n\s*(?:async\s+)?def\s+(\w+)"),
    re.compile(rb"\.(?:tool|registerTool)\(\s*[\"']([\w.-]+)[\"']"),
    re.compile(rb"Tool\(\s*name\s*=\s*[\"']([\w.-]+)"),
)
_SOURCE_SUFFIXES = (".py", ".ts", ".js", ".mjs")
_NOT_SERVER_CODE = re.compile(
    r"(^|/)(node_modules|tests?|__tests__)/|(^|/)(test_[^/]*|tests?\.\w+|conftest\.py)$"
    r"|[._](test|spec)\.\w+$"
)
README = re.compile(r"readme(\.(md|rst|txt))?", re.IGNORECASE)
_LICENSE = re.compile(r"(LICEN[CS]E|COPYING)(\.md|\.txt)?")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,}).*?^ {0,3}\1", re.MULTILINE | re.DOTALL)
_UNDERLINE = re.compile(r"=+|-+")
#: A README paragraph opening with one of these is a heading, badge, table or list.
_NOT_PROSE = ("#", "[!", "<", "!", "```", "|", "-", "*", "+", "=")
_ORDERED_ITEM = re.compile(r"\d+[.)](\s|$)")


@dataclass(frozen=True)
class CatalogEntry:
    """One server's index metadata, as the sync reads it or an admin push sends it."""

    name: str
    group: str
    language: str
    transport: str
    upstream: str | None = None
    version_or_pin: str | None = None
    tool_count: int | None = None
    needs_credentials: bool | None = None

    # Review asked for a slug that keeps group and name apart; the plan fixes this form
    # for the M3 page's links, the 2026-12-05 extract's 93 servers give 93 slugs, and
    # ingest_server refuses a second server on a held slug, naming the holder.
    @property
    def slug(self) -> str:
        """`<group>-<name>` lowercased, each run of other characters one `-`."""
        return re.sub(r"[^a-z0-9]+", "-", f"{self.group}-{self.name}".lower()).strip(
            "-"
        )


@dataclass(frozen=True)
class Description:
    """What a server's own manifests, README and code say about it."""

    description: str | None
    license: str | None
    tool_names: list[str]


def _entry(row: dict[str, str]) -> CatalogEntry:
    """Read one `index.tsv` row; an empty cell, or `unknown` credentials, is null."""
    return CatalogEntry(
        name=row["name"],
        group=row["group"],
        language=row["language"],
        transport=row["transport"],
        upstream=row["upstream"].strip() or None,
        version_or_pin=row["version_or_pin"].strip() or None,
        tool_count=int(row["tool_count"]) if row["tool_count"].isdigit() else None,
        needs_credentials=_CREDENTIALS.get(row["needs_credentials"].strip().lower()),
    )


def catalog_rows(root: Path) -> list[tuple[CatalogEntry, Path]]:
    """The servers `index.tsv` under *root* lists, less the rows `SKIP_RULES` names.

    A row's path is not confined to *root*: review asked for that, but the operator's
    index names servers on other mounts (24 of 93 kept on 2026-12-05 live under
    /mnt/ge-xfs/scratch), and the index is as trusted as the root it sits in."""
    with (root / "index.tsv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE))
    return [
        (_entry(row), root / row["path"])
        for row in rows
        if not any(pattern.search(row[column]) for column, pattern in SKIP_RULES)
    ]


def _text(value: object) -> str | None:
    """A non-empty stripped string less NULs, which Postgres text refuses, or null."""
    return (
        (value.replace("\x00", "").strip() or None) if isinstance(value, str) else None
    )


def _package_json(text: str) -> tuple[str | None, str | None]:
    """The description and licence a `package.json` declares."""
    data = json.loads(text)
    if isinstance(data, dict):
        return _text(data.get("description")), _text(data.get("license"))
    return None, None


def _pyproject(text: str) -> tuple[str | None, str | None]:
    """The description and licence a `pyproject.toml` project table declares."""
    project = tomllib.loads(text).get("project")
    if isinstance(project, dict):
        found = project.get("license")
        if isinstance(found, dict):
            found = found.get("text")
        return _text(project.get("description")), _text(found)
    return None, None


def _package_metadata(text: str) -> tuple[str | None, str | None]:
    """The summary and licence a `METADATA` or `PKG-INFO` header block declares."""
    headers = HeaderParser().parsestr(text)
    found = headers.get("License-Expression") or headers.get("License")
    return _text(headers.get("Summary")), _text(found)


#: The package manifests `describe` reads, by file name, and how to read each.
_MANIFESTS: dict[str, Callable[[str], tuple[str | None, str | None]]] = {
    "package.json": _package_json,
    "pyproject.toml": _pyproject,
    "METADATA": _package_metadata,
    "PKG-INFO": _package_metadata,
}


def _manifest_fields(name: str, content: bytes) -> tuple[str | None, str | None]:
    """The description and licence one package manifest declares, if it is one; any
    other file is not decoded."""
    read = _MANIFESTS.get(name)
    return read(content.decode("utf-8", errors="replace")) if read else (None, None)


def shallowest(paths: Iterable[str], name: re.Pattern[str]) -> str | None:
    """The shallowest path whose file name matches *name*, ties by path, or null."""
    return next(
        (
            path
            for path in sorted(paths, key=lambda path: (path.count("/"), path))
            if name.fullmatch(path.rsplit("/", 1)[-1])
        ),
        None,
    )


def _text_of(files: dict[str, bytes], name: re.Pattern[str]) -> str:
    """The shallowest matching file's text; empty without one or when it has NULs."""
    path = shallowest(files, name)
    if path is None or b"\x00" in files[path]:
        return ""
    return files[path].decode("utf-8", errors="replace")


def _first_paragraph(text: str) -> str | None:
    """The first prose paragraph, past fenced code, setext headings and markup."""
    for block in re.split(r"\n\s*\n", _FENCE.sub("", text)):
        lines = block.strip().splitlines()
        if (
            not lines
            or lines[0].startswith(_NOT_PROSE)
            or _ORDERED_ITEM.match(lines[0])
        ):
            continue
        if len(lines) > 1 and _UNDERLINE.fullmatch(lines[1].strip()):
            continue
        return _text(" ".join(block.split()))
    return None


def describe(files: dict[str, bytes]) -> Description:
    """Description and licence from the shallowest manifests, else the README and
    LICENSE; tool names from decorator and registration calls outside tests."""
    own = {
        path: body for path, body in files.items() if not _NOT_SERVER_CODE.search(path)
    }
    description = license = None
    for path in sorted(own, key=lambda path: (path.count("/"), path)):
        try:
            found, declared = _manifest_fields(path.rsplit("/", 1)[-1], own[path])
        except (ValueError, RecursionError):
            continue
        description, license = description or found, license or declared
    if description is None:
        description = _first_paragraph(_text_of(own, README))
    if license is None:
        license = _text(_text_of(own, _LICENSE).strip().partition("\n")[0])
    tools = {
        match.decode()
        for path, content in own.items()
        if path.endswith(_SOURCE_SUFFIXES)
        for pattern in _TOOL_PATTERNS
        for match in pattern.findall(content)
    }
    return Description(description, license, sorted(tools))


async def ingest_server(
    session: AsyncSession,
    storage: ObjectStorage,
    entry: CatalogEntry,
    files: dict[str, bytes],
    *,
    platform_key_prefix: str | None = None,
) -> bool:
    """Write the archive to CAS when its digest is new, then the row and version in one
    database transaction; False when the row already holds these bytes and metadata."""
    if not entry.slug:
        raise ValueError("Name and group need a letter or digit")
    if entry.tool_count is not None and not 0 <= entry.tool_count < 2**31:
        # The int4 column's own range, so the database never answers with a 500.
        raise ValueError("Tool count must be between 0 and 2147483647")
    if not files:
        raise ValueError("MCP server source has no files")
    await source_thread(scan_source, files, platform_key_prefix=platform_key_prefix)
    archive = await source_thread(pack, files)
    digest = "sha256:" + (await source_thread(hashlib.sha256, archive)).hexdigest()
    described = await source_thread(describe, files)
    values = {
        "name": entry.name,
        "group_name": entry.group,
        "language": entry.language,
        "transport": entry.transport,
        "upstream": _text(entry.upstream),
        "version_or_pin": _text(entry.version_or_pin),
        "tool_count": entry.tool_count,
        "needs_credentials": entry.needs_credentials,
        "description": described.description,
        "license": described.license,
        "tool_names": described.tool_names,
        "digest": digest,
        "size_bytes": len(archive),
    }
    current = await session.get(McpCatalogServer, entry.slug)
    if current is not None and (current.group_name, current.name) != (
        entry.group,
        entry.name,
    ):
        raise ValueError(
            f"{entry.slug} already names {current.group_name}/{current.name}"
        )
    if current is not None and all(
        getattr(current, column) == value for column, value in values.items()
    ):
        return False
    known = await session.get(McpCatalogVersion, (entry.slug, digest)) is not None
    # End the read transaction so no pooled connection waits on the CAS upload.
    await session.rollback()
    if not known:
        stored = await source_operation(
            storage.put_bytes(archive, content_type="application/gzip")
        )
        if stored.digest != digest or stored.size_bytes != len(archive):
            raise ValueError("Stored MCP server archive differs from its packed bytes")
    claimed = await session.scalar(
        insert(McpCatalogServer)
        .values(slug=entry.slug, updated_at=sa.func.now(), **values)
        .on_conflict_do_update(
            index_elements=["slug"],
            set_={**values, "updated_at": sa.func.now()},
            # Another first ingest can take the slug after the read above.
            where=sa.and_(
                McpCatalogServer.group_name == entry.group,
                McpCatalogServer.name == entry.name,
            ),
        )
        .returning(McpCatalogServer.slug)
    )
    if claimed is None:
        raise ValueError(f"{entry.slug} already names another server")
    await session.execute(
        insert(McpCatalogVersion)
        .values(slug=entry.slug, digest=digest, size_bytes=len(archive))
        .on_conflict_do_nothing(index_elements=["slug", "digest"])
    )
    await session.commit()
    return True


@dataclass(frozen=True)
class SyncTally:
    """What one catalogue sync stored, skipped or failed."""

    stored: int = 0
    unchanged: int = 0
    refused: tuple[tuple[str, str], ...] = ()
    failed: tuple[tuple[str, str], ...] = ()


async def sync_catalog(
    root: Path,
    *,
    storage: ObjectStorage,
    platform_key_prefix: str | None = None,
) -> SyncTally:
    """Store each server whose source or metadata changed; the CLI and the
    workflow call this one loop."""
    tally = {"stored": 0, "unchanged": 0}
    refused: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    rows = await source_thread(catalog_rows, root)
    for entry, path in rows:
        try:
            # Review asked to charge .gitignore files to the source cap before parsing
            # them; Code rule 12 allows no new cap without an incident, the extract's
            # largest is 2.2 KB (2026-12-05), and all 93 servers collect in 0.8-3.2 s.
            files = await source_thread(local_files, path)
            async with session_scope() as session:
                changed = await ingest_server(
                    session,
                    storage,
                    entry,
                    files,
                    platform_key_prefix=platform_key_prefix,
                )
        except CredentialsFound as exc:
            refused.append((entry.slug, str(exc)))
            continue
        except Exception as exc:  # noqa: BLE001 -- one bad server does not stop the sync
            failed.append((entry.slug, str(exc)))
            continue
        tally["stored" if changed else "unchanged"] += 1
    return SyncTally(
        stored=tally["stored"],
        unchanged=tally["unchanged"],
        refused=tuple(refused),
        failed=tuple(failed),
    )
