"""Credential checks on files about to be stored: names, contents, archive members and
task.toml literals. The API runs all but archive members, which only `se push` opens."""

from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import lzma
import re
import struct
import tarfile
import time
import tomllib
import zipfile
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any

from ge_cli_core.bounded_tar import BoundedTarInfo, TarHeadersTooLarge
from ge_cli_core.scrubber import SHAPES, is_sensitive_key

#: File names that only ever hold credentials, shared with the web drop zone.
_FILENAME_POLICY = json.loads(
    files("ge_cli_core")
    .joinpath("secret-filename-policy.json")
    .read_text(encoding="utf-8")
)
_SECRET_NAMES = re.compile(_FILENAME_POLICY["secret_name_pattern"])
#: Committed dotenv templates carry placeholders, so they ship.
_TEMPLATE_SUFFIXES: tuple[str, ...] = tuple(_FILENAME_POLICY["template_suffixes"])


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


#: The leading guard of the platform key and every vendor token shape the upload scan
#: searches: no ASCII key character or `-` right before it, so no base64url run matches.
_DASH_GUARD = "(?<![A-Za-z0-9_-])"

#: Linear upload-scan replacement for the quadratic `private-key` block in the registry.
_EXTRA_SHAPES = (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),)
#: Registry shapes whose search time grows with the square of hostile input, replaced
#: by linear forms: a PEM key's BEGIN line alone, and `_has_jwt` for the JWT.
_QUADRATIC_SHAPES = frozenset({"private-key", "oauth-jwt"})
#: Registry shapes whose match holds whitespace, so none lies inside a base64url run;
#: the scan keeps their `\b`, and a `-Bearer <token>` diff line is still a finding.
_SPACED_SHAPES = frozenset({"bearer"})


def _scan_shape(shape: re.Pattern[str]) -> re.Pattern[str]:
    """*shape* as the upload scan searches it, a leading `\\b` made `_DASH_GUARD`;
    masking keeps the policy's `\\b`, so a key after a `-` is still masked."""
    if shape.pattern.startswith(r"\b"):
        return re.compile(_DASH_GUARD + shape.pattern[2:], shape.flags)
    return shape


_UPLOAD_SHAPES = (
    tuple(
        shape if name in _SPACED_SHAPES else _scan_shape(shape)
        for name, shape in SHAPES
        if name not in _QUADRATIC_SHAPES and isinstance(shape, re.Pattern)
    )
    + _EXTRA_SHAPES
)


#: Package-manager configs: committed for settings, refused only when they carry auth.
#: Only these files are read for `password` lines; elsewhere such a line is task data.
_CONFIG_NAMES = re.compile(r"(^|[/!])\.(npmrc|pypirc)$")
#: A bare dotenv key: any run python-dotenv reads as one (no space, `=` or `#`).
_DOTENV_KEY = re.compile(r"[^\s=#'\"]+")
#: Values a template uses to say "put yours here"; anything else is a credential.
_DUMMY_VALUE = re.compile(
    r"(?:x+|\*+|\.{3}|changeme|change[-_]me|placeholder|dummy|example|todo|"
    r"your[-_][a-z0-9_-]*|<[^<>]*>)",
    re.IGNORECASE,
)
_CONFIG_AUTH = re.compile(
    rb"^[ \t]*(?:(?:\S*:)?_(?:authToken|auth|password)[ \t]*=|password[ \t]*[=:])(.*)$",
    # .pypirc option names are case-insensitive (RawConfigParser lowercases them).
    re.MULTILINE | re.IGNORECASE,
)


