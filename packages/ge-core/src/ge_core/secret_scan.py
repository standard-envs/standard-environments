"""Credential checks on files about to be stored: names, contents, archive members and
task.toml literals. The CLI runs them before an upload and the API on what it stored."""

from __future__ import annotations

import fnmatch
import io
import re
import struct
import tarfile
import tomllib
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ge_core.bounded_tar import BoundedTarInfo, TarHeadersTooLarge
from ge_core.scrubber import SHAPES, is_sensitive_key

#: File names that only ever hold credentials.
_SECRET_NAMES = re.compile(
    r"(^|/)(\.env(\.[^/]+)?|[^/]+\.env|\.netrc|auth\.json|credentials(\.json)?|"
    r"antigravity-oauth-token|id_(rsa|dsa|ecdsa|ed25519)|[^/]*\.(pem|key|p12|pfx))$"
)
#: Committed dotenv templates carry placeholders, so they ship.
_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")


def _template_name(path: str) -> bool:
    """Whether *path* is a dotenv template: `<any>.env[.<more>].<suffix>`, checked by
    string search, since a regex for it backtracks exponentially on repeated dots."""
    name = path.rpartition("/")[2]
    for suffix in _TEMPLATE_SUFFIXES:
        if name.endswith(suffix):
            stem = name[: -len(suffix)]
            return stem.endswith(".env") or ".env." in stem[:-1]
    return False


def secret_name(path: str) -> bool:
    """Whether *path* names a file that only ever holds credentials."""
    return bool(_SECRET_NAMES.search(path)) and not _template_name(path)


#: Shapes the platform's sensitive-key registry lacks. They stay here because that
#: policy file is hashed into custom-agent source identities; adding rows re-keys runs.
_EXTRA_SHAPES = (
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # A JWT starts a run of token characters. The registry's form also starts after a
    # `-` inside a run, so `eyJ-` repeated retries every start across the whole run.
    re.compile(
        r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    ),
)
#: Registry shapes whose search time grows with the square of hostile input, replaced
#: by the linear forms above; for a PEM key the BEGIN line alone is the finding.
_QUADRATIC_SHAPES = frozenset({"private-key", "oauth-jwt"})
_UPLOAD_SHAPES = (
    tuple(pattern for name, pattern in SHAPES if name not in _QUADRATIC_SHAPES)
    + _EXTRA_SHAPES
)
#: Package-manager configs: committed for settings, refused only when they carry auth.
#: Only these files are read for `password` lines; elsewhere such a line is task data.
_CONFIG_NAMES = re.compile(r"(^|/)\.(npmrc|pypirc)$")
_CONFIG_AUTH = re.compile(
    rb"^[ \t]*(\S*:)?_(authToken|auth|password)[ \t]*=|^[ \t]*password[ \t]*[=:]",
    re.MULTILINE,
)


#: The platform's own key prefix when no stored key says otherwise.
DEFAULT_KEY_PREFIX = "ge-sk-"
#: Archive formats opened and scanned member by member, to `_MAX_DEPTH` levels.
ARCHIVE_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".zip")
_MAX_DEPTH = 3
#: A central-directory record's fixed part, read for its three variable lengths.
_CENTRAL_RECORD = struct.Struct("<28xHHH12x")
#: An archive inside a scanned archive is copied into memory up to this size.
_MAX_NESTED_COPY_BYTES = 64 * 1024 * 1024
#: Per shipped archive, everything inside it together; past either, it is refused.
_MAX_INSPECT_BYTES = 512 * 1024 * 1024
_MAX_INSPECT_MEMBERS = 100_000
#: Handles onto an archive's members, whose backward seeks re-read that archive.
_MEMBER_HANDLES = (tarfile.ExFileObject, zipfile.ZipExtFile)


def key_prefix(key: str) -> str:
    """The prefix a platform key was issued under: `<prefix><12 hex>.<secret>`."""
    match = re.match(r"(.+?)[0-9a-f]{12}\.", key)
    return match.group(1) if match else DEFAULT_KEY_PREFIX


def platform_key(prefix: str) -> re.Pattern[str]:
    """This deployment's own API key shape, under its configured prefix."""
    return re.compile(
        rf"(?<![A-Za-z0-9_-]){re.escape(prefix)}[0-9a-f]{{12}}\.[A-Za-z0-9_-]{{20,}}"
    )


def _leaks(name: str, data: bytes, platform: re.Pattern[str]) -> bool:
    """Whether *data*, read from a file called *name*, holds a credential."""
    text = data.decode("latin-1")
    return bool(
        any(pattern.search(text) for pattern in _UPLOAD_SHAPES)
        or platform.search(text)
        or (_CONFIG_NAMES.search(name) and _CONFIG_AUTH.search(data))
    )


_SCAN_BYTES = 4 * 1024 * 1024
#: Carried between chunks so a token split across a boundary is still seen whole.
#: A longer run needs no more: every shape matches on its first 64 bytes, except a
#: JWT, which needs its segments, and those stay far under 64 KiB (servers cap
#: headers near 8 KiB). The check is for keys left in by mistake, not hidden ones.
_OVERLAP = 64 * 1024


