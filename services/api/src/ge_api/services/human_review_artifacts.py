"""Complete retained HTML review evidence, prepared without executing repository
code."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import html
import json
import math
import re
from difflib import unified_diff
from functools import lru_cache
from html.parser import HTMLParser
from importlib.resources import files
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.human_review_contract import MAX_FILE_BYTES as MAX_FILE_BYTES
from ge_api.services.human_review_contract import MAX_TOTAL_BYTES as MAX_TOTAL_BYTES
from ge_api.services.human_review_contract import (
    ReviewArtifactError as ReviewArtifactError,
)
from ge_api.services.human_review_execution import (
    complete_owned_work,
    preparation_budget,
    prepare_in_thread,
    require_review_members,
)
from ge_api.services.human_review_images import raster_dimensions
from ge_api.services.run_outputs import LaneOutputStorage, LaneOutputUnavailable
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    _CorruptStoredFile,
    _Entry,
    _open_entry,
    resolve_trial_artifacts,
)
from ge_core.human_review import ReviewDescriptor
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub, scrub_structure

POLICY_VERSION = "html-revision-passive-v2"
MAX_DISPLAY_BYTES = 64 * 1024 * 1024
MAX_FILES = 256
MAX_HTML_NODES = 100_000
MAX_HTML_DEPTH = 128
MAX_DIFF_LINES = 40_000
MAX_JSON_DEPTH = 64
MAX_RASTER_DIMENSION = 8192
MAX_RASTER_PIXELS = 16_000_000
MAX_TOTAL_RASTER_PIXELS = 64_000_000
CSP = (
    "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; "
    "img-src data:; font-src 'none'; connect-src 'none'; media-src 'none'; "
    "object-src 'none'; frame-src 'none'; child-src 'none'; base-uri 'none'; "
    "form-action 'none'; navigate-to 'none'"
)
_HASH = re.compile(r"[0-9a-f]{64}\Z")


def _words(value: str) -> frozenset[str]:
    """Keep the passive allowlists compact and immutable."""
    return frozenset(value.split())


_HTML_TAGS = _words(
    "a abbr article aside b bdi bdo blockquote br button caption cite "
    "code col colgroup dd del details dfn div dl dt em figcaption "
    "figure footer h1 h2 h3 h4 h5 h6 header hr i img ins kbd li "
    "main mark nav ol p pre q rp rt ruby s samp section small span "
    "strong sub summary sup table tbody td th thead time tr u ul var wbr"
)
_SVG_TAGS = _words(
    "svg g path rect circle ellipse line polyline polygon text tspan title desc"
)
_VOID = _words("br col hr img wbr")
_DROP_CONTENT = _words(
    "script iframe object embed template math foreignobject noscript textarea "
    "xmp plaintext "
)
_HTML_ATTRS = _words(
    "id class title lang dir role alt width height colspan rowspan scope datetime "
    "open hidden start reversed value type"
)
_SVG_ATTRS = _words(
    "viewbox x y x1 x2 y1 y2 cx cy r rx ry width height d points fill fill-opacity "
    "stroke stroke-width stroke-opacity stroke-linecap stroke-linejoin "
    "stroke-dasharray "
    "opacity transform text-anchor dominant-baseline font-size font-weight font-family"
)
_CSS_PROPERTIES = _words(
    "align-content align-items align-self all accent-color aspect-ratio "
    "background background-color border border-bottom border-top border-left "
    "border-left-color border-right border-color border-radius border-style "
    "border-width border-collapse border-spacing bottom box-shadow box-sizing "
    "clear clip-path color color-scheme column-gap columns container-name "
    "container-type content cursor display fill fill-opacity filter flex "
    "flex-basis flex-direction flex-flow flex-grow flex-shrink flex-wrap float "
    "font font-family font-size font-style font-variant-numeric font-weight gap "
    "grid grid-area grid-auto-columns grid-auto-flow grid-auto-rows grid-column "
    "grid-column-end grid-column-start grid-row grid-row-end grid-row-start "
    "grid-template-areas grid-template-columns grid-template-rows height inset "
    "isolation justify-content justify-items justify-self left letter-spacing "
    "line-clamp line-height list-style list-style-type margin margin-block "
    "margin-inline margin-inline-end margin-top margin-right margin-bottom "
    "margin-left mask-image max-height max-width min-height min-width object-fit "
    "object-position opacity order outline outline-offset overflow overflow-wrap "
    "overflow-x overflow-y padding padding-block padding-inline padding-top "
    "padding-right padding-bottom padding-left place-items pointer-events "
    "position resize right scrollbar-color scroll-margin-top stroke "
    "stroke-linecap stroke-linejoin stroke-opacity stroke-width tab-size "
    "table-layout text-align text-decoration text-decoration-color "
    "text-decoration-line text-decoration-thickness text-indent text-overflow "
    "text-transform text-underline-offset text-wrap top transform "
    "transform-origin transition vertical-align white-space width word-break "
    "word-spacing z-index -webkit-box-orient -webkit-line-clamp "
)
_CSS_FUNCTIONS = _words(
    "rgb rgba hsl hsla hwb lab lch oklab oklch color color-mix var calc min max clamp "
    "repeat minmax fit-content translate translatex translatey scale scalex "
    "scaley rotate "
    "linear-gradient radial-gradient brightness invert hue-rotate saturate blur "
    "contrast drop-shadow grayscale sepia polygon inset circle ellipse env"
)


class ReviewFileEvidence(BaseModel):
    """Full source and display hashes; raw bytes never leave preparation."""

    model_config = ConfigDict(frozen=True)
    raw_sha256: str
    scrubbed_sha256: str
    display_sha256: str | None = None
    raw_bytes: int


class PreparedReviewArtifacts(BaseModel):
    """A private prepared payload; documents require an empty-sandbox srcdoc iframe."""

    model_config = ConfigDict(frozen=True)
    policy_version: str
    scrub_version: str
    boundary: str
    boundary_evidence: dict[str, str]
    baseline_sha256: str
    documents: dict[str, str]
    document_sha256: dict[str, str]
    changes: dict[str, Any] | list[Any]
    provenance: dict[str, Any]
    completion: dict[str, Any]
    files: dict[str, ReviewFileEvidence]
    notices: tuple[str, ...]


def _digest(payload: bytes) -> str:
    """Hash complete bytes, never a preview or a clipped buffer."""
    return hashlib.sha256(payload).hexdigest()


@lru_cache(maxsize=1)
def scrub_policy_version() -> str:
    """Invalidate displays when either scrubber implementation or its key policy
    changes."""
    package = files("ge_core")
    payload = package.joinpath("scrubber.py").read_bytes()
    payload += package.joinpath("sensitive-key-policy.json").read_bytes()
    return "sha256:" + _digest(payload)


def _relative(path: str) -> PurePosixPath:
    """Accept one unambiguous relative POSIX name without URL or traversal syntax."""
    parsed = PurePosixPath(path)
    if (
        not path
        or parsed.is_absolute()
        or parsed.as_posix() != path
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or any(character in path for character in "\\\x00%:#?\r\n")
        or scrub(path) != path
    ):
        raise ReviewArtifactError(
            "unsafe_path", "Review evidence contains an unsafe path"
        )
    return parsed


def _json(payload: bytes, label: str) -> Any:
    """Decode a bounded JSON value and reject duplicate object members and deep
    nesting."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        """Refuse ambiguous duplicate keys in authoritative records."""
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ReviewArtifactError("invalid_json", f"{label} has duplicate keys")
            result[key] = value
        return result

    def constant(value: str) -> Any:
        """Reject JavaScript numeric constants outside the JSON grammar."""
        raise ValueError(f"non-finite JSON constant: {value}")

    try:
        value = json.loads(payload, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError, UnicodeDecodeError) as exc:
        raise ReviewArtifactError("invalid_json", f"{label} is not valid JSON") from exc
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            raise ReviewArtifactError("invalid_json", f"{label} has non-finite numbers")
        if depth > MAX_JSON_DEPTH:
            raise ReviewArtifactError(
                "resource_limit", f"{label} exceeds JSON nesting limit"
            )
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return value


def _read(resolved: ResolvedTrialArtifacts, path: PurePosixPath) -> bytes:
    """Read full bytes through the existing no-link, digest-checked retained-tree
    reader."""
    opened = _open_entry(
        _Entry(
            "review-evidence",
            "output-file",
            resolved.trial_dir,
            tuple(path.parts[:-1]),
            path.name,
            resolved.tree,
        )
    )
    if opened is None:
        raise ReviewArtifactError(
            "missing_artifacts", "Required review evidence is unavailable"
        )
    try:
        with opened:
            if opened.size > MAX_FILE_BYTES:
                raise ReviewArtifactError(
                    "resource_limit", "Review file exceeds 16 MiB limit"
                )
            budget = preparation_budget.get()
            if budget is not None:
                budget.consume(opened.size)
            payload = opened.read_exact()
    except _CorruptStoredFile as exc:
        raise ReviewArtifactError(
            "invalid_evidence", "Retained evidence failed its content digest"
        ) from exc
    except (OSError, LaneOutputUnavailable) as exc:
        raise ReviewArtifactError(
            "unavailable_artifacts", "Review evidence could not be read"
        ) from exc
    if payload is None:
        raise ReviewArtifactError(
            "changed_evidence", "Review evidence changed during preparation"
        )
    return payload


def _final_boundary(resolved: ResolvedTrialArtifacts) -> tuple[PurePosixPath, bytes]:
    """Use Harbor's recorded execution order; never recover an earlier successful
    snapshot."""
    raw_result = _read(resolved, PurePosixPath("result.json"))
    result = _json(raw_result, "Trial result")
    if not isinstance(result, dict) or not result.get("finished_at"):
        raise ReviewArtifactError(
            "incomplete_execution", "Trial has no sealed execution result"
        )
    steps = result.get("step_results")
    if steps is None:
        selected, boundary = result, PurePosixPath(".")
    elif isinstance(steps, list) and steps:
        names: list[str] = []
        for step in steps:
            if not isinstance(step, dict) or not isinstance(step.get("step_name"), str):
                raise ReviewArtifactError(
                    "invalid_boundary", "Trial step order is malformed"
                )
            name = _relative(step["step_name"])
            if len(name.parts) != 1 or str(name) in names:
                raise ReviewArtifactError(
                    "invalid_boundary", "Trial step order is ambiguous"
                )
            names.append(str(name))
        selected, boundary = steps[-1], PurePosixPath("steps", names[-1])
    else:
        raise ReviewArtifactError(
            "invalid_boundary", "Trial has no authoritative final step"
        )
    if selected.get("agent_result") is None and selected.get("agent_execution") is None:
        raise ReviewArtifactError(
            "invalid_boundary", "Final recorded boundary did not execute an agent"
        )
    return boundary, raw_result


def _retained_root(
    resolved: ResolvedTrialArtifacts, boundary: PurePosixPath, artifact_root: str
) -> tuple[PurePosixPath, bytes]:
    """Resolve a container path only through its exact Harbor collection records."""
    raw_manifest = _read(resolved, boundary / "artifacts/manifest.json")
    manifest = _json(raw_manifest, "Artifact manifest")
    if not isinstance(manifest, list):
        raise ReviewArtifactError(
            "invalid_mapping", "Artifact collection manifest is malformed"
        )
    requested = PurePosixPath(artifact_root)
    matches: set[str] = set()
    for record in manifest:
        if not isinstance(record, dict) or record.get("service") not in {None, "main"}:
            continue
        source, destination = record.get("source"), record.get("destination")
        if not isinstance(source, str) or not isinstance(destination, str):
            continue
        source_path = PurePosixPath(source)
        if (
            not source_path.is_absolute()
            or source_path.as_posix() != source
            or any(part in {".", ".."} for part in source.split("/"))
            or any(character in source for character in "\\\x00%:#?")
        ):
            continue
        try:
            suffix = requested.relative_to(source_path)
        except ValueError:
            continue
        if record.get("type") != "directory" or record.get("status") != "ok":
            raise ReviewArtifactError(
                "invalid_mapping", "Final artifact collection did not succeed"
            )
        target = _relative(destination)
        if target.parts[0] != "artifacts" or len(target.parts) < 2:
            raise ReviewArtifactError(
                "invalid_mapping", "Artifact destination is outside retained outputs"
            )
        matches.add((boundary / target / suffix).as_posix())
    if len(matches) != 1:
        raise ReviewArtifactError(
            "invalid_mapping", "Container artifact root has no unique retained mapping"
        )
    return PurePosixPath(matches.pop()), raw_manifest


class _Evidence:
    """A bounded preparation-local byte ledger; it never holds a database lock."""

    def __init__(self, resolved: ResolvedTrialArtifacts, root: PurePosixPath) -> None:
        """Bind reads to one authorized trial and its final retained directory."""
        self.resolved, self.root = resolved, root
        self.raw: dict[str, bytes] = {}
        self.evidence: dict[str, ReviewFileEvidence] = {}
        self.notices: set[str] = set()
        self.total = 0
        self.raster_hashes: set[str] = set()
        self.raster_pixels = 0

    def read(self, name: str) -> bytes:
        """Read a complete safe member once and account for the combined evidence
        budget."""
        path = _relative(name)
        if name not in self.raw:
            if len(self.raw) >= MAX_FILES:
                raise ReviewArtifactError(
                    "resource_limit", "Review exceeds 256 retained files"
                )
            payload = _read(self.resolved, self.root / path)
            self.total += len(payload)
            if self.total > MAX_TOTAL_BYTES:
                raise ReviewArtifactError(
                    "resource_limit", "Review exceeds 64 MiB source limit"
                )
            self.raw[name] = payload
        return self.raw[name]

    def text(self, name: str, *, structured: bool = False) -> str:
        """Decode and scrub source bytes before any renderer or API can expose them."""
        raw = self.read(name)
        try:
            decoded = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ReviewArtifactError(
                "invalid_encoding", "Review text must be valid UTF-8"
            ) from exc
        safe = (
            json.dumps(
                scrub_structure(_json(raw, "Review JSON"), scrub), ensure_ascii=False
            )
            if structured
            else scrub(decoded)
        )
        self.record(name, safe.encode())
        changed = (
            safe != decoded
            if not structured
            else scrub_structure(_json(raw, "Review JSON"), scrub)
            != _json(raw, "Review JSON")
        )
        if changed:
            self.notices.add(
                "Credential scrubbing changed displayed evidence; "
                "raw and display hashes differ."
            )
        return safe

    def record(self, name: str, scrubbed: bytes, display: bytes | None = None) -> None:
        """Bind raw bytes separately from scrubbed and optionally rendered bytes."""
        raw = self.read(name)
        self.evidence[name] = ReviewFileEvidence(
            raw_sha256=_digest(raw),
            scrubbed_sha256=_digest(scrubbed),
            display_sha256=None if display is None else _digest(display),
            raw_bytes=len(raw),
        )


def _raster_type(payload: bytes) -> str | None:
    """Recognize passive raster formats without trusting a filename or authored
    MIME type."""
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "image/webp"
    return None


def _data_image(payload: bytes, evidence: _Evidence) -> str:
    """Encode only a recognized raster whose complete bytes survive credential
    scrubbing."""
    media = _raster_type(payload)
    if media is None or len(payload) > MAX_FILE_BYTES:
        raise ReviewArtifactError(
            "unsupported_asset", "Image format or size is unsupported"
        )
    try:
        width, height = raster_dimensions(payload, media)
    except ValueError as exc:
        raise ReviewArtifactError("invalid_asset", str(exc)) from exc
    if max(width, height) > MAX_RASTER_DIMENSION or width * height > MAX_RASTER_PIXELS:
        raise ReviewArtifactError(
            "resource_limit", "Raster exceeds dimension or pixel limit"
        )
    identity = _digest(payload)
    if identity not in evidence.raster_hashes:
        evidence.raster_pixels += width * height
        evidence.raster_hashes.add(identity)
    if evidence.raster_pixels > MAX_TOTAL_RASTER_PIXELS:
        raise ReviewArtifactError(
            "resource_limit", "Review exceeds raster pixel budget"
        )
    if scrub(payload.decode("latin-1")).encode("latin-1") != payload:
        raise ReviewArtifactError(
            "scrubbed_asset",
            "Image contains a credential and cannot be displayed safely",
        )
    return f"data:{media};base64," + base64.b64encode(payload).decode("ascii")


def _asset(evidence: _Evidence, document: str, reference: str) -> str | None:
    """Embed safe local assets; remote, navigation and authored data SVG references
    disappear."""
    if reference.startswith("data:"):
        match = re.fullmatch(
            r"data:(image/(?:png|jpeg|gif|webp));base64,([A-Za-z0-9+/=\s]+)", reference
        )
        if match is None or len(reference) > MAX_FILE_BYTES * 2:
            evidence.notices.add("Unsupported embedded image was removed.")
            return None
        try:
            payload = base64.b64decode(re.sub(r"\s", "", match[2]), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ReviewArtifactError(
                "invalid_asset", "Embedded image has invalid base64"
            ) from exc
        return _data_image(payload, evidence)
    try:
        name = (PurePosixPath(document).parent / _relative(reference)).as_posix()
    except ReviewArtifactError:
        evidence.notices.add("Remote or unsafe asset reference was removed.")
        return None
    payload = evidence.read(name)
    if PurePosixPath(name).suffix.lower() == ".svg":
        safe = evidence.text(name)
        parser = _PassiveHTML(evidence, name, svg_only=True)
        parser.feed(safe)
        rendered, _ = parser.finish()
        evidence.record(name, safe.encode(), rendered.encode())
        return (
            "data:image/svg+xml;base64," + base64.b64encode(rendered.encode()).decode()
        )
    data = _data_image(payload, evidence)
    evidence.record(name, payload, payload)
    return data


def _css_declarations(source: str, notices: set[str]) -> str:
    """Allow a bounded passive CSS property/value subset without escaped or URL
    tokens."""
    result = []
    for declaration in source.split(";"):
        if not declaration.strip():
            continue
        key, separator, value = declaration.partition(":")
        key, value = key.strip().lower(), value.strip()
        functions = {item.lower() for item in re.findall(r"([\w-]+)\s*\(", value)}
        if (
            not separator
            or (key not in _CSS_PROPERTIES and not re.fullmatch(r"--[a-z0-9_-]+", key))
            or any(character in value for character in "\\@<>{}[]\x00")
            or not functions <= _CSS_FUNCTIONS
            or re.search(
                r"(?i)(?:url|expression|image-set|behavior|binding)\s*[:(]", value
            )
            or not re.fullmatch(r"[\w\s#.,%()+*/!:'\"=|~-]*", value)
            or (
                key == "position"
                and value not in {"static", "relative", "absolute", "fixed", "sticky"}
            )
        ):
            notices.add("Unsupported or active CSS declarations were removed.")
            continue
        result.append(f"{key}:{value}")
    return ";".join(result)


def _css(source: str, notices: set[str], depth: int = 0) -> str:
    """Retain passive rules and media/container groups without markup or URL escapes."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    if depth > 8:
        raise ReviewArtifactError("resource_limit", "CSS exceeds nesting limit")
    if any(character in source for character in "\\\x00") or "</" in source:
        notices.add("Unsupported stylesheet syntax was removed.")
        return ""
    output, cursor = [], 0
    while cursor < len(source):
        opening = source.find("{", cursor)
        if opening < 0:
            if source[cursor:].strip():
                notices.add("Unsupported stylesheet syntax was removed.")
            break
        selector = source[cursor:opening].strip()
        level, ending = 1, opening + 1
        while ending < len(source) and level:
            level += (source[ending] == "{") - (source[ending] == "}")
            ending += 1
        if level:
            notices.add("Malformed stylesheet rule was removed.")
            break
        body = source[opening + 1 : ending - 1]
        if re.fullmatch(
            r"@(?:media|container)\b[\w\s():.,/%<>=+-]+", selector
        ) and not re.search(r"(?i)(?:url|expression|image-set)\s*\(", selector):
            output.append(selector + "{" + _css(body, notices, depth + 1) + "}")
        elif (
            selector
            and not selector.startswith("@")
            and re.fullmatch(r"[\w\s.#:>,+~*\[\]=\"'()|-]+", selector)
        ):
            output.append(selector + "{" + _css_declarations(body, notices) + "}")
        else:
            notices.add("Unsupported stylesheet rules were removed.")
        cursor = ending
    return "".join(output)