#: How a file names a secret it does not hold: `${NAME}`, or `${NAME:-}` with an empty
#: default; a nonempty default is a literal, used whenever NAME is unset.
_PLACEHOLDER = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(:-)?\}")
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
_MAX_INSPECT_SECONDS = 120
#: Charged before each archive is opened, so empty ones still spend the budget.
_ARCHIVE_OPEN_BYTES = 64 * 1024
#: Findings listed in full; the rest are counted in `FindingList.omitted`.
_MAX_FINDINGS = 1000
_MAX_FINDING_BYTES = 1024 * 1024
#: A task.toml read for literal secrets: its size, and the dots on one line and the
#: bracket depth (an over-count, strings included) past which it is not parsed.
MAX_TASK_TOML_BYTES = 256 * 1024
_MAX_TOML_DEPTH = 64
#: `allow` globs one push may pass, and the length of each; real ones name a path.
MAX_ALLOW_GLOBS = 64
MAX_ALLOW_GLOB_CHARS = 512
#: Matching work one push may spend on its globs: path length times glob length, a
#: bound on the compiled pattern's steps (fnmatch's patterns do not backtrack).
_MAX_ALLOW_WORK = 1_000_000_000
#: Zip member compressions read here; zipfile decodes lzma and bzip2 without an output
#: bound, so members in them are refused.
_ZIP_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
#: A zip's central directory, read whole by ZipFile; 100,000 records with long names.
_MAX_ZIP_DIRECTORY_BYTES = 64 * 1024 * 1024
#: liblzma's memory for one .tar.xz: enough for xz -9's 64 MiB dictionary.
_XZ_MEMLIMIT = 80 * 1024 * 1024
_XZ_MAGIC = b"\xfd7zXZ\x00"
#: Handles onto an archive's members, whose backward seeks re-read that archive.
_MEMBER_HANDLES = (tarfile.ExFileObject, zipfile.ZipExtFile)


def key_prefix(key: str) -> str:
    """The prefix a platform key was issued under: `<prefix><12 hex>.<secret>`."""
    match = re.match(r"(.+?)[0-9a-f]{12}\.", key)
    return match.group(1) if match else DEFAULT_KEY_PREFIX


def platform_key(prefix: str) -> re.Pattern[str]:
    """This deployment's own API key shape, under its configured prefix."""
    return re.compile(
        rf"{_DASH_GUARD}{re.escape(prefix)}[0-9a-f]{{12}}\.[A-Za-z0-9_-]{{20,}}"
    )


#: A JWT after its `eyJ`: the rest of its first segment, then two more.
_JWT_REST = re.compile(r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8}")
_JWT_SEGMENT = re.compile(r"[A-Za-z0-9_-]*")


def _has_jwt(text: str, begin: int = 0) -> bool:
    """The registry's JWT shape (`\\beyJ...`) at or after *begin*, in linear time: once
    an `eyJ` at a word boundary fails, every later one in its segment fails too."""
    start = text.find("eyJ", begin)
    while start != -1:
        if start and _word(text[start - 1]):
            start = text.find("eyJ", start + 1)
            continue
        if _JWT_REST.match(text, start + 3):
            return True
        segment = _JWT_SEGMENT.match(text, start + 3)
        start = text.find("eyJ", segment.end() if segment else start + 3)
    return False


def _word(char: str) -> bool:
    """Whether *char* is a word character as the shapes' ASCII `\\b` reads one."""
    return char.isascii() and (char.isalnum() or char == "_")


def _top_level_bar(source: str) -> bool:
    """Whether regex *source* has a `|` outside every group and character class."""
    depth, at = 0, 0
    while at < len(source):
        char = source[at]
        if char == "\\":
            at += 1
        elif char == "[":
            # A `]` first in a class, after any `^`, is a literal, not its end.
            at += 1
            at += source.startswith("^", at)
            at += source.startswith("]", at)
            while at < len(source) and source[at] != "]":
                at += 2 if source[at] == "\\" else 1
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "|" and depth == 0:
            return True
        at += 1
    return False


@dataclass(frozen=True)
class _Searcher:
    """A shape searched from its literal: *pattern* is *shape* less a leading `\\b`
    (guard `word`) or `_DASH_GUARD` (`dash`), which is checked at each hit instead."""

    shape: re.Pattern[str]
    pattern: re.Pattern[str]
    guard: str | None

    def found(self, text: str, begin: int = 0) -> bool:
        """Whether *shape* matches *text* at or after *begin*, in linear time."""
        if self.guard is None:
            return self.pattern.search(text, begin) is not None
        spent = 0
        match = self.pattern.search(text, begin)
        while match is not None:
            at = match.start()
            if self._holds(text, at):
                return True
            # Near-misses glued to a word rescan their run from the next start; once
            # rescans pass the text's length, the shape as written finishes linearly.
            spent += match.end() - at
            if spent > len(text):
                return self.shape.search(text, at + 1) is not None
            match = self.pattern.search(text, at + 1)
        return False

    def _holds(self, text: str, at: int) -> bool:
        """Whether the removed guard holds for a match starting at *at*."""
        before = text[at - 1] if at else ""
        if self.guard == "word":
            return _word(before) != _word(text[at : at + 1])
        return not before or not (
            before.isascii() and (before.isalnum() or before in "_-")
        )


