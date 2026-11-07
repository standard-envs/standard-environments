"""Shared site identity and input rules for staged polling inventories."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

CONFIG_NAMES = (
    "WATCHFILES_FORCE_POLLING",
    "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS",
    "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS",
    "pollInterval",
)

# Lexical visibility includes query keys whose disabling rules differ from settings.
JAVASCRIPT_LITERAL_KEYS = (*CONFIG_NAMES, "refetchInterval")


@dataclass(frozen=True, order=True)
class Site:
    """Identify a wait by its source owner, without depending on line numbers."""

    path: str
    symbol: str
    kind: str


def runtime_source(
    path: str, *, root: Path | None = None, first_line: bytes | None = None
) -> bool:
    """Classify runtime inputs; each scanner selects its supported types.

    An extensionless script is judged by `first_line` when given, else by its file.
    """
    file = Path(path)
    # Admission includes executable validation scripts; later scanning and purpose
    # classification decide whether their waits are relevant.
    if any(
        part in {"tests", "__tests__", "fixtures", "evals", "node_modules"}
        for part in file.parts
    ) or re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", path):
        return False
    admitted = path.startswith(
        (
            "services/",
            "packages/",
            "cli/src/",
            "cli/example/",
            "scripts/",
            "infra/",
            "images/",
            ".github/",
            ".githooks/",
            "web/",
            "landing/",
            "ramp-up/",
            "catalog/mcp/",
        )
    ) or path in {"mise.toml", "Makefile"}
    if not admitted:
        return False
    if file.name == ".env" or file.name.startswith((".env.", "env.")):
        return True
    if not file.suffix and file.name not in {"Makefile", "Dockerfile"}:
        target = (root or Path.cwd()) / file
        if path.startswith(".githooks/") or (
            first_line is None and not target.is_file()
        ):
            return True
        if first_line is None:
            with target.open("rb") as handle:
                first_line = handle.readline(256)
        # Only these literal shell shebang forms are admitted; other launchers
        # require a separate audited admission change.
        return bool(
            re.match(
                rb"#!\s*(?:/\S*/)?(?:env\s+(?:-S\s+)?)?(?:ba|da|k|z)?sh\b",
                first_line,
            )
        )
    return (
        file.suffix
        in {
            ".py",
            ".ts",
            ".tsx",
            ".mts",
            ".cts",
            ".astro",
            ".tf",
            ".timer",
            ".js",
            ".jsx",
            ".mjs",
            ".cjs",
            ".sh",
            ".toml",
            ".yaml",
            ".yml",
        }
        or file.name in {"Makefile", "Dockerfile"}
        or file.name.endswith(".Dockerfile")
    )


def closing(source: str, start: int, left: str, right: str) -> int:
    """Find a matching delimiter in masked source."""
    depth = 0
    for offset in range(start, len(source)):
        if source[offset] == left:
            depth += 1
        elif source[offset] == right:
            depth -= 1
            if depth == 0:
                return offset
    return len(source)


def config_enabled(name: str, value: str) -> bool:
    """Use watchfiles disable strings; Zero interval zero remains due now.
    Empty watchfiles settings use platform detection and remain candidates."""
    return name != "WATCHFILES_FORCE_POLLING" or value.lower() not in {
        "false",
        "disable",
        "disabled",
    }