class LeakScan:
    """One file's bytes checked as they pass, in any chunk sizes; `found` is the
    answer once the last chunk is fed."""

    def __init__(self, name: str, platform: re.Pattern[str]) -> None:
        """Check the file called *name* against the shapes and *platform*'s keys."""
        self._name = name
        self._platform = platform
        self._tail = b""
        self._pending: list[bytes] = []
        self._pending_bytes = 0
        self.found = False

    def feed(self, chunk: bytes) -> None:
        """Check the gathered bytes once `_SCAN_BYTES` are in, keeping an overlap."""
        if self.found or not chunk:
            return
        self._pending.append(bytes(chunk))
        self._pending_bytes += len(chunk)
        if self._pending_bytes >= _SCAN_BYTES:
            self._check()

    def close(self) -> bool:
        """Check whatever is still gathered; returns `found`."""
        if self._pending and not self.found:
            self._check()
        return self.found

    def _check(self) -> None:
        """Scan the overlap plus the gathered bytes, then keep the new overlap."""
        window = self._tail + b"".join(self._pending)
        self.found = _leaks(self._name, window, self._platform)
        self._tail = window[-_OVERLAP:]
        self._pending, self._pending_bytes = [], 0


class OverBudget(Exception):
    """An archive's contents passed the inspection budget; the reason names which."""


@dataclass
class InspectionBudget:
    """Decompressed bytes and members archives may spend being inspected: one shipped
    archive on the author's machine, one whole upload on the server."""

    bytes_left: int = _MAX_INSPECT_BYTES
    members_left: int = _MAX_INSPECT_MEMBERS

    def spend(self, size: int = 0, members: int = 0) -> None:
        """Charge *size* bytes and *members* members, or raise `OverBudget`."""
        self.bytes_left -= size
        self.members_left -= members
        if self.bytes_left < 0:
            raise OverBudget("archive expands past the inspection limit")
        if self.members_left < 0:
            raise OverBudget("archive has too many members to inspect")


def _chunks(handle: Any, budget: InspectionBudget | None) -> Any:
    """*handle*'s bytes in `_SCAN_BYTES` chunks, each charged to *budget* if any."""
    while chunk := handle.read(_SCAN_BYTES):
        if budget is not None:
            budget.spend(size=len(chunk))
        yield chunk


def _stream_leaks(
    name: str,
    handle: Any,
    platform: re.Pattern[str],
    budget: InspectionBudget | None = None,
) -> bool:
    """Whether any part of *handle*, read in overlapping chunks, holds a credential."""
    scan = LeakScan(name, platform)
    # Read to the end even once found: a tar skips a member's tail by decompressing
    # it, so every byte is charged here rather than spent unseen.
    for chunk in _chunks(handle, budget):
        scan.feed(chunk)
    return scan.close()


def scan_file(
    handle: Any,
    where: str,
    size: int,
    depth: int,
    platform: re.Pattern[str],
    out: list[str],
    budget: InspectionBudget | None = None,
) -> None:
    """One file at *where*: its name, its whole content, its members if an archive.
    Findings go to *out* as they appear, so a later refusal never hides them."""
    if secret_name(where.rpartition("!")[2]):
        out.append(f"{where}: credential file name")
        if budget is not None:
            budget.spend(size=size)  # the archive still decompresses what is skipped
        return
    archive = where.lower().endswith(ARCHIVE_SUFFIXES)
    charge = budget
    if archive and isinstance(handle, _MEMBER_HANDLES):
        # A member's seeks re-decompress the archive around it, so copy it once, in
        # memory (the control plane writes no temp files), charged as it is copied.
        if size > (_MAX_INSPECT_BYTES if depth == 0 else _MAX_NESTED_COPY_BYTES):
            out.append(f"{where}: archive too large to inspect")
            if budget is not None:
                budget.spend(size=size)
            return
        copy = io.BytesIO()
        for chunk in _chunks(handle, budget):
            copy.write(chunk)
        handle, charge = copy, None
        handle.seek(0)
    if _stream_leaks(where, handle, platform, charge):
        out.append(f"{where}: looks like a credential")
    if archive:
        handle.seek(0)
        scan_archive_file(handle, where, size, depth, platform, out, budget)


def scan_archive_file(
    handle: Any,
    where: str,
    size: int,
    depth: int,
    platform: re.Pattern[str],
    out: list[str],
    budget: InspectionBudget | None = None,
) -> None:
    """The members of the archive file at *where*, read from *handle*'s start; a
    seekable handle is read in place, any other one is copied into memory first."""
    if size > _MAX_INSPECT_BYTES:
        out.append(f"{where}: archive too large to inspect")
        return
    # Each shipped archive gets its own budget, shared by everything inside it.
    own = budget is None
    if budget is None:
        budget = InspectionBudget(_MAX_INSPECT_BYTES, _MAX_INSPECT_MEMBERS)
    try:
        inner = (
            handle if handle.seekable() else io.BytesIO(b"".join(_chunks(handle, None)))
        )
        _scan_archive(inner, where, depth + 1, platform, out, budget)
    except OverBudget as exc:
        if not own:
            raise
        out.append(f"{where}: {exc}")


