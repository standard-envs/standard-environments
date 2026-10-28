"""Inspect anchored prose and edit complete HTML without exposing embedded image data."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path


class Blocks(HTMLParser):
    """Track anchored HTML spans while preserving the original source bytes."""

    def __init__(self, data: str) -> None:
        """Build element offsets and readable text from one complete document."""
        super().__init__(convert_charrefs=True)
        self.data = data
        self.lines = [0]
        self.lines.extend(match.end() for match in re.finditer("\n", data))
        self.stack: list[tuple[str, str | None, int]] = []
        self.blocks: dict[str, dict] = {}
        self.feed(data)

    def current_offset(self) -> int:
        """Convert the current parser position to an exact character offset."""
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Record anchored opening tags without modifying embedded data."""
        anchor = dict(attrs).get("id")
        start = self.current_offset()
        if anchor:
            self.blocks[anchor] = {"tag": tag, "start": start, "end": start + len(self.get_starttag_text()), "text": ""}
        if tag not in {"area", "br", "col", "hr", "img", "input", "link", "meta", "source", "wbr"}:
            self.stack.append((tag, anchor, start))

    def handle_endtag(self, tag: str) -> None:
        """Close the anchored span at the matching original closing tag."""
        end = self.data.find(">", self.current_offset()) + 1
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                for _, anchor, _ in self.stack[index:]:
                    if anchor:
                        self.blocks[anchor]["end"] = end
                self.stack = self.stack[:index]
                break

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Handle self-closing SVG/HTML elements without leaving open spans."""
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, value: str) -> None:
        """Index visible text under every anchored ancestor."""
        if any(tag in {"style", "script"} for tag, _, _ in self.stack):
            return
        for _, anchor, _ in self.stack:
            if anchor:
                self.blocks[anchor]["text"] += value


def main() -> None:
    """List/show blocks, apply one anchored literal edit or render an offline screenshot."""
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["list", "show", "replace", "render"])
    parser.add_argument("html", type=Path)
    parser.add_argument("--anchor")
    parser.add_argument("--before", type=Path)
    parser.add_argument("--after", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=1100)
    args = parser.parse_args()
    if args.action == "render":
        if not args.output:
            parser.error("render requires --output screenshot.png")
        cache = Path.home() / ".cache" / "ge-writing-evals" / "browser-proofs"
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="chromium-", dir=cache) as temporary:
            profile = Path(temporary)
            subprocess.run(
                [
                    "chromium",
                    "--headless",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-background-networking",
                    "--host-resolver-rules=MAP * ~NOTFOUND",
                    "--hide-scrollbars",
                    f"--user-data-dir={profile / 'profile'}",
                    f"--disk-cache-dir={profile / 'cache'}",
                    f"--crash-dumps-dir={profile / 'crashes'}",
                    f"--window-size={args.width},{args.height}",
                    f"--screenshot={args.output.resolve()}",
                    args.html.resolve().as_uri(),
                ],
                env={**os.environ, "TMPDIR": temporary, "TMP": temporary, "TEMP": temporary},
                check=True,
                timeout=90,
                capture_output=True,
            )
        print(args.output)
        return
    data = args.html.read_text()
    document = Blocks(data)
    if args.action == "list":
        print(
            json.dumps(
                [
                    {**{"id": anchor, "tag": block["tag"]}, "text": " ".join(block["text"].split())[:500]}
                    for anchor, block in document.blocks.items()
                ],
                indent=2,
            )
        )
        return
    if args.anchor not in document.blocks:
        parser.error("--anchor must name an existing stable element ID")
    block = document.blocks[args.anchor]
    snippet = data[block["start"] : block["end"]]
    if args.action == "show":
        print(re.sub(r"data:image/[^\s\"']+", "[opaque embedded image preserved in HTML]", snippet))
        return
    if not args.before or not args.after:
        parser.error("replace requires --before and --after UTF-8 files")
    before, after = args.before.read_text(), args.after.read_text()
    if not before or snippet.count(before) != 1:
        raise ValueError("Before text must match exactly once inside the anchored block")
    changed = snippet.replace(before, after, 1)
    (args.output or args.html).write_text(data[: block["start"]] + changed + data[block["end"] :])


if __name__ == "__main__":
    main()
