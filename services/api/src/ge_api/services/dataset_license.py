"""Deterministic SPDX license extraction from a source README or LICENSE file.
Only an explicit marker or an unambiguous text match counts, never a guess (134)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

# A plain line, a heading, or the list item bundle READMEs use ("- License: MIT").
_LICENSE_MARKER = re.compile(
    r"^\s{0,3}(?:[-*+]\s+|#{1,6}\s*)?license\s*[:/]\s*(.+?)\s*#*\s*$",
    re.IGNORECASE,
)
# How a marker line or a licence table row begins, for a line too long to parse.
_MARKER_START = re.compile(
    r"\s{0,3}(?:(?:[-*+]\s+|#{1,6}\s*)?license\s*[:/]|\|?\s*license\s*\|)",
    re.IGNORECASE,
)
_FENCE_RUN = re.compile(r" {0,3}(`{3,}|~{3,})")
_MARKDOWN_LINK = re.compile(r"^\[([^\]]+)\]\([^)]*\)$")
_CODE_SPAN = re.compile(r"`([^`]+)`")
#: A marker is one short line; a longer one is skipped, which also bounds the
#: time the patterns above can spend on padding inside an admitted README.
_MAX_MARKER_LINE_CHARS = 500
# Every word a source note may use. "MIT (upstream LICENSE)" says where the id
# was read; any other word could qualify the licence, so the marker stays unresolved.
# Review note: a note that repeats the id ("MIT (see MIT-README.md)") stays
# unresolved too. Admitting it means reading the note as a licence statement, which
# is how "MIT (or GPL-3.0)" once resolved to MIT; the README line is a one-word edit.
_SOURCE_NOTE_WORDS = frozenset(
    {
        "card",
        "dataset",
        "declared",
        "file",
        "from",
        "frontmatter",
        "hf",
        "hub",
        "huggingface",
        "in",
        "its",
        "licence",
        "license",
        "on",
        "per",
        "readme",
        "repo",
        "repository",
        "see",
        "source",
        "the",
        "upstream",
    }
)

#: The candidate filenames this extractor reads, shared with the admission
#: side (ticket 134 P2-a) so both name the same evidence in one place.
LICENSE_EVIDENCE_FILENAMES: tuple[str, ...] = (
    "README.md",
    "LICENSE",
    "LICENSE.md",
    "LICENSE.txt",
)

_EVIDENCE_NAMES = frozenset(name.casefold() for name in LICENSE_EVIDENCE_FILENAMES)
#: Hosts a note may cite a repository under (`github.com/owner/repo`).
_SOURCE_HOSTS = frozenset({"github.com", "gitlab.com", "huggingface.co"})
# What a source note may hold outside its code spans, and one part of a cited path.
_NOTE_PROSE = re.compile(r"[\w\s,.;:'\"-]*")
_PATH_SEGMENT = re.compile(r"[\w.-]+")

# Conservative: unambiguous SPDX identifiers and common spellings only, never
# a fuzzy or partial match.
_SPDX_ALIASES: dict[str, str] = {
    "mit": "MIT",
    "mit license": "MIT",
    "apache-2.0": "Apache-2.0",
    "apache 2.0": "Apache-2.0",
    "apache license 2.0": "Apache-2.0",
    "apache license, version 2.0": "Apache-2.0",
    "bsd-2-clause": "BSD-2-Clause",
    "bsd 2-clause": "BSD-2-Clause",
    "bsd 2-clause license": "BSD-2-Clause",
    "bsd-3-clause": "BSD-3-Clause",
    "bsd 3-clause": "BSD-3-Clause",
    "bsd 3-clause license": "BSD-3-Clause",
    "gpl-2.0": "GPL-2.0",
    "gpl-3.0": "GPL-3.0",
    "gnu general public license v2.0": "GPL-2.0",
    "gnu general public license v3.0": "GPL-3.0",
    "lgpl-2.1": "LGPL-2.1",
    "lgpl-3.0": "LGPL-3.0",
    # Kept as the author wrote them -- never collapsed to the deprecated bare
    # identifier, which asserts a different licensing choice than "-only" does.
    "gpl-2.0-only": "GPL-2.0-only",
    "gpl-2.0-or-later": "GPL-2.0-or-later",
    "gpl-3.0-only": "GPL-3.0-only",
    "gpl-3.0-or-later": "GPL-3.0-or-later",
    "lgpl-2.1-only": "LGPL-2.1-only",
    "lgpl-2.1-or-later": "LGPL-2.1-or-later",
    "lgpl-3.0-only": "LGPL-3.0-only",
    "lgpl-3.0-or-later": "LGPL-3.0-or-later",
    "mpl-2.0": "MPL-2.0",
    "mozilla public license 2.0": "MPL-2.0",
    "isc": "ISC",
    "isc license": "ISC",
    "unlicense": "Unlicense",
    "cc0-1.0": "CC0-1.0",
    "cc0": "CC0-1.0",
    "cc-by-4.0": "CC-BY-4.0",
    "cc-by-sa-4.0": "CC-BY-SA-4.0",
    "cc-by-nc-4.0": "CC-BY-NC-4.0",
    "cc-by-nc-nd-4.0": "CC-BY-NC-ND-4.0",
    "cc-by-nc-sa-4.0": "CC-BY-NC-SA-4.0",
    "odc-by-1.0": "ODC-By-1.0",
    "odc-by": "ODC-By-1.0",
    "cdla-permissive-2.0": "CDLA-Permissive-2.0",
}

#: A licence id standing as a word of its own inside a longer name (`GPL-3.0.txt`).
_LICENSE_ID_WORD = re.compile(
    "(?<![a-z0-9])(?:"
    + "|".join(map(re.escape, sorted(_SPDX_ALIASES, key=len, reverse=True)))
    + ")(?![a-z0-9])"
)

# Checked only against a LICENSE file's own canonical grant text, never a
# title alone. Order matters: a superset text must come first (LGPL, BSD-4/3).
_TEXT_SIGNATURES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "permission is hereby granted, free of charge, to any person "
            "obtaining a copy",
        ),
        "MIT",
    ),
    (("apache license", "version 2.0"), "Apache-2.0"),
    (("mozilla public license", "version 2.0"), "MPL-2.0"),
    (
        ("gnu lesser general public license", "version 3, 29 june 2007"),
        "LGPL-3.0",
    ),
    (
        ("gnu lesser general public license", "version 2.1, february 1999"),
        "LGPL-2.1",
    ),
    (("gnu general public license", "version 3, 29 june 2007"), "GPL-3.0"),
    (("gnu general public license", "version 2, june 1991"), "GPL-2.0"),
    (("bsd 3-clause license",), "BSD-3-Clause"),
    (
        (
            "redistribution and use in source and binary forms",
            "neither the name of",
            "all advertising materials mentioning features or use of this software",
        ),
        "BSD-4-Clause",
    ),
    (
        (
            "redistribution and use in source and binary forms",
            "neither the name of",
        ),
        "BSD-3-Clause",
    ),
    (("bsd 2-clause license",), "BSD-2-Clause"),
    (("redistribution and use in source and binary forms",), "BSD-2-Clause"),
    (("isc license",), "ISC"),
    (
        (
            "permission to use, copy, modify, and/or distribute this software",
            "provided that the above copyright notice and this permission "
            "notice appear in all copies",
        ),
        "ISC",
    ),
    (("creative commons attribution-sharealike 4.0",), "CC-BY-SA-4.0"),
    (("creative commons attribution 4.0",), "CC-BY-4.0"),
    (("creative commons legal code", "cc0"), "CC0-1.0"),
    (("this is free and unencumbered software",), "Unlicense"),
)

# Groups signatures that legitimately co-match one file (LGPL's own dated
# heading plus its GPL cross-reference also satisfy the same-version bare
# GPL signature; BSD-4/3/2 nest); two different families is a real conflict.
# MPL's own text no longer matches GPL/LGPL now that those require the
# canonical dated version line, so MPL keeps its own family.
_SIGNATURE_FAMILY: dict[str, str] = {
    "MIT": "MIT",
    "Apache-2.0": "Apache-2.0",
    "MPL-2.0": "MPL-2.0",
    "LGPL-3.0": "gpl-3",
    "GPL-3.0": "gpl-3",
    "LGPL-2.1": "gpl-2",
    "GPL-2.0": "gpl-2",
    "BSD-4-Clause": "bsd",
    "BSD-3-Clause": "bsd",
    "BSD-2-Clause": "bsd",
    "ISC": "ISC",
    "CC-BY-SA-4.0": "CC-BY-SA-4.0",
    "CC-BY-4.0": "CC-BY-4.0",
    "CC0-1.0": "CC0-1.0",
    "Unlicense": "Unlicense",
}

_MAX_SIGNATURE_SCAN_CHARS = 4000


@dataclass(frozen=True, slots=True)
class LicenseCandidate:
    expression: str
    source: str


class _Ambiguous:
    """Sentinel: one file's own signatures span two families (ticket 134)."""