def _searcher(shape: re.Pattern[str]) -> _Searcher:
    """*shape* as a `_Searcher`; a guard that binds one alternative only, as in
    `\\bfoo|bar`, stays in the regex."""
    for guard, prefix in (("word", r"\b"), ("dash", _DASH_GUARD)):
        rest = shape.pattern[len(prefix) :]
        if shape.pattern.startswith(prefix) and not _top_level_bar(rest):
            return _Searcher(shape, re.compile(rest, shape.flags), guard)
    return _Searcher(shape, shape, None)


#: Python's regex engine skips ahead to a literal only when a pattern opens with one,
#: so a leading guard made it try every position (18.6 s against 4.1 s on 607 MB).
_UPLOAD_SEARCHERS = tuple(_searcher(shape) for shape in _UPLOAD_SHAPES)


def _shape_in(text: str, searchers: Sequence[_Searcher], begin: int = 0) -> bool:
    """Whether any of *searchers*' shapes matches *text* at or after *begin*."""
    return any(searcher.found(text, begin) for searcher in searchers)


def _leaks(
    name: str,
    data: bytes,
    platform: re.Pattern[str],
    begin: int = 0,
) -> bool:
    """Check raw shapes from *begin* and package auth in this window."""
    text = data.decode("latin-1")
    return bool(
        _shape_in(text, (*_UPLOAD_SEARCHERS, _searcher(platform)), begin)
        or _has_jwt(text, begin)
        or (_CONFIG_NAMES.search(name) and _config_auth(name, data))
    )


def name_matters(path: str) -> bool:
    """Whether a file's verdict turns on its name as well as its bytes: package configs
    and dotenv templates are read by rules of their own."""
    configs = path.endswith((".npmrc", ".pypirc")) and _CONFIG_NAMES.search(path)
    return bool(configs) or _template_name(path)


#: This module's code, one of the things a byte verdict depends on.
_SOURCE = Path(__file__).read_bytes()


def scan_rules(platform: re.Pattern[str]) -> str:
    """A digest of the rules a byte verdict was reached under: this module's code and
    every compiled shape, *platform* included, wherever their patterns came from."""
    shapes = [(shape.pattern, shape.flags) for shape in (*_UPLOAD_SHAPES, platform)]
    return hashlib.sha256(_SOURCE + repr(shapes).encode()).hexdigest()


