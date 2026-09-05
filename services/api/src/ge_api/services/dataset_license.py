"""Deterministic SPDX license extraction from a source README or LICENSE file.

Mirrors `task_taxonomy.extract_taxonomy`: only an explicit marker or an
unambiguous match against a canonical license's own text counts. Anything
else stays `UNKNOWN` rather than guessing (ticket 134).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

_LICENSE_HEADING = re.compile(
    r"^\s{0,3}(?:#{1,6}\s*)?license\s*[:/]\s*(.+?)\s*#*\s*$", re.IGNORECASE
)
_MARKDOWN_LINK = re.compile(r"^\[([^\]]+)\]\([^)]*\)$")

# Conservative alias table: unambiguous SPDX identifiers and their most common
# plain-English spellings only. Never a fuzzy or partial match.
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
    "mpl-2.0": "MPL-2.0",
    "mozilla public license 2.0": "MPL-2.0",
    "isc": "ISC",
    "isc license": "ISC",
    "unlicense": "Unlicense",
    "cc0-1.0": "CC0-1.0",
    "cc0": "CC0-1.0",
    "cc-by-4.0": "CC-BY-4.0",
    "cc-by-sa-4.0": "CC-BY-SA-4.0",
}

# Signatures checked against the body of a LICENSE file, or a README with no
# explicit marker. Every entry is a set of phrases that only co-occur in that
# license's own canonical text; order matters where one license's text is a
# superset of another's (GPL-3.0 before GPL-2.0, and so on).
_TEXT_SIGNATURES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("mit license",), "MIT"),
    (
        (
            "permission is hereby granted, free of charge, to any person "
            "obtaining a copy",
        ),
        "MIT",
    ),
    (("apache license", "version 2.0"), "Apache-2.0"),
    (("mozilla public license", "version 2.0"), "MPL-2.0"),
    (("gnu general public license", "version 3"), "GPL-3.0"),
    (("gnu general public license", "version 2"), "GPL-2.0"),
    (("gnu lesser general public license", "version 3"), "LGPL-3.0"),
    (("gnu lesser general public license", "version 2.1"), "LGPL-2.1"),
    (("bsd 3-clause license",), "BSD-3-Clause"),
    (("bsd 2-clause license",), "BSD-2-Clause"),
    (("isc license",), "ISC"),
    (("creative commons attribution-sharealike 4.0",), "CC-BY-SA-4.0"),
    (("creative commons attribution 4.0",), "CC-BY-4.0"),
    (("creative commons legal code", "cc0"), "CC0-1.0"),
    (("this is free and unencumbered software",), "Unlicense"),
)

_MAX_SIGNATURE_SCAN_CHARS = 4000


@dataclass(frozen=True, slots=True)
class LicenseCandidate:
    expression: str
    source: str


def extract_license(
    readmes: Mapping[str, str], license_files: Mapping[str, str]
) -> LicenseCandidate | None:
    """Select an explicit README `License:` marker, else a LICENSE file match.

    A dedicated `LICENSE` file's whole content is canonically the license
    text, so signature matching there is safe. README prose is not: a
    sentence that merely mentions a license name is not a declaration, so
    README text only counts when it is an explicit marker line.
    """
    marker = _marker_license(readmes)
    if marker is not None:
        return marker
    for path in sorted(license_files):
        expression = _signature_license(license_files[path])
        if expression is not None:
            return LicenseCandidate(expression, f"license_file:{path}")
    return None


def _marker_license(readmes: Mapping[str, str]) -> LicenseCandidate | None:
    for path in sorted(readmes):
        for line in readmes[path].splitlines():
            heading = _LICENSE_HEADING.fullmatch(line)
            if heading is not None:
                expression = _resolve_alias(heading.group(1))
                if expression is not None:
                    return LicenseCandidate(
                        expression, f"readme.heading.license:{path}"
                    )
                continue
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) != 2 or cells[0].casefold() != "license" or not cells[1]:
                continue
            expression = _resolve_alias(cells[1])
            if expression is not None:
                return LicenseCandidate(expression, f"readme.table.license:{path}")
    return None


def _signature_license(text: str) -> str | None:
    haystack = text[:_MAX_SIGNATURE_SCAN_CHARS].casefold()
    for needles, expression in _TEXT_SIGNATURES:
        if all(needle in haystack for needle in needles):
            return expression
    return None


def _resolve_alias(value: str) -> str | None:
    stripped = value.strip()
    link = _MARKDOWN_LINK.fullmatch(stripped)
    if link is not None:
        stripped = link.group(1).strip()
    normalized = stripped.rstrip(".").casefold()
    return _SPDX_ALIASES.get(normalized)
