#!/usr/bin/env python3
"""Reject new recurring wait sites against the checked-in polling inventory."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "scripts/polling_policy.json"
SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".mjs",
    ".cjs",
    ".sh",
    ".toml",
    ".yaml",
    ".yml",
}
CATEGORIES = {
    "outstanding",
    "retry",
    "lease-expiry",
    "sampling",
    "event-batch",
    "recovery",
    "security",
    "blocking",
}


@dataclass(frozen=True, order=True)
class Site:
    """Identify a wait by its source owner, without depending on line numbers."""

    path: str
    symbol: str
    kind: str


def runtime_source(path: str) -> bool:
    """Scan shipped source and operational scripts, excluding test and task data."""
    parts = Path(path).parts
    if any(
        part in {"tests", "__tests__", "fixtures", "evals", "node_modules"}
        for part in parts
    ):
        return False
    if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", path):
        return False
    if not (
        Path(path).suffix in SUFFIXES or Path(path).name in {"Makefile", "Dockerfile"}
    ):
        return False
    return path.startswith(
        (
            "services/",
            "packages/",
            "cli/src/",
            "scripts/",
            "infra/",
            "images/",
            ".github/",
            ".githooks/",
            "web/",
            "landing/",
            "ramp-up/",
        )
    ) or path in {"mise.toml", "Makefile"}


def tracked_sources(root: Path) -> list[str]:
    """Read Git's inventory so ignored builds and dependencies never enter the scan."""
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return sorted(
        {
            path
            for path in result.stdout.decode().split("\0")
            if path and runtime_source(path) and (root / path).is_file()
        }
    )