def _unquoted(value: str) -> str:
    """*value* less one pair of matching outer quotes, as npm and dotenv read it."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _config_auth(name: str, data: bytes) -> bool:
    """Whether a package config sets auth to anything but nothing or an environment
    placeholder, the form npm documents for a committed `.npmrc`."""
    if name.endswith(".pypirc"):
        values = [
            _unquoted(raw.strip().decode("latin-1"))
            for raw in _pypirc_auth_values(data)
        ]
    else:
        values = [
            _npmrc_value(match[1].decode("latin-1"))
            for match in _CONFIG_AUTH.finditer(data)
        ]
    return any(value and not _PLACEHOLDER.fullmatch(value) for value in values)


def _npmrc_value(raw: str) -> str:
    """An `.npmrc` value as npm's ini parser reads it: one pair of outer quotes dropped,
    else cut at the first unescaped `#` or `;` with backslash escapes resolved."""
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    value, escaped = [], False
    for char in raw:
        if escaped:
            value.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char in "#;":
            break
        else:
            value.append(char)
    return "".join(value).strip()


def _pypirc_auth_values(data: bytes) -> list[bytes]:
    """Each `.pypirc` auth value with its continuation lines joined, as ConfigParser
    reads it: a line indented deeper than its option continues it, in one pass."""
    values: list[bytes] = []
    value: list[bytes] | None = None  # the auth value being read, if any
    indent = -1  # the current option's indent; -1 before any option
    for line in data.splitlines():
        stripped = line.strip()
        if not stripped or stripped[:1] in (b"#", b";"):
            continue
        depth = len(line) - len(line.lstrip())
        if indent >= 0 and depth > indent:
            if value is not None:
                value.append(stripped)
            continue
        if value is not None:
            values.append(b"\n".join(value))
        match = _CONFIG_AUTH.match(line)
        value = [match[1].strip()] if match else None
        indent = -1 if stripped.startswith(b"[") else depth
    if value is not None:
        values.append(b"\n".join(value))
    return values


def _dotenv_assignment(line: str) -> tuple[str, str] | None:
    """Split a dotenv assignment after its bare or quoted key and equals sign."""
    rest = line.lstrip()
    if rest.startswith(("export ", "export\t")):
        rest = rest[7:].lstrip()
    if rest[:1] in ("'", '"'):
        end = rest.find(rest[0], 1)
        if end < 1:
            return None
        key, rest = rest[1:end], rest[end + 1 :]
    elif match := _DOTENV_KEY.match(rest):
        key, rest = match[0], rest[match.end() :]
    else:
        return None
    rest = rest.lstrip(" \t")
    return (key, rest[1:]) if rest.startswith("=") else None


def _literal(value: str) -> bool:
    """Empty values, environment references and dummy values can ship."""
    return bool(
        value
        and not _PLACEHOLDER.fullmatch(value)
        and not _DUMMY_VALUE.fullmatch(value)
    )


def _short_value(value: str) -> str | None:
    """Keep the ends of a long dummy or variable prefix. None means already literal."""
    if len(value) < _OVERLAP:
        return value
    # Only the repeating middle can grow this long. Preserve the opening marker
    # and any partial closing marker, including an empty default.
    if (
        _DUMMY_VALUE.fullmatch(value)
        or _DUMMY_VALUE.fullmatch(value + ">")
        or any(_PLACEHOLDER.fullmatch(value + end) for end in ("", "}", "-}"))
    ):
        return value[: len("your-")] + value[-len(":-}") :]
    return None


@dataclass(repr=False)
class _TemplateScan:
    """Carry one incomplete dotenv binding independently of the raw scan window."""

    pending: str | None = ""  # None skips the rest of this line.
    in_value: bool = False

    def feed(self, data: bytes) -> bool:
        """Judge complete lines and remember the last fragment for the next window."""
        for part in data.decode("latin-1").splitlines(keepends=True):
            line = part.rstrip("\n\r\v\f\x1c\x1d\x1e\x85")
            complete = len(line) < len(part)
            if self._line(line, complete):
                return True
            if complete:
                self.pending, self.in_value = "", False
        return False

    def close(self) -> bool:
        """Finish an unterminated line even when the file ended at a window boundary."""
        return self._line("", True)

    def _line(self, part: str, complete: bool) -> bool:
        """Keep short fragments verbatim and reduce long lines to a sensitive value."""
        if self.pending is None:
            return False
        line = self.pending + part
        if not complete and len(line) <= _OVERLAP:
            self.pending = line
            return False
        self.pending = None
        if not self.in_value:
            assignment = _dotenv_assignment(line)
            if assignment is None:
                if not complete:
                    self.pending = _partial_key(line)
                return False
            key, line = assignment
            if not is_sensitive_key(key):
                return False
            self.in_value = True
        raw = line.lstrip(" \t")
        quote = raw[:1] if raw[:1] in ("'", '"') else ""
        if quote:
            end = raw.find(quote, 1)
            if end > 0:
                return _literal(raw[1:end])
            if complete:
                return True
            value = raw[1:]
        else:
            end = raw.find("#")
            while end > 0 and raw[end - 1] not in " \t":
                end = raw.find("#", end + 1)
            if complete or end >= 0:
                return _literal((raw if end < 0 else raw[:end]).strip())
            value = raw.strip()
        short = _short_value(value)
        if short is None:
            return True
        # Whitespace before a later # starts a comment. Inside quotes it is data.
        space = raw[-1:] if not quote and raw[-1:].isspace() else ""
        self.pending = quote + short + space
        return False


def _partial_key(line: str) -> str | None:
    """Discard comments and compact padding while waiting for the equals sign."""
    key = line.lstrip()
    exported = key.startswith(("export ", "export\t"))
    if exported:
        key = key[7:].lstrip()
    if key.startswith("#"):
        return None
    if key.endswith((" ", "\t")):
        key = key.rstrip(" \t") + " "
    if exported:
        key = "export " + key
    if len(key) <= _OVERLAP:
        return key
    # Keep opening quotes and the suffix used by is_sensitive_key. Runs of
    # punctuation inside a name normalize to one separator.
    key = re.sub(r"""[^A-Za-z0-9\\\s#'"=]+""", "_", key)
    half = _OVERLAP // 2
    return key if len(key) <= _OVERLAP else key[:half] + key[-half:]


_SCAN_BYTES = 4 * 1024 * 1024
#: Carried between chunks so a token split across a boundary is still seen whole.
#: A longer run needs no more: every shape matches on its first 64 bytes, except a
#: JWT, which needs its segments, and those stay far under 64 KiB (servers cap
#: headers near 8 KiB). The check is for keys left in by mistake, not hidden ones.
_OVERLAP = 64 * 1024


class LeakScan:
    """Check one file in chunks of any size. Call close to judge the last binding."""

    def __init__(self, name: str, platform: re.Pattern[str]) -> None:
        """Check the file called *name* against the shapes and *platform*'s keys."""
        self._name = name
        self._platform = platform
        self._tail = b""
        self._pending: list[bytes] = []
        self._pending_bytes = 0
        self._template = _TemplateScan() if _template_name(name) else None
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
        if self._template and not self.found:
            self.found = self._template.close()
        return self.found

    def _check(self) -> None:
        """Scan raw shapes with their left neighbour and feed fresh bytes to dotenv."""
        fresh = b"".join(self._pending)
        window = self._tail + fresh
        self.found = _leaks(self._name, window, self._platform, 1 if self._tail else 0)
        if self._template and not self.found:
            self.found = self._template.feed(fresh)
        self._tail = window[-(_OVERLAP + 1) :]
        self._pending, self._pending_bytes = [], 0


class OverBudget(Exception):
    """An archive's contents passed the inspection budget; the reason names which."""


@dataclass
class InspectionBudget:
    """Decompressed bytes, members and seconds archives may spend being inspected: one
    shipped archive on the author's machine, one whole upload on the server."""

    bytes_left: int = _MAX_INSPECT_BYTES
    members_left: int = _MAX_INSPECT_MEMBERS
    deadline: float = field(
        default_factory=lambda: time.monotonic() + _MAX_INSPECT_SECONDS
    )

    def spend(self, size: int = 0, members: int = 0) -> None:
        """Charge *size* bytes and *members* members, or raise `OverBudget`."""
        self.bytes_left -= size
        self.members_left -= members
        if self.bytes_left < 0:
            raise OverBudget("archive expands past the inspection limit")
        if self.members_left < 0:
            raise OverBudget("archive has too many members to inspect")
        if time.monotonic() > self.deadline:
            raise OverBudget(
                f"archive took longer than {_MAX_INSPECT_SECONDS} s to inspect"
            )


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


class FindingList(list[str]):
    """Findings listed up to the caps, and how many past them were left out."""

    def __init__(self) -> None:
        """An empty list with nothing left out."""
        super().__init__()
        self.omitted = 0


class Findings(FindingList):
    """The refused findings, with those an `--allow` glob names kept apart in `allowed`,
    so the caps never turn an allowed finding into a refused one."""

    def __init__(self, allow: Sequence[str] = ()) -> None:
        """Findings an upload's *allow* globs sort into `allowed`."""
        super().__init__()
        self.matches = allow_matcher(list(allow))
        self.allowed = FindingList()


def refusal_summary(findings: FindingList) -> str:
    """The first ten findings, and how many more were found."""
    more = max(len(findings) - 10, 0) + findings.omitted
    return "; ".join(findings[:10]) + (f"; and {more} more" if more else "")


def add_finding(out: list[str], path: str, reason: str) -> None:
    """Add "*path*: *reason*" to *out* (its `allowed` list if a glob names *path*) while
    under `_MAX_FINDINGS` and `_MAX_FINDING_BYTES`; past either, it is counted only."""
    finding = f"{path}: {reason}"
    if isinstance(out, Findings) and out.matches(path):
        out = out.allowed
    if len(out) >= _MAX_FINDINGS or (
        out and sum(map(len, out)) + len(finding) > _MAX_FINDING_BYTES
    ):
        if isinstance(out, FindingList):
            out.omitted += 1
        return
    out.append(finding)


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
        add_finding(out, where, "credential file name")
        if budget is not None:
            budget.spend(size=size)  # the archive still decompresses what is skipped
        return
    archive = where.lower().endswith(ARCHIVE_SUFFIXES)
    charge = budget
    if archive and isinstance(handle, _MEMBER_HANDLES):
        # A member's seeks re-decompress the archive around it, so copy it once, in
        # memory (the control plane writes no temp files), charged as it is copied.
        if size > (_MAX_INSPECT_BYTES if depth == 0 else _MAX_NESTED_COPY_BYTES):
            add_finding(out, where, "archive too large to inspect")
            if budget is not None:
                budget.spend(size=size)
            return
        copy = io.BytesIO()
        for chunk in _chunks(handle, budget):
            copy.write(chunk)
        handle, charge = copy, None
        handle.seek(0)
    if _stream_leaks(where, handle, platform, charge):
        add_finding(out, where, "looks like a credential")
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
        add_finding(out, where, "archive too large to inspect")
        return
    # Each shipped archive gets its own budget, shared by everything inside it.
    own = budget is None
    if budget is None:
        budget = InspectionBudget(_MAX_INSPECT_BYTES, _MAX_INSPECT_MEMBERS)
    try:
        budget.spend(size=_ARCHIVE_OPEN_BYTES)
        inner = (
            handle if handle.seekable() else io.BytesIO(b"".join(_chunks(handle, None)))
        )
        _scan_archive(inner, where, depth + 1, platform, out, budget)
    except OverBudget as exc:
        if not own:
            raise
        add_finding(out, where, str(exc))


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
        add_finding(out, rel, "archive nested too deep to inspect")
        return
    try:
        if rel.lower().endswith(".zip"):
            # ZipFile reads and builds the whole central directory at once, so its
            # bytes are charged and its records counted first, whatever it claims.
            if _zip_records(handle, budget) > budget.members_left:
                raise OverBudget("archive has too many members to inspect")
            with zipfile.ZipFile(handle) as archive:
                # In file order, so each member's read moves forward through the file.
                infos = sorted(archive.infolist(), key=lambda info: info.header_offset)
                for info in infos:
                    budget.spend(members=1)
                    if info.compress_type not in _ZIP_METHODS:
                        add_finding(
                            out,
                            f"{rel}!{info.filename}",
                            f"compression method {info.compress_type} is not inspected",
                        )
                    elif not info.is_dir():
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
            with _open_tar(handle, budget) as archive:
                for member in archive:
                    budget.spend(members=1)
                    entry = archive.extractfile(member) if member.isfile() else None
                    if _undecodable(member.name):
                        # tarfile keeps such bytes as surrogates; no JSON can hold them.
                        raw = member.name.encode("utf-8", "surrogateescape")
                        shown = raw.decode("utf-8", "backslashreplace")
                        add_finding(out, f"{rel}!{shown}", "member name is not UTF-8")
                        budget.spend(size=member.size)
                    elif entry is None:
                        # A link reads as its target, so a credential name is its own.
                        if not member.isdir() and secret_name(member.name):
                            add_finding(
                                out, f"{rel}!{member.name}", "credential file name"
                            )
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
        lzma.LZMAError,  # past `_XZ_MEMLIMIT`, or a corrupt xz stream
    ) as exc:
        add_finding(out, rel, f"unreadable archive ({exc})")