#: Distinct from `None` ("no signature") so an ambiguous file is never
#: silently dropped and outvoted by an unrelated file that agrees with itself.
AMBIGUOUS = _Ambiguous()


def extract_license(
    readmes: Mapping[str, str], license_files: Mapping[str, str]
) -> LicenseCandidate | None:
    """Require the README marker and a LICENSE file to agree when both exist.
    README prose is never signature-scanned; only an explicit marker line counts."""
    marker = _marker_license(readmes)
    from_files = _license_file_match(license_files)
    if isinstance(marker, _Ambiguous) or isinstance(from_files, _Ambiguous):
        return None
    if marker is not None and from_files is not None:
        return marker if marker.expression == from_files.expression else None
    return marker if marker is not None else from_files


def _license_file_match(
    license_files: Mapping[str, str],
) -> LicenseCandidate | _Ambiguous | None:
    results: dict[str, str | _Ambiguous] = {
        path: result
        for path in sorted(license_files)
        if (result := _signature_license(license_files[path])) is not None
    }
    if any(isinstance(result, _Ambiguous) for result in results.values()):
        return AMBIGUOUS  # one file's own conflict is never outvoted by another
    matches = cast("dict[str, str]", results)
    if len(set(matches.values())) > 1:
        return AMBIGUOUS  # files disagree -- never guess which wins, never fall back
    for path, expression in matches.items():
        return LicenseCandidate(expression, f"license_file:{path}")
    return None