class _PassiveHTML(HTMLParser):
    """Serialize allowlisted tags afresh so authored markup cannot cross the
    sandbox boundary."""

    def __init__(
        self, evidence: _Evidence, document: str, *, svg_only: bool = False
    ) -> None:
        """Initialize bounded output, passive SVG state and text extraction."""
        super().__init__(convert_charrefs=True)
        self.evidence, self.document, self.svg_only = evidence, document, svg_only
        self.output: list[str] = []
        self.output_bytes = 0
        self.text: list[str] = []
        self.stack: list[str] = []
        self.dropped: list[str] = []
        self.style: list[str] | None = None
        self.html_title: list[str] = []
        self.in_html_title = False
        self.in_head = False
        self.nodes = 0

    def _emit(self, markup: str) -> None:
        """Bound asset and stylesheet expansion while constructing the display."""
        self.output_bytes += len(markup.encode())
        if self.output_bytes > MAX_DISPLAY_BYTES:
            raise ReviewArtifactError(
                "resource_limit", "Review exceeds 64 MiB display limit"
            )
        self.output.append(markup)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Emit only passive markup and sanitize each attribute independently."""
        self.nodes += 1
        if (
            self.nodes > MAX_HTML_NODES
            or len(self.stack) + len(self.dropped) > MAX_HTML_DEPTH
        ):
            raise ReviewArtifactError(
                "resource_limit", "HTML exceeds node or nesting limit"
            )
        if self.dropped:
            if tag in _DROP_CONTENT:
                self.dropped.append(tag)
            return
        if self.in_html_title:
            return
        if tag == "title" and not (self.svg_only or "svg" in self.stack):
            self.in_html_title = True
            return
        if tag in _DROP_CONTENT:
            self.dropped.append(tag)
            self.evidence.notices.add(
                "Scripts and active embedded content were removed."
            )
            return
        if tag == "style":
            self.style = []
            return
        if tag == "head":
            self.in_head = True
            return
        if tag == "body":
            self.in_head = False
            return
        if tag in {"html", "meta", "!doctype"}:
            return
        if tag == "link":
            attributes = dict(attrs)
            reference = attributes.get("href")
            if attributes.get("rel") == "stylesheet" and reference:
                try:
                    name = (
                        PurePosixPath(self.document).parent / _relative(reference)
                    ).as_posix()
                except ReviewArtifactError:
                    self.evidence.notices.add(
                        "Remote or unsafe stylesheet was removed."
                    )
                    return
                safe = self.evidence.text(name)
                rendered = _css(safe, self.evidence.notices)
                self.evidence.record(name, safe.encode(), rendered.encode())
                self._emit("<style>" + rendered + "</style>")
            return
        if self.in_head:
            return
        allowed = (
            _SVG_TAGS
            if self.svg_only or "svg" in self.stack or tag == "svg"
            else _HTML_TAGS
        )
        if tag not in allowed:
            self.evidence.notices.add(
                "Unsupported markup or form controls were removed."
            )
            return
        safe_attrs: list[tuple[str, str]] = []
        for key, value in attrs:
            if value is None and (
                key in {"hidden", "open", "reversed"}
                or re.fullmatch(r"data-[a-z][a-z0-9-]*", key)
            ):
                value = ""
            if value is None or key in {item[0] for item in safe_attrs}:
                continue
            decoded_value = value
            value = scrub(value)
            if value != decoded_value:
                self.evidence.notices.add("Decoded HTML credentials were scrubbed.")
            if key == "style":
                value = _css_declarations(value, self.evidence.notices)
            elif tag == "img" and key == "src":
                value = _asset(self.evidence, self.document, value)
                if value is None:
                    continue
            elif (
                key not in _HTML_ATTRS
                and re.fullmatch(r"(?:aria|data)-[a-z][a-z0-9-]*", key) is None
                and not (tag in _SVG_TAGS and key in _SVG_ATTRS)
            ):
                self.evidence.notices.add(
                    "Navigation and unsupported attributes were removed."
                )
                continue
            elif (
                tag in _SVG_TAGS
                and key in _SVG_ATTRS
                and re.search(r"[\\<>]|url\s*\(", value, re.I)
            ):
                self.evidence.notices.add("Active SVG attributes were removed.")
                continue
            safe_attrs.append(("viewBox" if key == "viewbox" else key, value))
        if tag == "button":
            safe_attrs = [(key, value) for key, value in safe_attrs if key != "type"]
            safe_attrs.extend((("type", "button"), ("disabled", "")))
        if tag == "svg":
            safe_attrs.append(("xmlns", "http://www.w3.org/2000/svg"))
        rendered = "".join(
            f' {key}="{html.escape(value, quote=True)}"' for key, value in safe_attrs
        )
        self._emit(f"<{tag}{rendered}>")
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Normalize self-closing syntax through the same allowlist."""
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        """Close only emitted tags and suppress rejected element contents."""
        if self.dropped:
            if tag == self.dropped[-1]:
                self.dropped.pop()
            return
        if tag == "title" and self.in_html_title:
            self.in_html_title = False
            return
        if tag == "head":
            self.in_head = False
            return
        if tag == "style" and self.style is not None:
            self._emit(
                "<style>"
                + _css("".join(self.style), self.evidence.notices)
                + "</style>"
            )
            self.style = None
            return
        if tag in self.stack:
            while self.stack:
                closing = self.stack.pop()
                self._emit(f"</{closing}>")
                if closing == tag:
                    break

    def handle_data(self, data: str) -> None:
        """Escape all text and keep mechanical redline content independent of
        authored changes."""
        if self.dropped:
            return
        if self.style is not None:
            self.style.append(data)
            return
        decoded_data = data
        data = scrub(data)
        if data != decoded_data:
            self.evidence.notices.add("Decoded HTML credentials were scrubbed.")
        if self.in_html_title:
            self.html_title.append(data)
            return
        if self.in_head:
            return
        self._emit(html.escape(data, quote=False))
        if data.strip():
            self.text.append(data.strip())

    def finish(self) -> tuple[str, str]:
        """Seal balanced passive markup and its complete text projection."""
        self.close()
        while self.stack:
            self._emit(f"</{self.stack.pop()}>")
        return "".join(self.output), "\n".join(self.text)