def _open_tar(handle: Any, budget: InspectionBudget) -> tarfile.TarFile:
    """The tar on *handle*, its extended headers charged to *budget*; an xz one is
    decoded in order under `_XZ_MEMLIMIT`, as tarfile's own xz reader sets none."""

    class _Charged(BoundedTarInfo):
        """Headers charged to this scan's budget."""

        @classmethod
        def charge(cls, cost: int) -> None:
            """Spend *cost* bytes of the scan's budget."""
            budget.spend(size=cost)

    head = handle.read(len(_XZ_MAGIC))
    handle.seek(0)
    if head == _XZ_MAGIC:
        stream = io.BufferedReader(_XzReader(handle))
        return tarfile.open(fileobj=stream, mode="r|", tarinfo=_Charged)
    # By magic, never tarfile's guess, whose lzma reader takes any dictionary size.
    if head[:2] == b"\x1f\x8b":
        # gzip members are not metered one by one: only `se push` opens nested
        # archives, on the author's own files, so a slow one costs only the author.
        return tarfile.open(fileobj=handle, mode="r:gz", tarinfo=_Charged)
    if head[:3] == b"BZh":
        try:
            return tarfile.open(fileobj=handle, mode="r:bz2", tarinfo=_Charged)
        except tarfile.ReadError:
            handle.seek(0)  # a plain tar whose first name starts "BZh"
    return tarfile.open(fileobj=handle, mode="r:", tarinfo=_Charged)