def _marker_license(readmes: Mapping[str, str]) -> LicenseCandidate | _Ambiguous | None:
    """Collect every README marker; two that disagree are `AMBIGUOUS`, not None, and
    so is a resolved marker beside one whose value cannot be read."""
    candidates: list[LicenseCandidate] = []
    unresolved = False
    for path in sorted(readmes):
        fence = ""
        for line in readmes[path].splitlines():
            # A fenced block is an example, so no line inside one is a marker. Only
            # a bare run of the opener's character, at least as long, closes it.
            opened = _FENCE_RUN.match(line[:64])
            run = opened.group(1) if opened else ""
            if fence:
                fence = "" if run.startswith(fence) and line.strip() == run else fence
                continue
            if run:
                fence = run
                continue
            if len(line) > _MAX_MARKER_LINE_CHARS:
                # Too long to read, but a licence line all the same.
                unresolved = unresolved or bool(_MARKER_START.match(line[:64]))
                continue
            heading = _LICENSE_MARKER.fullmatch(line)
            if heading is not None:
                expression = _resolve_alias(heading.group(1))
                unresolved = unresolved or expression is None
                if expression is not None:
                    candidates.append(
                        LicenseCandidate(expression, f"readme.heading.license:{path}")
                    )
                continue
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) != 2 or cells[0].casefold() != "license" or not cells[1]:
                continue
            expression = _resolve_alias(cells[1])
            unresolved = unresolved or expression is None
            if expression is not None:
                candidates.append(
                    LicenseCandidate(expression, f"readme.table.license:{path}")
                )
    if not candidates:
        return None
    if unresolved or len({candidate.expression for candidate in candidates}) > 1:
        return AMBIGUOUS
    return candidates[0]


def _signature_license(text: str) -> str | _Ambiguous | None:
    """Return the one license family the text matches, else None.
    Text spanning two families (Apache plus a bundled MIT grant) is `AMBIGUOUS`."""
    # Collapse wrapping first: a canonical body line-wrapped mid-phrase (ISC
    # after "any", BSD-3 after "above") must still match a single-space needle.
    haystack = " ".join(text.split())[:_MAX_SIGNATURE_SCAN_CHARS].casefold()
    matches = [
        expression
        for needles, expression in _TEXT_SIGNATURES
        if all(needle in haystack for needle in needles)
    ]
    if not matches:
        return None
    if len({_SIGNATURE_FAMILY[expression] for expression in matches}) > 1:
        return AMBIGUOUS
    return matches[0]


def _resolve_alias(value: str) -> str | None:
    """Resolve one SPDX id, optionally a code span, with at most one source note.
    Text after the note, or a note that does more than cite a source, is no match."""
    stripped = value.strip().rstrip(".")
    opening = stripped.rfind("(")
    if stripped.endswith(")") and opening > 0 and stripped[opening - 1].isspace():
        note = stripped[opening + 1 : -1]
        if ")" in note or not _is_source_note(note):
            return None
        stripped = stripped[:opening].strip()
    link = _MARKDOWN_LINK.fullmatch(stripped)
    if link is not None:
        stripped = link.group(1).strip()
    span = _CODE_SPAN.fullmatch(stripped)
    if span is not None:
        stripped = span.group(1).strip()
    return _SPDX_ALIASES.get(stripped.rstrip(".").casefold())


def _is_source_note(note: str) -> bool:
    """True when a note only cites where the id was read: source words, and code
    spans that are source words or a path to a README or LICENSE file."""
    folded = note.casefold()
    spans = _CODE_SPAN.findall(folded)
    prose = _source_words(_CODE_SPAN.sub(" ", folded))
    if prose is None or not (prose or spans):
        return False
    return all(map(_cites_a_source, spans))


def _source_words(text: str) -> list[str] | None:
    """The words of text that is source words and plain punctuation, else None: a
    symbol fails it, and a digit or a word in another script is a word."""
    words = re.findall(r"\w+", text)
    if _NOTE_PROSE.fullmatch(text) and all(w in _SOURCE_NOTE_WORDS for w in words):
        return words
    return None


def _cites_a_source(span: str) -> bool:
    """True for source words, or a locator with no licence id among its parts: a
    path that ends in an evidence file name, or one under a known source host."""
    parts = span.split("/")
    if len(parts) == 1:
        return span in _EVIDENCE_NAMES or bool(_source_words(span))
    return (parts[-1] in _EVIDENCE_NAMES or parts[0] in _SOURCE_HOSTS) and all(
        _PATH_SEGMENT.fullmatch(part) and not _LICENSE_ID_WORD.search(part)
        for part in parts
    )
