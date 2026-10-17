#!/usr/bin/env python3
"""SessionStart hook for Codex: put this checkout's CLAUDE.md in the session context.

Codex loads AGENTS.md, which only points at CLAUDE.md; this inserts the rules.
"""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path

# Codex 0.163 keeps ~10,000 characters of one hook's output and drops the middle
# (probe of 2026-10-17); each part stays under that, with room for its header.
PART_CHARS = 9_000


def rules_file(directory: Path) -> Path | None:
    """The CLAUDE.md of the checkout holding *directory*; None if absent or a link."""
    result = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    rules = Path(result.stdout.strip()) / "CLAUDE.md"
    # A symlink could print any file it points at (a `.env`) into the session.
    if result.returncode != 0 or rules.is_symlink() or not rules.is_file():
        return None
    return rules


def split_parts(text: str, limit: int = PART_CHARS) -> list[str]:
    """*text* in order, cut at `##` headings, or at lines in an oversized section."""
    pieces: list[str] = []
    for section in re.split(r"(?m)^(?=## )", text):
        while len(section) > limit:
            cut = section.rfind("\n", 0, limit) + 1 or limit
            pieces.append(section[:cut])
            section = section[cut:]
        pieces.append(section)
    parts: list[str] = []
    for piece in pieces:
        if parts and len(parts[-1]) + len(piece) <= limit:
            parts[-1] += piece
        elif piece:
            parts.append(piece)
    return parts


def rules_part(directory: Path, number: int, wired: int = 0) -> str | None:
    """Part *number* (from 1) of the rules with a header; None past the end.
    The last of *wired* hook parts names the file when the rules run past it."""
    rules = rules_file(directory)
    if rules is None:
        return None
    parts = split_parts(rules.read_text(encoding="utf-8"))
    if not 1 <= number <= len(parts):
        return None
    header = (
        f"Rules from {rules}, part {number} of {len(parts)}; they bind this session."
    )
    text = f"{header}\n\n{parts[number - 1]}"
    if number == wired < len(parts):
        text += f"\n\nThe rules continue past this part: read the rest of {rules} now."
    return text


def main() -> int:
    """Print one part as plain text, which Codex adds as developer context."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--part", type=int, default=1)
    parser.add_argument("--of", type=int, default=0, help="parts the hook config wires")
    args = parser.parse_args()
    context = rules_part(Path.cwd(), args.part, args.of)
    if context:
        print(context)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
