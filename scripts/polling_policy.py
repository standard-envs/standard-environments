#!/usr/bin/env python3
"""Reject new recurring wait sites against the checked-in polling inventory."""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import re
import subprocess
import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

# The shared classifier and its imports use the standard library; importing the gate
# neither runs it nor acquires the suite lock.
try:
    from run_touched_tests import polling_runtime_source as runtime_source
except ModuleNotFoundError:
    from scripts.run_touched_tests import polling_runtime_source as runtime_source

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "scripts/polling_policy.json"
CONFIG_NAMES = (
    "WATCHFILES_FORCE_POLLING",
    "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS",
    "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS",
    "pollInterval",
)
JAVASCRIPT_SUFFIXES = {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"}
JAVASCRIPT_PARAMETERS = r"\((?:[^(){};]|\([^(){};]*\)|\{[^{};]*\})*\)"
JAVASCRIPT_MASK_PATTERN = (
    r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\\n])*'|"
    r'"(?:\\.|[^"\\\n])*"|'
    r"(?<==)[ \t]*/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\[\n])+/[a-z]*"
)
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
type JavaScriptOwner = tuple[int, int, str, tuple[str, ...]]


@dataclass(frozen=True, order=True)
class Site:
    """Identify a wait by its source owner, without depending on line numbers."""

    path: str
    symbol: str
    kind: str


def tracked_sources(root: Path) -> list[str]:
    """Read Git's inventory so ignored builds and dependencies never enter the scan."""
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return sorted(
        {
            path
            for path in result.stdout.decode().split("\0")
            if path and runtime_source(path, root=root) and (root / path).is_file()
        }
    )


def dotted(node: ast.AST) -> str:
    """Return a syntactic callable name without resolving dynamic imports."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}"
    return ""


def function_bindings(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[set[str], set[str]]:
    """Find function-local names and explicit globals without entering nested scopes."""
    local = {
        arg.arg
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
    }
    local.update(arg.arg for arg in (node.args.vararg, node.args.kwarg) if arg)
    declared: set[str] = set()
    global_names: set[str] = set()

    class Bindings(ast.NodeVisitor):
        """Collect bindings that Python assigns to this function's scope."""

        def visit_Name(self, value: ast.Name) -> None:
            """Record assignment and deletion targets."""
            if isinstance(value.ctx, (ast.Store, ast.Del)):
                local.add(value.id)

        def visit_Import(self, value: ast.Import) -> None:
            """Record local module import names."""
            local.update(
                alias.asname or alias.name.split(".")[0] for alias in value.names
            )

        def visit_ImportFrom(self, value: ast.ImportFrom) -> None:
            """Record local imported names."""
            local.update(alias.asname or alias.name for alias in value.names)

        def visit_Global(self, value: ast.Global) -> None:
            """Keep explicit global names in module scope."""
            global_names.update(value.names)
            declared.update(value.names)

        def visit_Nonlocal(self, value: ast.Nonlocal) -> None:
            """Keep explicit nonlocal names in their enclosing scope."""
            declared.update(value.names)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            """Bind a nested function without reading its body."""
            local.add(node.name)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            """Bind a nested async function without reading its body."""
            local.add(node.name)

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            """Bind a nested class without reading its body."""
            local.add(node.name)

        def visit_Lambda(self, value: ast.Lambda) -> None:
            """Leave lambda bindings in their own scope."""

        def visit_ExceptHandler(self, value: ast.ExceptHandler) -> None:
            """Record an exception target and visit its body."""
            if value.name:
                local.add(value.name)
            self.generic_visit(value)

        def visit_comprehension(self, value: ast.comprehension) -> None:
            """Comprehension targets have their own scope."""
            self.visit(value.iter)
            for condition in value.ifs:
                self.visit(condition)

    visitor = Bindings()
    for statement in node.body:
        visitor.visit(statement)
    return local - declared, global_names