def _document(body: str, *, title: str = "") -> str:
    """Wrap passive markup in a network-denying document for an opaque-origin iframe."""
    title = scrub(title)
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" '
        f'content="{html.escape(CSP, quote=True)}">'
        '<meta name="referrer" content="no-referrer">'
        + ("<title>" + html.escape(title) + "</title>" if title else "")
        + "</head><body>"
        + body
        + "</body></html>"
    )


def _verify_provenance(
    evidence: _Evidence, descriptor: ReviewDescriptor, required: tuple[str, ...]
) -> str:
    """Validate completion and every declared raw digest before rendering evidence."""
    provenance = _json(evidence.read(descriptor.provenance), "Provenance")
    completion = _json(evidence.read(descriptor.completion), "Completion")
    if (
        not isinstance(completion, dict)
        or completion.get(descriptor.completion_field)
        not in descriptor.completion_values
    ):
        raise ReviewArtifactError(
            "invalid_completion",
            "Final boundary does not declare an accepted completion",
        )
    if not isinstance(provenance, dict) or provenance.get("version") != 1:
        raise ReviewArtifactError("invalid_provenance", "Provenance version must be 1")
    if (
        not isinstance(provenance.get("task_id"), str)
        or not provenance["task_id"].strip()
        or not isinstance(provenance.get("sources"), list)
        or any(not isinstance(source, dict) for source in provenance["sources"])
    ):
        raise ReviewArtifactError(
            "invalid_provenance",
            "Provenance requires a task identity and source records",
        )
    baseline = provenance.get("baseline_sha256")
    if not isinstance(baseline, str) or baseline != _digest(
        evidence.read(descriptor.original)
    ):
        raise ReviewArtifactError(
            "invalid_provenance", "Original bytes do not match the declared baseline"
        )
    declared = provenance.get("output_sha256")
    if (
        not isinstance(declared, dict)
        or not set(required) - {descriptor.provenance} <= declared.keys()
    ):
        raise ReviewArtifactError(
            "invalid_provenance", "Provenance must hash every required output"
        )
    for name, expected in declared.items():
        if (
            not isinstance(name, str)
            or not isinstance(expected, str)
            or _HASH.fullmatch(expected) is None
        ):
            raise ReviewArtifactError(
                "invalid_provenance", "Provenance digest declaration is malformed"
            )
        if _digest(evidence.read(name)) != expected:
            raise ReviewArtifactError(
                "invalid_provenance", "Retained bytes disagree with a provenance digest"
            )
        payload = evidence.read(name)
        try:
            safe_payload = scrub(payload.decode("utf-8")).encode()
        except UnicodeDecodeError:
            safe_payload = scrub(payload.decode("latin-1")).encode("latin-1")
        evidence.record(name, safe_payload)
    return baseline


