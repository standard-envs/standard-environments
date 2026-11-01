"""Passive review markup, assets and mechanical redlines over scrubbed evidence."""

from __future__ import annotations

import base64
import binascii
import html
import re
from collections import Counter
from difflib import unified_diff
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Protocol

from ge_api.services.human_review_contract import ReviewArtifactError
from ge_core.human_review import ReviewDescriptor


class _ReviewEvidence(Protocol):
    """Expose scrubbed evidence to rendering."""

    notices: set[str]

    def scrub(self, value: str) -> str:
        """Apply the submitting job's complete canonical credential policy."""
        ...

    def relative(self, name: str) -> PurePosixPath:
        """Refuse unsafe retained identity, including exact job material."""
        ...

    def read(self, name: str) -> bytes:
        """Read one complete retained asset through the authorized evidence owner."""
        ...

    def text(self, name: str, *, structured: bool = False) -> str:
        """Decode and scrub one complete text member before passive reconstruction."""
        ...

    def record(self, name: str, scrubbed: bytes, display: bytes | None = None) -> None:
        """Bind transformed asset or document bytes to their original source hashes."""
        ...


POLICY_VERSION = "html-revision-passive-v1"
CSP = (
    "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; "
    "img-src data:; font-src 'none'; connect-src 'none'; media-src 'none'; "
    "object-src 'none'; frame-src 'none'; child-src 'none'; base-uri 'none'; "
    "form-action 'none'; navigate-to 'none'"
)

_DOCUMENT_HEAD = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<meta http-equiv="Content-Security-Policy" '
    f'content="{html.escape(CSP, quote=True)}">'
    '<meta name="referrer" content="no-referrer">'
)
_DOCUMENT_BODY = "</head><body>"
_DOCUMENT_END = "</body></html>"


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


_MISSING_ASSET = "A local asset the output never wrote was removed."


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


def _data_image(payload: bytes, evidence: _ReviewEvidence) -> str:
    """Encode only a recognized raster whose complete bytes survive credential
    scrubbing."""
    media = _raster_type(payload)
    if media is None:
        raise ReviewArtifactError("unsupported_asset", "Image format is unsupported")
    if evidence.scrub(payload.decode("latin-1")).encode("latin-1") != payload:
        raise ReviewArtifactError(
            "scrubbed_asset",
            "Image contains a credential and cannot be displayed safely",
        )
    return f"data:{media};base64," + base64.b64encode(payload).decode("ascii")


def _asset(evidence: _ReviewEvidence, document: str, reference: str) -> str | None:
    """Embed safe local assets; remote, navigation and authored data SVG references
    disappear."""
    if reference.startswith("data:"):
        match = re.fullmatch(
            r"data:(image/(?:png|jpeg|gif|webp));base64,([A-Za-z0-9+/=\s]+)", reference
        )
        if match is None:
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
        name = (
            PurePosixPath(document).parent / evidence.relative(reference)
        ).as_posix()
    except ReviewArtifactError:
        evidence.notices.add("Remote or unsafe asset reference was removed.")
        return None
    try:
        payload = evidence.read(name)
    except ReviewArtifactError as exc:
        if exc.code != "missing_output":
            raise
        evidence.notices.add(_MISSING_ASSET)
        return None
    if PurePosixPath(name).suffix.lower() == ".svg":
        try:
            safe = evidence.text(name)
        except ReviewArtifactError as exc:
            if exc.code != "invalid_encoding":
                raise
            evidence.notices.add("Unsupported embedded image was removed.")
            return None
        parser = _PassiveHTML(evidence, name, svg_only=True)
        parser.feed(safe)
        rendered, _ = parser.finish()
        encoded = rendered.encode()
        evidence.record(name, safe.encode(), encoded)
        return "data:image/svg+xml;base64," + base64.b64encode(encoded).decode()
    if _raster_type(payload) is None:
        evidence.notices.add("Unsupported embedded image was removed.")
        return None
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