class PythonSites(ast.NodeVisitor):
    """Find delayed loops, recurring scheduler declarations and embedded shell."""

    def __init__(self, path: str) -> None:
        """Start with a module owner and no active loop."""
        self.path = path
        self.owners: list[str] = []
        self.loops = 0
        self.sites: Counter[Site] = Counter()
        self.aliases: dict[str, str] = {}
        self.module_aliases: dict[str, str] = {}
        self.shadowed: set[str] = set()
        self.docstrings: set[ast.Constant] = set()

    def visit_Module(self, node: ast.Module) -> None:
        """Keep usage examples in declaration docstrings out of embedded shell scans."""
        for statement in node.body:
            if isinstance(statement, ast.Import):
                for alias in statement.names:
                    self.module_aliases[alias.asname or alias.name.split(".")[0]] = (
                        alias.name
                    )
            elif isinstance(statement, ast.ImportFrom):
                for alias in statement.names:
                    self.module_aliases[alias.asname or alias.name] = (
                        f"{statement.module}.{alias.name}"
                    )
        for declaration in ast.walk(node):
            if (
                isinstance(
                    declaration,
                    (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
                )
                and declaration.body
            ):
                first = declaration.body[0]
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    self.docstrings.add(first.value)
        self.generic_visit(node)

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
        """Keep class evaluation in scope; reset separately invoked function bodies."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.visit(node.args)
            for expression in (*node.decorator_list, node.returns):
                if expression is not None:
                    self.visit(expression)
        old_loops = self.loops
        old_aliases = self.aliases
        old_shadowed = self.shadowed
        if not isinstance(node, ast.ClassDef):
            self.loops = 0
            local, global_names = function_bindings(node)
            self.aliases = {
                name: target
                for name, target in self.module_aliases.items()
                if name not in self.shadowed or name in global_names
            } | self.aliases
            for name in local:
                self.aliases.pop(name, None)
            for name in global_names:
                if name in self.module_aliases:
                    self.aliases[name] = self.module_aliases[name]
            self.shadowed = (self.shadowed | local) - global_names
        self.owners.append(node.name)
        if isinstance(node, ast.ClassDef):
            self.generic_visit(node)
        else:
            for statement in node.body:
                self.visit(statement)
        self.owners.pop()
        self.loops = old_loops
        self.aliases = old_aliases
        self.shadowed = old_shadowed

    visit_ClassDef = named
    visit_FunctionDef = named
    visit_AsyncFunctionDef = named

    def visit_Lambda(self, node: ast.Lambda) -> None:
        """Keep defaults in the enclosing scope and reset only the lambda body."""
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        old_loops = self.loops
        old_aliases = self.aliases
        old_shadowed = self.shadowed
        local = {
            arg.arg
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        }
        local.update(arg.arg for arg in (node.args.vararg, node.args.kwarg) if arg)
        self.aliases = {
            name: value for name, value in self.aliases.items() if name not in local
        }
        self.shadowed = self.shadowed | local
        self.loops = 0
        self.visit(node.body)
        self.loops = old_loops
        self.aliases = old_aliases
        self.shadowed = old_shadowed

    def loop(self, node: ast.For | ast.AsyncFor | ast.While) -> None:
        """Visit one-shot iterable and completion waits in their enclosing scope."""
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self.visit(node.iter)
        self.loops += 1
        self.visit(node.test if isinstance(node, ast.While) else node.target)
        for statement in node.body:
            self.visit(statement)
        self.loops -= 1
        for statement in node.orelse:
            self.visit(statement)

    visit_For = loop
    visit_AsyncFor = loop
    visit_While = loop

    def comprehension(
        self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
    ) -> None:
        """Count bodies and filters after evaluating the outer iterable once."""
        self.visit(node.generators[0].iter)
        self.loops += 1
        for index, generator in enumerate(node.generators):
            if index:
                self.visit(generator.iter)
            for condition in generator.ifs:
                self.visit(condition)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.loops -= 1

    visit_ListComp = comprehension
    visit_SetComp = comprehension
    visit_DictComp = comprehension
    visit_GeneratorExp = comprehension

    def visit_Call(self, node: ast.Call) -> None:
        """Count loop waits and timer APIs; standalone deadlines do not recur."""
        name = dotted(node.func)
        first, dot, rest = name.partition(".")
        name = self.aliases.get(first, first) + (dot + rest if dot else "")
        tail = name.rsplit(".", 1)[-1]
        if self.loops and tail == "sleep":
            self.add("loop-sleep")
        elif self.loops and (
            (
                tail in {"wait_for", "timeout", "timeout_at"}
                and timed_argument(
                    node,
                    1 if tail == "wait_for" else 0,
                    {"timeout": "delay", "timeout_at": "when"}.get(tail, "timeout"),
                )
            )
            or (
                tail == "wait"
                and timed_argument(node, 0 if name != "asyncio.wait" else None)
            )
        ):
            self.add("loop-timeout")
        if tail in {"call_later", "call_at", "Timer", "TimerHandle"}:
            callback = (
                node.args[1]
                if len(node.args) > 1
                else next(
                    (
                        arg.value
                        for arg in node.keywords
                        if arg.arg in {"callback", "function"}
                    ),
                    None,
                )
            )
            owner = self.owners[-1] if self.owners else ""
            recursive = bool(
                owner
                and callback is not None
                and dotted(callback).rsplit(".", 1)[-1] == owner
            )
            if self.loops or recursive:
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
        if isinstance(node.value, str) and node not in self.docstrings:
            symbol = ".".join(self.owners) or "<module>"
            self.sites.update(shell_sites(self.path, node.value, symbol))

    def config(self, key: ast.AST, value: ast.AST) -> None:
        """Count named settings in assignments and dictionary construction."""
        if isinstance(key, ast.Subscript):
            key = key.slice
        name = (
            key.id
            if isinstance(key, ast.Name)
            else key.value
            if isinstance(key, ast.Constant)
            else None
        )
        if (
            isinstance(name, str)
            and name in CONFIG_NAMES
            and config_enabled(name, ast.unparse(value).strip("'\""))
        ):
            self.sites[Site(self.path, name, "polling-config")] += 1

    def visit_Assign(self, node: ast.Assign) -> None:
        """Inspect assignment targets without treating text literals as settings."""
        for target in node.targets:
            self.config(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        """Inspect annotated assignments with values."""
        if node.value is not None:
            self.config(node.target, node.value)
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        """Inspect configuration dictionary keys and values."""
        for key, value in zip(node.keys, node.values, strict=True):
            if key is not None:
                self.config(key, value)
        self.generic_visit(node)


def timed_argument(node: ast.Call, position: int | None, name: str = "timeout") -> bool:
    """Literal None disables a timeout; dynamic expressions remain candidates."""
    value = next(
        (arg.value for arg in node.keywords if arg.arg == name),
        node.args[position]
        if position is not None and len(node.args) > position
        else None,
    )
    return value is not None and not (
        isinstance(value, ast.Constant) and value.value is None
    )


def mask_shell(source: str) -> str:
    """Mask quoted data and comments while retaining `$()` command substitutions."""
    masked = ["\n" if char == "\n" else " " for char in source]
    quote = ""
    parentheses = 0
    contexts: list[tuple[str, int]] = []
    offset = 0
    while offset < len(source):
        char = source[offset]
        if quote == "'":
            if char == quote:
                quote = ""
        elif char == "\\":
            if not quote and offset + 1 < len(source) and source[offset + 1] != "\n":
                masked[offset : offset + 2] = "__"
            offset += 2
            continue
        elif source.startswith("$((", offset):
            end, depth = offset + 3, 2
            while end < len(source) and depth:
                if source.startswith("$(", end) and not source.startswith("$((", end):
                    stop = closing(source, end + 1, "(", ")")
                    masked[end : stop + 1] = mask_shell(source[end : stop + 1])
                    end = stop + 1
                    continue
                depth += (source[end] == "(") - (source[end] == ")")
                end += 1
            offset = end
            continue
        elif source.startswith("$(", offset):
            masked[offset : offset + 2] = "$("
            contexts.append((quote, parentheses))
            quote, parentheses = "", 1
            offset += 2
            continue
        elif quote:
            if char == quote:
                quote = ""
        elif char in {"'", '"'}:
            quote = char
        # Parameter operators such as `${value#prefix}` are not comment starts.
        elif char == "#" and (offset == 0 or source[offset - 1] in " \t\r\n;()&|"):
            end = source.find("\n", offset)
            offset = len(source) if end == -1 else end
            continue
        else:
            masked[offset] = char
            if contexts and char in {"(", ")"}:
                parentheses += 1 if char == "(" else -1
                if not parentheses:
                    quote, parentheses = contexts.pop()
        offset += 1
    return "".join(masked)


def shell_sites(path: str, source: str, symbol: str = "<shell>") -> Counter[Site]:
    """Find literal shell loop waits, including strings embedded in other files."""
    sites: Counter[Site] = Counter()
    depth = 0
    owner = symbol
    chunks = [[source]]
    if Path(path).suffix in {".yaml", ".yml"}:
        chunks = []
        block_indent: int | None = None
        for line in source.splitlines(keepends=True):
            indent = len(line) - len(line.lstrip())
            if block_indent is None or (line.strip() and indent <= block_indent):
                chunks.append([])
                block_indent = (
                    indent
                    if re.fullmatch(
                        r"\s*(?:-\s*)?[\w-]+:\s*\|[+-]?(?:\s+#.*)?\s*", line
                    )
                    else None
                )
            chunks[-1].append(line)
    shell = "".join(mask_shell("".join(chunk)) for chunk in chunks)
    while function := re.search(r"\b(?:function\s+)?([\w-]+)\s*\(\s*\)\s*\{", shell):
        start = function.end() - 1
        end = closing(shell, start, "{", "}")
        if end == len(shell):
            break
        sites.update(
            shell_sites(path, shell[start + 1 : end], f"{symbol}.{function[1]}")
        )
        shell = (
            shell[: function.start()]
            + re.sub(r"[^\n]", " ", shell[function.start() : end + 1])
            + shell[end + 1 :]
        )
    for line in shell.splitlines():
        command = True
        command_options = False
        for token in re.finditer(
            r"(for\s*\(\([^\n]*?\)\)\s*;?\s*do\b|"
            r"\b(?:while|until|for|select)\b[^;\n]*;\s*do\b|"
            r"\bdo\b)|\b(?:done|sleep)\b|[;&|(){}]|[^\s;&|()]+",
            line,
        ):
            word = token[0].strip()
            if word in {";", "&", "|", "(", ")", "{", "}"}:
                command = True
                command_options = False
                continue
            if not command:
                continue
            if command_options and word in {"-v", "-V"}:
                command = False
                continue
            if word == "command":
                command_options = True
            elif not word.startswith("-"):
                command_options = False
            command = (
                bool(token[1])
                or word in {"then", "else", "command", "env", "time"}
                or word.startswith("-")
                or bool(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*=.*", word))
            )
            if token[1]:
                depth += 1
                if re.match(r"(?:while|until)\s+(?:/[^\s;]*/)?sleep(?:\s|;)", word):
                    sites[Site(path, owner, "shell-loop-sleep")] += 1
            elif word == "done":
                depth = max(0, depth - 1)
            elif word.rsplit("/", 1)[-1] == "sleep" and depth:
                sites[Site(path, owner, "shell-loop-sleep")] += 1
    return sites


def mask_template_text(source: str) -> str:
    """Mask template text while retaining executable interpolation expressions."""
    masked = list(source)
    token = re.compile(JAVASCRIPT_MASK_PATTERN + r"|`")

    def blank(start: int, end: int) -> None:
        """Preserve offsets and newlines while hiding literal characters."""
        for offset in range(start, end):
            if source[offset] != "\n":
                masked[offset] = " "

    def expression(offset: int) -> int:
        """Keep code until the matching interpolation brace."""
        depth = 1
        while offset < len(source):
            match = token.match(source, offset)
            if match:
                offset = template(offset) if match[0] == "`" else match.end()
            elif source[offset] == "{":
                depth += 1
                offset += 1
            elif source[offset] == "}":
                depth -= 1
                if depth == 0:
                    blank(offset, offset + 1)
                    return offset + 1
                offset += 1
            else:
                offset += 1
        return offset

    def template(offset: int) -> int:
        """Hide literal spans and recursively keep nested expressions."""
        blank(offset, offset + 1)
        offset += 1
        while offset < len(source):
            if source[offset] == "\\":
                end = min(offset + 2, len(source))
                blank(offset, end)
                offset = end
            elif source[offset] == "`":
                blank(offset, offset + 1)
                return offset + 1
            elif source.startswith("${", offset):
                blank(offset, offset + 2)
                offset = expression(offset + 2)
            else:
                blank(offset, offset + 1)
                offset += 1
        return offset

    offset = 0
    while match := token.search(source, offset):
        offset = template(match.start()) if match[0] == "`" else match.end()
    return "".join(masked)


def mask_javascript(source: str, *, strings: bool = True) -> str:
    """Mask comments and string bodies while preserving offsets and newlines."""
    pattern = JAVASCRIPT_MASK_PATTERN + r"|`(?:\\.|[^`\\])*`"

    def masked(match: re.Match[str]) -> str:
        """Keep actual quoted setting keys while masking example string values."""
        text = match[0]
        if not text.lstrip().startswith("/"):
            if not strings:
                return text
            if (
                text[0] in {"'", '"'}
                and text[1:-1] in {"refetchInterval", *CONFIG_NAMES}
                and source[match.end() :].lstrip().startswith(":")
            ):
                return " " + text[1:-1] + " "
        return re.sub(r"[^\n]", " ", text)

    code = mask_template_text(source) if strings else source
    return re.sub(pattern, masked, code)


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


def mask_types(source: str, code: str) -> str:
    """Mask simple TypeScript interface and object type declaration bodies."""
    pattern = (
        r"\b(?:interface\s+[\w$]+(?:\s+extends\s+[\w$.,\s]+)?|"
        r"type\s+[\w$]+\s*=)\s*\{"
    )
    for match in list(re.finditer(pattern, code)):
        end = closing(code, match.end() - 1, "{", "}")
        if end < len(code):
            source = (
                source[: match.start()]
                + re.sub(r"[^\n]", " ", source[match.start() : end + 1])
                + source[end + 1 :]
            )
    return source


def javascript_owners(source: str) -> list[JavaScriptOwner]:
    """Locate named functions, block arrows and methods for stable site ownership."""
    parameters = JAVASCRIPT_PARAMETERS
    patterns = (
        r"\b(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s*)?function(?:\s+([\w$]+))?\s*"
        + parameters
        + r"\s*(?::[^{};=]+)?\s*\{",
        r"\bfunction\s+([\w$]+)\s*(?:<[^{};]*>)?\s*"
        + parameters
        + r"\s*(?::[^{};=]+)?\s*\{",
        r"\b(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s*)?(?:"
        + parameters
        + r"|[\w$]+)\s*(?::[^{};=]+)?\s*=>\s*\{",
        r"\b([\w$]+)\s*" + parameters + r"\s*(?::[^{};=]+)?\s*\{",
    )
    spans: dict[int, JavaScriptOwner] = {}
    for pattern in patterns:
        for match in re.finditer(pattern, source):
            if match[1] in {
                "if",
                "for",
                "await",
                "while",
                "switch",
                "catch",
                "with",
                "function",
            }:
                continue
            start = match.end() - 1
            names = tuple(name for name in match.groups() if name)
            spans.setdefault(
                start, (start, closing(source, start, "{", "}"), match[1], names)
            )
    for match in re.finditer(
        r"\b(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s*)?(?:"
        + parameters
        + r"|[\w$]+)\s*=>\s*(?!\s*\{)([^;\n]+)",
        source,
    ):
        spans.setdefault(
            match.start(), (match.start(), match.end(), match[1], (match[1],))
        )
    return list(spans.values())


def javascript_sites(path: str, source: str) -> Counter[Site]:
    """Find repeated timers and direct recursive timeouts outside the web lint scope."""
    code = mask_javascript(source)
    masked = mask_types(code, code)
    owners = javascript_owners(masked)
    sites: Counter[Site] = Counter()
    callbacks = []
    for match in re.finditer(
        r"(?:" + JAVASCRIPT_PARAMETERS + r"|[\w$]+)\s*=>\s*\{", masked
    ):
        start = match.end() - 1
        if not re.search(
            r"\bnew\s+Promise\s*\(\s*(?:async\s+)?$", masked[: match.start()]
        ):
            callbacks.append((start, closing(masked, start, "{", "}")))
    for match in re.finditer(
        r"\bfunction\s*" + JAVASCRIPT_PARAMETERS + r"\s*\{", masked
    ):
        start = match.end() - 1
        end = closing(masked, start, "{", "}")
        if not re.match(r"\s*\)?\s*\(", masked[end + 1 :]) and not re.search(
            r"\bnew\s+Promise\s*\(\s*(?:async\s+)?$", masked[: match.start()]
        ):
            callbacks.append((start, end))
    loops = []
    for match in re.finditer(r"\b(?:while|for(?:\s+await)?)\s*\(", masked):
        end = closing(masked, match.end() - 1, "(", ")")
        start = end + 1
        while start < len(masked) and masked[start].isspace():
            start += 1
        if start < len(masked) and masked[start] == "{":
            loops.append((start, closing(masked, start, "{", "}")))
    for match in re.finditer(r"\bdo\s*\{", masked):
        start = match.end() - 1
        loops.append((start, closing(masked, start, "{", "}")))
    for match in re.finditer(r"\b(setInterval|setTimeout|sleep)\s*\(", masked):
        enclosing = sorted(
            (span for span in owners if span[0] < match.start() < span[1]), reverse=True
        )
        symbol = ".".join(span[2] for span in reversed(enclosing)) or "<module>"
        body = masked[match.end() : closing(masked, match.end() - 1, "(", ")")]
        callback = first_javascript_argument(body)
        recursive = any(
            callback in {name, f"this.{name}"}
            or re.search(rf"(?<![\w$.])(?:this\.)?{re.escape(name)}\s*\(", callback)
            for span in enclosing
            for name in span[3]
        )
        owner_start = max(
            [span[0] for span in enclosing]
            + [start for start, end in callbacks if start < match.start() < end],
            default=-1,
        )
        in_loop = any(owner_start < start < match.start() < end for start, end in loops)
        if match[1] == "sleep":
            if in_loop:
                sites[Site(path, symbol, "loop-sleep")] += 1
        elif match[1] == "setInterval" or recursive or in_loop:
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


def first_javascript_argument(source: str) -> str:
    """Extract the callback expression from a timer call with masked strings."""
    depth = 0
    for offset, char in enumerate(source):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and not depth:
            return source[:offset].strip()
    return source.strip()


def toml_commands(source: str) -> list[str]:
    """Decode task-table and component run commands before scanning shell syntax."""
    try:
        config = tomllib.loads(source)
    except tomllib.TOMLDecodeError:
        return [source]
    values = [config.get("run")]
    tasks = config.get("tasks", {})
    if isinstance(tasks, dict):
        values.extend(
            task.get("run") if isinstance(task, dict) else task
            for task in tasks.values()
        )
    return [
        command
        for value in values
        for command in (value if isinstance(value, list) else [value])
        if isinstance(command, str)
    ]


def yaml_run_commands(source: str) -> str:
    """Decode workflow run values and Compose shell command arrays."""
    lines = []
    for line in source.splitlines(keepends=True):
        command = re.fullmatch(
            r"\s*command:\s*\[\s*['\"]?(?:/bin/)?(?:ba)?sh['\"]?\s*,\s*"
            r"['\"]?-c['\"]?\s*,\s*('(?:''|[^'])*'|\"(?:\\.|[^\"\\])*\")\s*\]\s*\n?",
            line,
        )
        if command:
            value = command[1]
            if value.startswith("'"):
                lines.append(value[1:-1].replace("''", "'") + "\n")
            else:
                with contextlib.suppress(json.JSONDecodeError):
                    lines.append(json.loads(value) + "\n")
            continue
        match = re.fullmatch(r"\s*(?:-\s*)?run:\s*(.+?)\s*\n?", line)
        if match and not match[1].startswith(("|", ">")):
            value = match[1].strip()
            double = re.match(r'"(?:\\.|[^"\\])*"', value)
            single = re.match(r"'(?:''|[^'])*'", value)
            if double:
                with contextlib.suppress(json.JSONDecodeError):
                    value = json.loads(double[0])
            elif single:
                value = single[0][1:-1].replace("''", "'")
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0]
            lines.append(value + "\n")
        else:
            lines.append(line)
    return "".join(lines)


def deployment_sites(path: str, source: str) -> Counter[Site]:
    """Record systemd repeating timers and Compose health probes with their cadence."""
    sites: Counter[Site] = Counter()
    if path.endswith(".timer"):
        in_timer = False
        for line in source.splitlines():
            if line.strip().startswith("["):
                in_timer = line.strip() == "[Timer]"
            match = re.fullmatch(
                r"\s*(OnUnitActiveSec|OnUnitInactiveSec|OnCalendar)\s*=\s*([^#;]+?)\s*",
                line,
            )
            if in_timer and match:
                sites[Site(path, f"{match[1]}[{match[2]}]", "schedule")] += 1
        return sites
    if not re.search(r"(?:^|/)(?:docker-)?compose[^/]*\.ya?ml$", path):
        return sites
    lines = source.splitlines()
    for index, line in enumerate(lines):
        match = re.fullmatch(r"(\s*)healthcheck:\s*(?:#.*)?", line)
        if not match:
            continue
        indent = len(match[1])
        body = []
        for item in lines[index + 1 :]:
            if item.strip() and len(item) - len(item.lstrip()) <= indent:
                break
            body.append(item)
        fields = {}
        for offset, item in enumerate(body):
            field = re.fullmatch(r"\s*(test|interval|disable):\s*(.*?)\s*", item)
            if field:
                fields[field[1]] = field[2]
                if field[1] == "test" and not field[2]:
                    entries = []
                    field_indent = len(item) - len(item.lstrip())
                    for following in body[offset + 1 :]:
                        entry = re.fullmatch(r"\s*-\s+(.+?)\s*", following)
                        if (
                            not entry
                            or len(following) - len(following.lstrip()) < field_indent
                        ):
                            break
                        entries.append(entry[1])
                    if entries:
                        fields["test"] = "[" + ", ".join(entries) + "]"
        test = fields.get("test", "")
        disabled = re.fullmatch(r"true(?:\s*#.*)?", fields.get("disable", ""), re.I)
        none = re.fullmatch(r"\[\s*(['\"]?)NONE\1\s*\](?:\s*#.*)?", test, re.I)
        if test and not disabled and not none:
            symbol = f"healthcheck[{fields.get('interval', '30s')};{test}]"
            sites[Site(path, symbol, "healthcheck")] += 1
    return sites


def astro_code(source: str) -> str:
    """Extract Astro frontmatter and script blocks, preserving source offsets."""
    masked = ["\n" if char == "\n" else " " for char in source]
    frontmatter = re.match(r"\A---[^\S\n]*\n([\s\S]*?)\n---", source)
    if frontmatter:
        masked[frontmatter.start(1) : frontmatter.end(1)] = frontmatter[1]
    pattern = r"<!--[\s\S]*?-->|<script\b[^>]*>([\s\S]*?)</script\s*>"
    for match in re.finditer(
        pattern, source[frontmatter.end() if frontmatter else 0 :], re.IGNORECASE
    ):
        if match[1] is not None:
            offset = frontmatter.end() if frontmatter else 0
            masked[offset + match.start(1) : offset + match.end(1)] = match[1]
    return "".join(masked)


def terraform_sites(path: str, source: str) -> Counter[Site]:
    """Count Cloud Scheduler resources by name and declared cadence."""
    sites: Counter[Site] = Counter()
    code = re.sub(r"#[^\n]*", lambda m: " " * len(m[0]), mask_javascript(source))
    for resource in re.finditer(
        r'\bresource\s+"google_cloud_scheduler_job"\s+"([\w-]+)"\s*\{', source
    ):
        if code[resource.start() : resource.start() + len("resource")] != "resource":
            continue
        end = closing(code, resource.end() - 1, "{", "}")
        body = source[resource.end() : end]
        for cadence in re.finditer(r'\bschedule\s*=\s*("[^"\n]*"|[^\n#}]+)', body):
            offset = resource.end() + cadence.start()
            if code[offset : offset + len("schedule")] != "schedule":
                continue
            value = cadence[1].strip().strip('"')
            sites[
                Site(
                    path,
                    f"google_cloud_scheduler_job.{resource[1]}[{value}]",
                    "schedule",
                )
            ] += 1
    return sites


def scan_source(path: str, source: str) -> Counter[Site]:
    """Collect candidate waits; purpose and exceptions live only in reviewed rows."""
    # The syntax scanners return the same Site counts into one reviewed inventory.
    sites: Counter[Site] = Counter()
    suffix = Path(path).suffix
    if suffix == ".py":
        visitor = PythonSites(path)
        visitor.visit(ast.parse(source, filename=path))
        sites.update(visitor.sites)
        return sites
    elif suffix in JAVASCRIPT_SUFFIXES or suffix == ".astro":
        if suffix == ".astro":
            source = astro_code(source)
        sites.update(javascript_sites(path, source))
        for match in re.finditer(
            r"`((?:\\.|[^`\\])*)`", mask_javascript(source, strings=False)
        ):
            sites.update(shell_sites(path, match[1], "<embedded-shell>"))
    elif suffix == ".toml":
        for command in toml_commands(source):
            sites.update(shell_sites(path, command))
    elif suffix in {".yaml", ".yml"}:
        sites.update(shell_sites(path, yaml_run_commands(source)))
        sites.update(deployment_sites(path, source))
    elif suffix == ".tf":
        sites.update(terraform_sites(path, source))
        sites.update(shell_sites(path, source))
    elif suffix == ".timer":
        sites.update(deployment_sites(path, source))
    elif Path(path).name == "Dockerfile" or Path(path).name.endswith(".Dockerfile"):
        source = re.sub(r"\\\s*\n", " ", source)
        for line in source.splitlines():
            instruction = re.match(
                r"\s*(?:RUN|CMD|ENTRYPOINT)\s+(?!\[)(.*)", line, re.I
            )
            if instruction:
                sites.update(shell_sites(path, instruction[1]))
    else:
        sites.update(shell_sites(path, source))
    javascript = suffix in JAVASCRIPT_SUFFIXES or suffix == ".astro"
    config_source = yaml_run_commands(source) if suffix in {".yaml", ".yml"} else source
    if suffix == ".toml":
        commands = toml_commands(source)
        if commands != [source]:
            config_source += "\n" + "\n".join(commands)
    config = configuration_source(config_source, javascript=javascript)
    code = mask_javascript(source) if javascript else config
    if suffix in {".yaml", ".yml", ".toml", ".tf"}:
        code = mask_configuration_strings(config)
    elif suffix == ".sh" or not suffix:
        code = mask_shell(config)
    if javascript:
        config = mask_types(config, code)
        code = mask_types(code, code)
    for name in CONFIG_NAMES:
        for match in re.finditer(
            rf"\b{re.escape(name)}['\"]?\s*(?::|=(?!=))\s*['\"]?([^\s,'\";}}]+)", config
        ):
            if code[
                match.start() : match.start() + len(name)
            ] == name and config_enabled(name, match[1]):
                sites[Site(path, name, "polling-config")] += 1
        for match in re.finditer(
            rf"\bname:\s*['\"]?{re.escape(name)}['\"]?\s*\n\s*value:\s*['\"]?([^\s,'\";}}]+)",
            config,
        ):
            if code[match.start() : match.start() + 5] == "name:" and config_enabled(
                name, match[1]
            ):
                sites[Site(path, name, "polling-config")] += 1
        for match in re.finditer(
            rf"(?im)^\s*ENV\s+{re.escape(name)}\s+['\"]?([^\s,'\";}}]+)", config
        ):
            if config_enabled(name, match[1]):
                sites[Site(path, name, "polling-config")] += 1
    return sites


def configuration_source(source: str, *, javascript: bool) -> str:
    """Ignore comments while retaining quoted deployment values."""
    if javascript:
        return mask_javascript(source, strings=False)
    return re.sub(
        r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|#[^\n]*",
        lambda match: (
            re.sub(r"[^\n]", " ", match[0]) if match[0].startswith("#") else match[0]
        ),
        source,
    )


def mask_configuration_strings(source: str) -> str:
    """Mask quoted examples while retaining quoted configuration keys."""

    def masked(match: re.Match[str]) -> str:
        """Keep a literal setting key visible at its original offset."""
        text = match[0]
        if text.startswith(("'''", '"""')):
            return re.sub(r"[^\n]", " ", text)
        if text[1:-1] in CONFIG_NAMES and source[match.end() :].lstrip().startswith(
            (":", "=")
        ):
            return " " + text[1:-1] + " "
        return mask_shell(text)

    return re.sub(
        r"(?<![\w])(?:'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|"
        r"'(?:''|[^'\n])*'|\"(?:\\.|[^\"\\\n])*\")",
        masked,
        source,
    )


def config_enabled(name: str, value: str) -> bool:
    """Zero env options default to 300 s; text undefined is invalid.
    A numeric zero is due now; constructor-level undefined is a separate API."""
    return name != "WATCHFILES_FORCE_POLLING" or value.lower() not in {
        "false",
        "0",
        "no",
    }


def inventory(root: Path) -> Counter[Site]:
    """Scan tracked runtime inputs without deriving an allowance from Git HEAD."""
    # The push gate snapshots a dirty checkout at its outbound SHA before this scan.
    sites: Counter[Site] = Counter()
    for path in tracked_sources(root):
        sites.update(scan_source(path, (root / path).read_text()))
    return sites


def read_policy(path: Path) -> dict[Site, int]:
    """Reject duplicate or unexplained inventory allowances."""
    payload = json.loads(path.read_text())
    if type(payload.get("version")) is not int or payload["version"] != 1:
        raise ValueError("unsupported polling policy version")
    rows = {}
    for row in payload["sites"]:
        site = Site(row["path"], row["symbol"], row["kind"])
        if (
            site in rows
            or row["category"] not in CATEGORIES
            or not isinstance(row["reason"], str)
            or not row["reason"].strip()
            or type(row["count"]) is not int
            or row["count"] < 1
        ):
            raise ValueError(f"invalid polling policy row: {site}")
        if not runtime_source(site.path) or any(char in site.path for char in "*?["):
            raise ValueError(
                f"policy paths must name a scanned runtime file: {site.path}"
            )
        rows[site] = row["count"]
    return rows


def violations(sites: Counter[Site], policy: dict[Site, int]) -> list[str]:
    """Reject new and increased sites; removed sites require their row to be retired."""
    # Outstanding rows track forbidden work through the approved removal plan;
    # matching a row is not evidence that the wait complies with the rule.
    errors = []
    for site in sorted(sites.keys() | policy.keys()):
        expected = policy.get(site, 0)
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