def _render_documents(
    evidence: _Evidence, descriptor: ReviewDescriptor
) -> dict[str, str]:
    """Render full passive documents and a mechanical redline under shared budgets."""
    documents: dict[str, str] = {}
    texts: dict[str, str] = {}
    for kind, name in (
        ("original", descriptor.original),
        ("revised", descriptor.revised),
    ):
        safe = evidence.text(name)
        parser = _PassiveHTML(evidence, name)
        parser.feed(safe)
        body, texts[kind] = parser.finish()
        documents[kind] = _document(body, title="".join(parser.html_title))
        evidence.record(name, safe.encode(), documents[kind].encode())
    if sum(len(text.splitlines()) for text in texts.values()) > MAX_DIFF_LINES:
        raise ReviewArtifactError(
            "resource_limit", "Text redline exceeds 40,000 input lines"
        )
    redline = "\n".join(
        unified_diff(
            texts["original"].splitlines(),
            texts["revised"].splitlines(),
            fromfile="Original",
            tofile="Revised",
            lineterm="",
        )
    )
    documents["redline"] = _document("<pre>" + html.escape(redline) + "</pre>")
    if (
        sum(len(document.encode()) for document in documents.values())
        > MAX_DISPLAY_BYTES
    ):
        raise ReviewArtifactError(
            "resource_limit", "Review exceeds 64 MiB display limit"
        )
    return documents