def _scan_archive(
    handle: Any,
    rel: str,
    depth: int,
    platform: re.Pattern[str],
    out: list[str],
    budget: InspectionBudget,
) -> None:
    """Every member of the tar or zip at *rel*; one we cannot read through is refused,
    keeping what it already showed."""
    if depth > _MAX_DEPTH:
        out.append(f"{rel}: archive nested too deep to inspect")
        return
    try:
        if rel.lower().endswith(".zip"):
            # ZipFile builds every entry of the central directory at once, so the
            # records it holds are counted first, whatever its end record claims.
            if _zip_records(handle, budget.members_left) > budget.members_left:
                raise OverBudget("archive has too many members to inspect")
            with zipfile.ZipFile(handle) as archive:
                # In file order, so each member's read moves forward through the file.
                infos = sorted(archive.infolist(), key=lambda info: info.header_offset)
                for info in infos:
                    budget.spend(members=1)
                    if not info.is_dir():
                        with archive.open(info) as inner:
                            where = f"{rel}!{info.filename}"
                            scan_file(
                                inner,
                                where,
                                info.file_size,
                                depth,
                                platform,
                                out,
                                budget,
                            )
        else:
            with tarfile.open(fileobj=handle, tarinfo=BoundedTarInfo) as archive:
                for member in archive:
                    budget.spend(members=1)
                    entry = archive.extractfile(member) if member.isfile() else None
                    if entry is None:
                        # tarfile skips any other member's data by decompressing it.
                        budget.spend(size=member.size)
                    else:
                        where = f"{rel}!{member.name}"
                        scan_file(
                            entry, where, member.size, depth, platform, out, budget
                        )
    except (
        tarfile.TarError,
        zipfile.BadZipFile,
        OSError,
        EOFError,
        zlib.error,
        RuntimeError,  # an encrypted zip entry
        NotImplementedError,  # a zip compression method Python cannot read
        ValueError,  # a zip name that is not UTF-8, or an offset before the file
        TarHeadersTooLarge,
    ) as exc:
        out.append(f"{rel}: unreadable archive ({exc})")


def _zip_records(handle: Any, limit: int) -> int:
    """How many records the zip's central directory holds, walked as ZipFile walks it,
    stopping past *limit*; 0 when there is no end record."""
    z: Any = zipfile  # its end-record helpers are private but stable since 2.x
    end = z._EndRecData(handle)
    if end is None:
        return 0
    size = end[z._ECD_SIZE]
    start = end[z._ECD_LOCATION] - size
    if end[z._ECD_SIGNATURE] == z.stringEndArchive64:
        start -= z.sizeEndCentDir64 + z.sizeEndCentDir64Locator
    handle.seek(start)
    records = 0
    while size > 0 and records <= limit:
        fixed = handle.read(_CENTRAL_RECORD.size)
        if len(fixed) < _CENTRAL_RECORD.size or fixed[:4] != z.stringCentralDir:
            # ZipFile would read the whole declared directory before finding this.
            raise zipfile.BadZipFile("malformed central directory")
        name, extra, comment = _CENTRAL_RECORD.unpack(fixed)
        handle.seek(name + extra + comment, io.SEEK_CUR)
        size -= _CENTRAL_RECORD.size + name + extra + comment
        records += 1
    handle.seek(0)
    return records


def allow_matcher(patterns: list[str]) -> Callable[[str], bool]:
    """Whether a refusal's path matches a glob the author passed to `--allow`, the
    globs compiled once into one pattern for every refusal it is asked about."""
    if not patterns:
        return lambda _reason: False
    joined = re.compile("|".join(fnmatch.translate(pattern) for pattern in patterns))
    return lambda reason: joined.match(reason.rpartition(": ")[0]) is not None


#: How task.toml names a secret it does not hold: `${NAME}` or `${NAME:-default}`.
_PLACEHOLDER = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(:-[^}]*)?\}")


def toml_secrets(data: bytes) -> list[str]:
    """Literal values under the platform's sensitive key names in a task.toml."""
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return []  # the structure check refuses a task.toml it cannot parse
    reasons: list[str] = []

    def walk(node: Any, path: str) -> None:
        """Visit every string value, naming it by its dotted key path."""
        if isinstance(node, dict):
            for key, value in node.items():
                where = f"{path}.{key}" if path else str(key)
                if isinstance(value, str) and is_sensitive_key(str(key)):
                    if value and not _PLACEHOLDER.fullmatch(value):
                        reasons.append(f"task.toml: {where} holds a literal secret")
                else:
                    walk(value, where)
        elif isinstance(node, list):
            for item in node:
                walk(item, path)

    walk(document, "")
    return reasons