class _XzReader(io.RawIOBase):
    """One xz stream's decoded bytes, with liblzma held to `_XZ_MEMLIMIT`; it runs only
    in `se push`, on the author's own files, so its time is the author's alone."""

    def __init__(self, raw: Any) -> None:
        """Decode *raw* from its start."""
        super().__init__()
        self._raw = raw
        self._decoder = lzma.LZMADecompressor(memlimit=_XZ_MEMLIMIT)

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def readinto(self, target: Any) -> int:
        """Fill *target* with the next decoded bytes, stream after concatenated stream
        as xz does; 0 at the end of the last."""
        while True:
            data = b""
            if self._decoder.eof:
                data = self._next_stream()
                if not data:
                    return 0
            elif self._decoder.needs_input:
                data = self._raw.read(_SCAN_BYTES)
                if not data:
                    raise EOFError("xz stream ended before its end marker")
            out = self._decoder.decompress(data, max_length=len(target))
            if out:
                target[: len(out)] = out
                return len(out)

    def _next_stream(self) -> bytes:
        """The next stream's first bytes past any null padding, with a fresh decoder
        under the same limit; empty at the end of the input."""
        data = self._decoder.unused_data.lstrip(b"\0")
        while not data:
            more = self._raw.read(_SCAN_BYTES)
            if not more:
                return b""
            data = more.lstrip(b"\0")
        self._decoder = lzma.LZMADecompressor(memlimit=_XZ_MEMLIMIT)
        return data


