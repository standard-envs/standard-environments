"""Parse JavaScript and Astro batches into explicit offset-preserving lexical facts."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple

from scripts.polling_guard.common import JAVASCRIPT_LITERAL_KEYS

Mode = Literal["js", "jsx", "ts", "tsx", "astro"]
_MODES = {"js", "jsx", "ts", "tsx", "astro"}
_MAX_REQUEST_BYTES = 16 * 1024 * 1024
_WORKER = Path(__file__).parent / "parser" / "src" / "worker.mjs"
_ROOT = Path(__file__).resolve().parents[2]


class ParserError(RuntimeError):
    """Report missing runtime, malformed input or a parser protocol failure."""


@dataclass(frozen=True, slots=True)
class SourceDocument:
    """Name source text and explicitly choose the syntax used to parse it."""

    path: str
    source: str
    mode: Mode


class Definition(NamedTuple):
    """Describe one lexical definition in original Python offsets."""

    kind: str
    start: int | None
    end: int | None


class Binding(NamedTuple):
    """Name the definitions associated with one lexical binding."""

    name: str
    definitions: tuple[Definition, ...]
    is_value: bool


class Scope(NamedTuple):
    """Describe a lexical scope and its bindings in one execution context."""

    start: int
    end: int
    depth: int
    bindings: tuple[Binding, ...]
    context: str


class Reference(NamedTuple):
    """Describe a name reference and its resolved definitions, when known."""

    name: str
    start: int
    end: int
    definitions: tuple[Definition, ...] | None
    context: str


class JavaScriptOwner(NamedTuple):
    """Describe an owner span using half-open original-source offsets."""

    start: int
    end: int
    symbol: str
    names: tuple[str, ...]
    binding: tuple[int, int] | None
    context: str
    self_binding: tuple[int, int] | None = None


class ManualSpan(NamedTuple):
    """Name a source range that needs manual interpretation."""

    start: int
    end: int
    reason: str


class ExecutableFragment(NamedTuple):
    """Describe a server or client fragment in original-source offsets."""

    start: int
    end: int
    context: str


@dataclass(frozen=True, slots=True)
class LexicalAnalysis:
    """Keep the original source with its masks, owners and lexical bindings."""

    document: SourceDocument
    full_code: str
    comments_masked: str
    template_masked: str
    types_masked: str
    executable: str
    owners: tuple[JavaScriptOwner, ...]
    scopes: tuple[Scope, ...]
    references: tuple[Reference, ...]
    fragments: tuple[ExecutableFragment, ...]
    manual: tuple[ManualSpan, ...]

    def is_shadowed(self, owner: JavaScriptOwner, name: str, offset: int) -> bool:
        """Check whether the innermost binding differs from this owner's name."""
        if not owner.start <= offset < owner.end:
            raise ValueError("The lookup offset is outside the owner")
        candidates = sorted(
            (
                scope
                for scope in self.scopes
                if scope.context == owner.context and scope.start <= offset < scope.end
            ),
            key=lambda scope: scope.depth,
            reverse=True,
        )
        for scope in candidates:
            for binding in scope.bindings:
                if binding.name != name or not binding.is_value:
                    continue
                return not any(
                    (definition.start, definition.end)
                    in (owner.binding, owner.self_binding)
                    for definition in binding.definitions
                )
        return False


def _map_offsets(source: str, encoding: Literal["utf16", "utf8"]) -> dict[int, int]:
    """Map parser UTF-16 or diagnostic UTF-8 boundaries to Python offsets."""
    positions = {0: 0}
    units = 0
    for offset, char in enumerate(source, 1):
        units += (
            (2 if ord(char) > 0xFFFF else 1)
            if encoding == "utf16"
            else len(char.encode("utf-8"))
        )
        positions[units] = offset
    return positions


def _position(offset: Any, positions: dict[int, int]) -> int:
    """Reject non-boundary and malformed parser offsets rather than guessing."""
    if not isinstance(offset, int) or offset not in positions:
        raise ParserError(f"Parser returned an invalid source offset: {offset!r}")
    return positions[offset]


def _range(item: dict[str, Any], positions: dict[int, int]) -> tuple[int, int]:
    """Convert one half-open parser range and reject reversed boundaries."""
    start = _position(item["start"], positions)
    end = _position(item["end"], positions)
    if start > end:
        raise ParserError("Parser returned a reversed source range")
    return start, end


def _blank(source: str, ranges: Sequence[tuple[int, int]]) -> str:
    """Blank ranges while retaining source length and both line-ending characters."""
    chars = list(source)
    for start, end in ranges:
        for offset in range(start, end):
            if chars[offset] not in "\r\n":
                chars[offset] = " "
    return "".join(chars)


def _definitions(items: Any, positions: dict[int, int]) -> tuple[Definition, ...]:
    """Convert lexical definition ranges to immutable Python offsets."""
    result = []
    for item in items:
        span = item.get("range")
        start, end = (
            (None, None)
            if span is None
            else (_position(span[0], positions), _position(span[1], positions))
        )
        result.append(Definition(item["type"], start, end))
    return tuple(result)