def prepare_review_artifacts(
    resolved: ResolvedTrialArtifacts, descriptor: ReviewDescriptor
) -> PreparedReviewArtifacts:
    """Prepare a complete immutable display from one already-authorized retained
    trial; blocking."""
    boundary, raw_result = _final_boundary(resolved)
    root, raw_manifest = _retained_root(resolved, boundary, descriptor.artifact_root)
    evidence = _Evidence(resolved, root)
    required = (
        descriptor.original,
        descriptor.revised,
        descriptor.changes,
        descriptor.provenance,
        descriptor.completion,
    )
    require_review_members(
        resolved,
        root,
        tuple(_relative(name) for name in required),
        max_file_bytes=MAX_FILE_BYTES,
        max_total_bytes=MAX_TOTAL_BYTES,
    )
    for name in required:
        evidence.read(name)
    baseline = _verify_provenance(evidence, descriptor, required)
    documents = _render_documents(evidence, descriptor)
    changes = _json(
        evidence.text(descriptor.changes, structured=True).encode(), "Changes"
    )
    if not isinstance(changes, (dict, list)):
        raise ReviewArtifactError(
            "invalid_changes", "Changes must be a JSON object or array"
        )
    safe_provenance = _json(
        evidence.text(descriptor.provenance, structured=True).encode(), "Provenance"
    )
    safe_completion = _json(
        evidence.text(descriptor.completion, structured=True).encode(), "Completion"
    )
    evidence.notices.add(
        "Source and task labels in authored provenance are claims; "
        "host execution identity is authoritative."
    )
    return PreparedReviewArtifacts(
        policy_version=POLICY_VERSION,
        scrub_version=scrub_policy_version(),
        boundary=boundary.as_posix(),
        boundary_evidence={
            "result_sha256": _digest(raw_result),
            "manifest_sha256": _digest(raw_manifest),
        },
        baseline_sha256=baseline,
        documents=documents,
        document_sha256={
            name: _digest(document.encode()) for name, document in documents.items()
        },
        changes=changes,
        provenance=safe_provenance,
        completion=safe_completion,
        files=evidence.evidence,
        notices=tuple(sorted(evidence.notices)),
    )


async def prepare_trial_review_artifacts(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    descriptor: ReviewDescriptor,
    *,
    storage: ObjectStorage | None = None,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
) -> PreparedReviewArtifacts | None:
    """Authorize via the existing trial reader, then prepare outside transactions
    and close storage."""
    try:
        resolved = await resolve_trial_artifacts(
            session,
            principal,
            trial_id,
            storage=storage,
            original_storage=original_storage,
            lane_output_storage=lane_output_storage,
        )
    except LaneOutputUnavailable as exc:
        raise ReviewArtifactError(
            "unavailable_artifacts", "Review evidence could not be read"
        ) from exc
    if resolved is None:
        return None
    try:
        await session.close()
        return await prepare_in_thread(
            lambda: prepare_review_artifacts(resolved, descriptor)
        )
    finally:
        await complete_owned_work(asyncio.create_task(resolved.aclose()))