def _css(source: str, notices: set[str]) -> str:
    """Retain passive rules and media/container groups without markup or URL escapes."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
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
            output.append(selector + "{" + _css(body, notices) + "}")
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
        self,
        evidence: _ReviewEvidence,
        document: str,
        *,
        svg_only: bool = False,
    ) -> None:
        """Initialize output, passive SVG state and text extraction."""
        super().__init__(convert_charrefs=True)
        self.evidence, self.document, self.svg_only = evidence, document, svg_only
        self.output: list[str] = []
        self.text: list[str] = []
        self.stack: list[str] = []
        #: Counts of `stack`, so a tag lookup never walks crafted nesting.
        self.open_tags: Counter[str] = Counter()
        self.dropped: list[str] = []
        self.style: list[str] | None = None
        self.html_title: list[str] = []
        self.in_html_title = False
        self.in_head = False

    def _emit(self, markup: str) -> None:
        """Accept one serialized body or asset fragment."""
        self.output.append(markup)

    def _emit_escaped(self, value: str, *, quote: bool = True) -> None:
        """Escape authored text before it enters the document."""
        self._emit(html.escape(value, quote=quote))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Emit only passive markup and sanitize each attribute independently."""
        if self.dropped:
            if tag in _DROP_CONTENT:
                self.dropped.append(tag)
            return
        if self.in_html_title:
            return
        if tag == "title" and not (self.svg_only or self.open_tags["svg"]):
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
                        PurePosixPath(self.document).parent
                        / self.evidence.relative(reference)
                    ).as_posix()
                except ReviewArtifactError:
                    self.evidence.notices.add(
                        "Remote or unsafe stylesheet was removed."
                    )
                    return
                try:
                    safe = self.evidence.text(name)
                except ReviewArtifactError as exc:
                    if exc.code == "invalid_encoding":
                        self.evidence.notices.add(
                            "Unsupported stylesheet rules were removed."
                        )
                        return
                    if exc.code != "missing_output":
                        raise
                    self.evidence.notices.add(_MISSING_ASSET)
                    return
                rendered = self.evidence.scrub(_css(safe, self.evidence.notices))
                self.evidence.record(name, safe.encode(), rendered.encode())
                self._emit("<style>")
                self._emit(rendered)
                self._emit("</style>")
            return
        if self.in_head:
            return
        allowed = (
            _SVG_TAGS
            if self.svg_only or self.open_tags["svg"] or tag == "svg"
            else _HTML_TAGS
        )
        if tag not in allowed:
            self.evidence.notices.add(
                "Unsupported markup or form controls were removed."
            )
            return
        safe_attrs: list[tuple[str, str]] = []
        seen_attrs: set[str] = set()
        for key, value in attrs:
            if value is None and (
                key in {"hidden", "open", "reversed"}
                or re.fullmatch(r"data-[a-z][a-z0-9-]*", key)
            ):
                value = ""
            if value is None or key in seen_attrs:
                continue
            decoded_value = value
            value = self.evidence.scrub(value)
            if value != decoded_value:
                self.evidence.notices.add("Decoded HTML credentials were scrubbed.")
            if key == "style":
                value = self.evidence.scrub(
                    _css_declarations(value, self.evidence.notices)
                )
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
            seen_attrs.add(key)
        if tag == "button":
            safe_attrs = [(key, value) for key, value in safe_attrs if key != "type"]
            safe_attrs.extend((("type", "button"), ("disabled", "")))
        if tag == "svg":
            safe_attrs.append(("xmlns", "http://www.w3.org/2000/svg"))
        self._emit(f"<{tag}")
        for key, value in safe_attrs:
            self._emit(f' {key}="')
            self._emit_escaped(value)
            self._emit('"')
        self._emit(">")
        if tag not in _VOID:
            self.stack.append(tag)
            self.open_tags[tag] += 1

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
            self._emit("<style>")
            self._emit(
                self.evidence.scrub(_css("".join(self.style), self.evidence.notices))
            )
            self._emit("</style>")
            self.style = None
            return
        if self.open_tags[tag]:
            while self.stack:
                closing = self.stack.pop()
                self.open_tags[closing] -= 1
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
        data = self.evidence.scrub(data)
        if data != decoded_data:
            self.evidence.notices.add("Decoded HTML credentials were scrubbed.")
        if self.in_html_title:
            self.html_title.append(data)
            return
        if self.in_head:
            return
        self._emit_escaped(data, quote=False)
        if data.strip():
            self.text.append(data.strip())

    def finish(self) -> tuple[str, str]:
        """Seal balanced passive markup and its complete text projection."""
        self.close()
        while self.stack:
            self._emit(f"</{self.stack.pop()}>")
        return "".join(self.output), "\n".join(self.text)


def _document(body: str, *, title: str = "") -> str:
    """Wrap passive markup with the deny-by-default policy and escaped metadata."""
    heading = f"<title>{html.escape(title)}</title>" if title else ""
    return _DOCUMENT_HEAD + heading + _DOCUMENT_BODY + body + _DOCUMENT_END


def _render_documents(
    evidence: _ReviewEvidence, descriptor: ReviewDescriptor
) -> dict[str, str]:
    """Render full passive documents and a mechanical redline of their text."""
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
        documents[kind] = _document(
            body, title=evidence.scrub("".join(parser.html_title))
        )
        evidence.record(name, safe.encode(), documents[kind].encode())
    # Runs in full on purpose: reviews carry no size limits, as the artifacts note says.
    redline = "\n".join(
        html.escape(line)
        for line in unified_diff(
            texts["original"].splitlines(),
            texts["revised"].splitlines(),
            fromfile="Original",
            tofile="Revised",
            lineterm="",
        )
    )
    documents["redline"] = _document(f"<pre>{redline}</pre>")
    return documents