def dotted(node: ast.AST) -> str:
    """Return a syntactic callable name without resolving dynamic imports."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}"
    return ""


class PythonSites(ast.NodeVisitor):
    """Find delayed loops, recurring scheduler declarations and embedded shell."""

    def __init__(self, path: str) -> None:
        """Start with a module owner and no active loop."""
        self.path = path
        self.owners: list[str] = []
        self.loops = 0
        self.sites: Counter[Site] = Counter()
        self.aliases: dict[str, str] = {}

    def add(self, kind: str, detail: str = "") -> None:
        """Count a site under its stable enclosing declaration."""
        symbol = ".".join(self.owners) or "<module>"
        self.sites[Site(self.path, symbol + detail, kind)] += 1

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Keep direct imports of timing primitives visible through aliases."""
        for alias in node.names:
            self.aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def visit_Import(self, node: ast.Import) -> None:
        """Keep module aliases such as asyncio as aio visible."""
        for alias in node.names:
            self.aliases[alias.asname or alias.name] = alias.name

    def named(
        self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        """Reset loop context when entering a separately invoked declaration."""
        old_loops = self.loops
        self.loops = 0
        self.owners.append(node.name)
        self.generic_visit(node)
        self.owners.pop()
        self.loops = old_loops

    visit_ClassDef = named
    visit_FunctionDef = named
    visit_AsyncFunctionDef = named

    def loop(self, node: ast.For | ast.AsyncFor | ast.While) -> None:
        """Include bounded loops; their retry or batch purpose needs an explicit row."""
        self.loops += 1
        self.generic_visit(node)
        self.loops -= 1

    visit_For = loop
    visit_AsyncFor = loop
    visit_While = loop

    def visit_Call(self, node: ast.Call) -> None:
        """Count loop waits and timer APIs; standalone deadlines do not recur."""
        name = dotted(node.func)
        first, dot, rest = name.partition(".")
        name = self.aliases.get(first, first) + (dot + rest if dot else "")
        tail = name.rsplit(".", 1)[-1]
        if self.loops and tail in {"sleep", "wait_for", "timeout", "timeout_at"}:
            self.add("loop-sleep" if tail == "sleep" else "loop-timeout")
        elif (
            self.loops
            and tail == "wait"
            and (
                (node.args and name != "asyncio.wait")
                or any(arg.arg == "timeout" for arg in node.keywords)
            )
        ):
            self.add("loop-timeout")
        if tail in {"call_later", "call_at", "Timer", "TimerHandle"}:
            self.add("scheduled-callback")
        if tail in {
            "Sweep",
            "ScheduleIntervalSpec",
            "ScheduleSpec",
            "CronTrigger",
            "IntervalTrigger",
        }:
            detail = (
                f"[{node.args[0].value}]"
                if node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                else ""
            )
            self.add("schedule", detail)
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        """Scan shell loops stored in Python script strings."""
        if isinstance(node.value, str):
            symbol = ".".join(self.owners) or "<module>"
            self.sites.update(shell_sites(self.path, node.value, symbol))


def shell_sites(path: str, source: str, symbol: str = "<shell>") -> Counter[Site]:
    """Find literal shell loop waits, including strings embedded in other files."""
    sites: Counter[Site] = Counter()
    depth = 0
    owner = symbol
    for line in source.splitlines():
        line = re.sub(r"#.*", "", line)
        function = re.match(r"\s*(?:function\s+)?([\w-]+)\s*\(\s*\)\s*\{", line)
        if function:
            owner = f"{symbol}.{function[1]}"
        for token in re.finditer(
            r"\b(?:while|until|for|select)\b[^;\n]*;\s*do\b|^\s*do\b|\bdone\b|\bsleep\b",
            line,
        ):
            word = token[0].strip()
            if word.endswith("do"):
                depth += 1
            elif word == "done":
                depth = max(0, depth - 1)
            elif depth:
                sites[Site(path, owner, "shell-loop-sleep")] += 1
        if line.strip() == "}" and not depth:
            owner = symbol
    return sites


def mask_javascript(source: str) -> str:
    """Mask comments and string bodies while preserving offsets and newlines."""
    pattern = (
        r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|"
        r'"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`'
    )
    return re.sub(pattern, lambda match: re.sub(r"[^\n]", " ", match[0]), source)


def closing(source: str, start: int, left: str, right: str) -> int:
    """Find a matching delimiter in masked JavaScript."""
    depth = 0
    for offset in range(start, len(source)):
        if source[offset] == left:
            depth += 1
        elif source[offset] == right:
            depth -= 1
            if depth == 0:
                return offset
    return len(source)


def javascript_owners(source: str) -> list[tuple[int, int, str]]:
    """Locate named functions, block arrows and methods for stable site ownership."""
    patterns = (
        r"\bfunction\s+([\w$]+)\s*(?:<[^{};]*>)?\s*\([^{};]*\)\s*(?::[^{};=]+)?\s*\{",
        r"\b(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s*)?(?:\([^{};]*\)|[\w$]+)\s*(?::[^{};=]+)?\s*=>\s*\{",
        r"\b([\w$]+)\s*\([^{};]*\)\s*(?::[^{};=]+)?\s*\{",
    )
    spans: dict[int, tuple[int, int, str]] = {}
    for pattern in patterns:
        for match in re.finditer(pattern, source):
            if match[1] in {"if", "for", "while", "switch", "catch", "with"}:
                continue
            start = match.end() - 1
            spans.setdefault(start, (start, closing(source, start, "{", "}"), match[1]))
    for match in re.finditer(
        r"\b(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s*)?(?:\([^{};]*\)|[\w$]+)\s*=>\s*(?!\s*\{)([^;\n]+)",
        source,
    ):
        spans.setdefault(match.start(), (match.start(), match.end(), match[1]))
    return list(spans.values())


def javascript_sites(path: str, source: str) -> Counter[Site]:
    """Find repeated timers and direct recursive timeouts outside the web lint scope."""
    masked = mask_javascript(source)
    owners = javascript_owners(masked)
    sites: Counter[Site] = Counter()
    loops = []
    for match in re.finditer(r"\b(?:while|for)\s*\(", masked):
        end = closing(masked, match.end() - 1, "(", ")")
        start = end + 1
        while start < len(masked) and masked[start].isspace():
            start += 1
        if start < len(masked) and masked[start] == "{":
            loops.append((start, closing(masked, start, "{", "}")))
    for match in re.finditer(r"\b(setInterval|setTimeout)\s*\(", masked):
        enclosing = sorted(
            (span for span in owners if span[0] < match.start() < span[1]), reverse=True
        )
        symbol = ".".join(span[2] for span in reversed(enclosing)) or "<module>"
        body = masked[match.end() : closing(masked, match.end() - 1, "(", ")")]
        recursive = any(
            re.search(rf"\b{re.escape(span[2])}\b", body) for span in enclosing
        )
        in_loop = any(start < match.start() < end for start, end in loops)
        if match[1] == "setInterval" or recursive or in_loop:
            kind = (
                "interval"
                if match[1] == "setInterval"
                else "recursive-timeout"
                if recursive
                else "loop-timeout"
            )
            sites[Site(path, symbol, kind)] += 1
    for match in re.finditer(r"\brefetchInterval\s*:\s*([^,}\n]+)", masked):
        if match[1].strip() not in {"false", "false as const", "0", "undefined"}:
            sites[Site(path, "<module>", "refetch-interval")] += 1
    return sites


def scan_source(path: str, source: str) -> Counter[Site]:
    """Collect candidate waits; purpose and exceptions live only in reviewed rows."""
    sites: Counter[Site] = Counter()
    suffix = Path(path).suffix
    if suffix == ".py":
        visitor = PythonSites(path)
        visitor.visit(ast.parse(source, filename=path))
        sites.update(visitor.sites)
    elif suffix in {".ts", ".tsx", ".js", ".mjs", ".cjs"}:
        sites.update(javascript_sites(path, source))
        for match in re.finditer(r"`((?:\\.|[^`\\])*)`", source):
            sites.update(shell_sites(path, match[1], "<embedded-shell>"))
    else:
        sites.update(shell_sites(path, source))
    for name in (
        "WATCHFILES_FORCE_POLLING",
        "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS",
        "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS",
    ):
        for match in re.finditer(
            rf"\b{re.escape(name)}\s*[:=]\s*['\"]?([^\s,'\";}}]+)", source
        ):
            if name != "WATCHFILES_FORCE_POLLING" or match[1].lower() not in {
                "false",
                "0",
                "no",
            }:
                sites[Site(path, name, "polling-config")] += 1
    return sites


def inventory(root: Path) -> Counter[Site]:
    """Scan tracked runtime inputs without deriving an allowance from Git HEAD."""
    sites: Counter[Site] = Counter()
    for path in tracked_sources(root):
        sites.update(scan_source(path, (root / path).read_text()))
    return sites


def read_policy(path: Path) -> dict[Site, dict[str, object]]:
    """Reject duplicate or unexplained inventory allowances."""
    payload = json.loads(path.read_text())
    if payload.get("version") != 1:
        raise ValueError("unsupported polling policy version")
    rows = {}
    for row in payload["sites"]:
        site = Site(row["path"], row["symbol"], row["kind"])
        if (
            site in rows
            or row["category"] not in CATEGORIES
            or not str(row["reason"]).strip()
            or type(row["count"]) is not int
            or row["count"] < 1
        ):
            raise ValueError(f"invalid polling policy row: {site}")
        if not runtime_source(site.path) or any(char in site.path for char in "*?["):
            raise ValueError(
                f"policy paths must name a scanned runtime file: {site.path}"
            )
        rows[site] = row
    return rows


def violations(
    sites: Counter[Site], policy: dict[Site, dict[str, object]]
) -> list[str]:
    """Reject new and increased sites; removed sites require their row to be retired."""
    errors = []
    for site in sorted(sites.keys() | policy.keys()):
        expected = int(str(policy[site]["count"])) if site in policy else 0
        actual = sites[site]
        if actual != expected:
            errors.append(
                f"{site.path}:{site.symbol} [{site.kind}]: "
                f"found {actual}, recorded {expected}"
            )
    return errors


def main() -> int:
    """Print an inventory for review or enforce the committed policy."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--inventory",
        action="store_true",
        help="print candidate counts; never writes the policy",
    )
    args = parser.parse_args()
    sites = inventory(ROOT)
    if args.inventory:
        print(
            json.dumps(
                [
                    dict(
                        path=site.path, symbol=site.symbol, kind=site.kind, count=count
                    )
                    for site, count in sorted(sites.items())
                ],
                indent=2,
            )
        )
        return 0
    errors = violations(sites, read_policy(POLICY))
    if errors:
        print("Polling inventory changed; remove the wait or review its policy row:")
        print("\n".join(errors))
        return 1
    print(
        f"Polling ratchet: {sum(sites.values())} candidate sites match the inventory."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