def _zip_records(handle: Any, budget: InspectionBudget) -> int:
    """How many records the zip's central directory holds, walked as ZipFile walks it
    after its bytes are charged, stopping past the budget's members; 0 with no end."""
    z: Any = zipfile  # its end-record helpers are private but stable since 2.x
    end = z._EndRecData(handle)
    if end is None:
        return 0
    size = end[z._ECD_SIZE]
    if size > _MAX_ZIP_DIRECTORY_BYTES:
        raise OverBudget("zip directory too large to inspect")
    budget.spend(size=size)
    # Pythons differ on where a ZIP64 end's location points (its classic or its ZIP64
    # record), so the directory starts at whichever candidate holds a record.
    starts = [end[z._ECD_LOCATION] - size]
    if end[z._ECD_SIGNATURE] == z.stringEndArchive64:
        starts.append(starts[0] - z.sizeEndCentDir64 - z.sizeEndCentDir64Locator)
    for start in starts:
        handle.seek(max(start, 0))
        if handle.read(4) == z.stringCentralDir or not size:
            break
    handle.seek(max(start, 0))
    limit = budget.members_left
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


def task_toml_refusal(size: int, data: bytes | None = None) -> str | None:
    """Why a root task.toml is refused outright, past any `allow`, so it never reaches a
    parse: its *size*, checked before reading, then its *data*'s nesting."""
    if size > MAX_TASK_TOML_BYTES:
        return f"task.toml is past {MAX_TASK_TOML_BYTES} bytes"
    if data is not None and _toml_too_deep(data):
        return f"task.toml nests past {_MAX_TOML_DEPTH} levels"
    return None


def _toml_too_deep(data: bytes) -> bool:
    """Whether a key or table header in *data* has more than `_MAX_TOML_DEPTH` dots, or
    arrays and inline tables nest deeper; strings, comments and values never count."""
    open_ = bytearray()  # "[" or "{" for each open array or inline table
    dots, in_key, line_start, header = 0, True, True, False
    at, end = 0, len(data)
    while at < end:
        byte = data[at]
        if byte in b"\"'":
            at = _toml_string_end(data, at)
            line_start = False
            continue
        if byte == ord("#"):
            at = data.find(b"\n", at)
            at = end if at < 0 else at
            continue
        if byte == ord("\n"):
            if not open_ or open_[-1] == ord("{"):
                dots, in_key = 0, True
            line_start = True
        elif byte in b" \t\r":
            pass
        elif byte == ord("[") and line_start and not open_:
            dots, in_key, header = 0, True, True
            at += 2 if data.startswith(b"[[", at) else 1
            line_start = False
            continue
        elif byte == ord("]") and header and not open_:
            in_key = header = False
        elif byte in b"[{":
            open_.append(byte)
            if len(open_) > _MAX_TOML_DEPTH:
                return True
            if byte == ord("{"):
                dots, in_key = 0, True
            else:
                in_key = False
        elif byte in b"]}":
            if open_:
                open_.pop()
            in_key = False
        elif byte == ord(",") and open_ and open_[-1] == ord("{"):
            dots, in_key = 0, True
        elif byte == ord("=") and not header:
            in_key = False
        elif byte == ord(".") and in_key:
            dots += 1
            if dots > _MAX_TOML_DEPTH:
                return True
        if byte not in b" \t\r\n":
            line_start = False
        at += 1
    return False