def _result(document: SourceDocument, item: dict[str, Any]) -> LexicalAnalysis:
    """Convert one worker result without discarding manual or diagnostic status."""
    source = document.source
    if "error" in item:
        error = item["error"]
        diagnostics = error.get("diagnostics", [])
        utf8 = _map_offsets(source, "utf8") if diagnostics else {}
        details = []
        for diagnostic in diagnostics:
            for label in diagnostic.get("labels", []):
                start = _position(label["start"], utf8)
                end = _position(label["end"], utf8)
                details.append(f"{diagnostic['text']} at {start}:{end}")
        suffix = "; " + "; ".join(details) if details else ""
        raise ParserError(
            f"{document.path}: {error.get('message', 'parse failed')}{suffix}"
        )

    utf16 = _map_offsets(source, "utf16")
    spans = [(span["kind"], *_range(span, utf16)) for span in item["spans"]]
    code_mask = [(start, end) for _, start, end in spans]
    comment_mask = [(start, end) for kind, start, end in spans if kind == "comment"]
    template_mask = [(start, end) for kind, start, end in spans if kind == "template"]
    type_mask = [(start, end) for kind, start, end in spans if kind == "type"]
    fragments = tuple(
        ExecutableFragment(*_range(fragment, utf16), fragment["context"])
        for fragment in item["fragments"]
    )
    if document.mode == "astro":
        executable_chars = [char if char in "\r\n" else " " for char in source]
        for start, end, _ in fragments:
            executable_chars[start:end] = source[start:end]
        executable = "".join(executable_chars)
    else:
        executable = source
    owners = []
    for owner in item["owners"]:
        start, end = _range(owner, utf16)
        binding = owner.get("binding")
        converted = (
            None
            if binding is None
            else (_position(binding[0], utf16), _position(binding[1], utf16))
        )
        self_binding = owner.get("selfBinding")
        converted_self = (
            None
            if self_binding is None
            else (_position(self_binding[0], utf16), _position(self_binding[1], utf16))
        )
        owners.append(
            JavaScriptOwner(
                start,
                end,
                owner["symbol"],
                tuple(owner["names"]),
                converted,
                owner["context"],
                converted_self,
            )
        )
    scopes = []
    for scope in item["scopes"]:
        start, end = _range(scope, utf16)
        bindings = tuple(
            Binding(
                binding["name"],
                _definitions(binding["definitions"], utf16),
                binding["isValue"],
            )
            for binding in scope["bindings"]
        )
        scopes.append(Scope(start, end, scope["depth"], bindings, scope["context"]))
    references = []
    for ref in item["references"]:
        start, end = _range(ref, utf16)
        definitions = ref["definitions"]
        references.append(
            Reference(
                ref["name"],
                start,
                end,
                None if definitions is None else _definitions(definitions, utf16),
                ref["context"],
            )
        )
    manual = tuple(
        ManualSpan(*_range(span, utf16), span["reason"]) for span in item["manual"]
    )
    return LexicalAnalysis(
        document,
        _blank(executable, code_mask),
        _blank(executable, comment_mask),
        _blank(source, template_mask),
        _blank(source, type_mask),
        executable,
        tuple(owners),
        tuple(scopes),
        tuple(references),
        fragments,
        manual,
    )


def _pinned_node(expected: str) -> str | None:
    """Find mise's install of the .nvmrc Node release, when present."""
    try:
        # Run outside the checkout: an untrusted worktree mise.toml stops the lookup.
        where = subprocess.run(
            ["mise", "where", f"node@{expected}"],
            capture_output=True,
            text=True,
            check=False,
            cwd=Path.home(),
            timeout=120,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    candidate = Path(where.stdout.strip()) / "bin" / "node"
    return str(candidate) if where.returncode == 0 and candidate.is_file() else None


def analyze_batch(documents: Sequence[SourceDocument]) -> tuple[LexicalAnalysis, ...]:
    """Parse a finite source batch with one Node process and no implicit install."""
    for document in documents:
        if document.mode not in _MODES:
            raise ParserError(
                f"{document.path}: unsupported syntax mode {document.mode!r}"
            )
        if any(0xD800 <= ord(char) <= 0xDFFF for char in document.source):
            raise ParserError("Source contains an unpaired Unicode surrogate")
    expected_node = (_ROOT / ".nvmrc").read_text().strip()
    payload = json.dumps(
        {
            "version": 1,
            "nodeVersion": expected_node,
            "configNames": list(JAVASCRIPT_LITERAL_KEYS),
            "documents": [
                {"path": item.path, "source": item.source, "mode": item.mode}
                for item in documents
            ],
        },
        ensure_ascii=True,
    ).encode()
    if len(payload) > _MAX_REQUEST_BYTES:
        raise ParserError("Parser batch exceeds 16 MiB")
    try:
        completed = subprocess.run(
            ["node", str(_WORKER)],
            input=payload,
            capture_output=True,
            timeout=120,
            check=False,
        )
        mismatch = f"requires Node {expected_node}".encode()
        if completed.returncode and mismatch in completed.stderr:
            pinned = _pinned_node(expected_node)
            if pinned:
                completed = subprocess.run(
                    [pinned, str(_WORKER)],
                    input=payload,
                    capture_output=True,
                    timeout=120,
                    check=False,
                )
    except FileNotFoundError as error:
        raise ParserError(f"Node {expected_node} is required on PATH") from error
    except subprocess.TimeoutExpired as error:
        raise ParserError("Polling parser exceeded its one-shot deadline") from error
    if completed.returncode:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()[:4000]
        raise ParserError(
            f"Polling parser failed: {detail}. Run {_WORKER.parents[1] / 'setup.sh'} "
            "once, with pinned Node and pnpm."
        )
    try:
        result = json.loads(completed.stdout)
        rows = result["documents"]
        if result["version"] != 1 or len(rows) != len(documents):
            raise ValueError("unexpected parser batch")
        if any(
            row.get("path") != document.path or row.get("mode") != document.mode
            for row, document in zip(rows, documents, strict=True)
        ):
            raise ValueError("parser batch does not match request")
        return tuple(
            _result(document, row)
            for document, row in zip(documents, rows, strict=True)
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ParserError(f"Invalid polling parser response: {error}") from error