def _toml_string_end(data: bytes, at: int) -> int:
    """Where the TOML string opening at *at* ends: basic or literal, single-line or
    multiline (closed by up to two more quotes); the data's end if it never does."""
    quote = data[at : at + 1]
    triple = quote * 3
    escapes = quote == b'"'
    if data.startswith(triple, at):
        at += 3
        while at < len(data):
            if escapes and data[at] == ord("\\"):
                at += 2
            elif data.startswith(triple, at):
                at += 3
                for _ in range(2):
                    if data.startswith(quote, at):
                        at += 1
                return at
            else:
                at += 1
        return len(data)
    at += 1
    while at < len(data) and data[at] != ord("\n"):
        if escapes and data[at] == ord("\\"):
            at += 2
        elif data[at] == quote[0]:
            return at + 1
        else:
            at += 1
    return at


def _undecodable(name: str) -> bool:
    """Whether a tar member's *name* held bytes that are not UTF-8."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def allow_limits_refusal(patterns: Sequence[str]) -> str | None:
    """Why *patterns* pass the `allow` limits the server holds a push to, or None."""
    if len(patterns) > MAX_ALLOW_GLOBS or any(
        len(pattern) > MAX_ALLOW_GLOB_CHARS for pattern in patterns
    ):
        return (
            f"pass at most {MAX_ALLOW_GLOBS} allow globs of at most "
            f"{MAX_ALLOW_GLOB_CHARS} characters each"
        )
    return None


class AllowWorkSpent(Exception):
    """Matching the `allow` globs against the findings passed `_MAX_ALLOW_WORK`."""


def allow_matcher(patterns: list[str]) -> Callable[[str], bool]:
    """Whether a finding's path matches a glob the author passed to `--allow`, compiled
    once; `X!*` (everything in archive X) also allows archive X itself."""
    if not patterns:
        return lambda _path: False
    archives = [pattern[:-2] for pattern in patterns if pattern.endswith("!*")]
    every = [*patterns, *archives]
    joined = re.compile("|".join(fnmatch.translate(pattern) for pattern in every))
    width = sum(map(len, every))
    left = _MAX_ALLOW_WORK

    def matches(path: str) -> bool:
        """Match *path*, charging its work; past the budget the push is refused."""
        nonlocal left
        left -= len(path) * width
        if left < 0:
            raise AllowWorkSpent(
                "the allow globs take too long to match against these findings; "
                "pass fewer or shorter globs"
            )
        return joined.match(path) is not None

    return matches


def toml_secrets(data: bytes, out: list[str]) -> str | None:
    """Literal values under the platform's sensitive key names in a task.toml, added to
    *out*; returns why it is refused unread (too big, too deep, or unparseable)."""
    if refusal := task_toml_refusal(len(data), data):
        return refusal
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError:
        return "task.toml is not UTF-8, so its keys cannot be checked for credentials"
    # TOMLDecodeError is a ValueError, as is the integer-digits limit tomllib can hit.
    except ValueError as exc:
        return f"task.toml is not valid TOML ({exc}), so its keys cannot be checked"

    def walk(node: Any, path: str) -> None:
        """Visit every string value, naming it by its dotted key path."""
        if isinstance(node, dict):
            for key, value in node.items():
                where = f"{path}.{key}" if path else str(key)
                if not is_sensitive_key(str(key)):
                    walk(value, where)
                elif not isinstance(value, str):
                    # A list or table here could hide a credential in any element.
                    add_finding(out, "task.toml", f"{where} holds a non-string value")
                elif value and not _PLACEHOLDER.fullmatch(value):
                    add_finding(out, "task.toml", f"{where} holds a literal secret")
        elif isinstance(node, list):
            for item in node:
                walk(item, path)

    walk(document, "")
    return None
