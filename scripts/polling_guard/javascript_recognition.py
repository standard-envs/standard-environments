"""Recognize bounded JavaScript recurring-wait candidates from lexical facts."""

from __future__ import annotations

import re
from collections import Counter

from scripts.polling_guard.common import Site, closing
from scripts.polling_guard.javascript import (
    JavaScriptOwner,
    LexicalAnalysis,
    ParserError,
)

JAVASCRIPT_PARAMETERS = r"\((?:[^(){};]|\([^(){};]*\)|\{(?:[^{};]|\{[^{};]*\})*\})*\)"


def javascript_expression_end(source: str, start: int) -> int:
    """Find the end of a simple expression without splitting nested delimiters."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[str] = []
    for offset in range(start, len(source)):
        char = source[offset]
        if char in pairs:
            stack.append(pairs[char])
        elif char in ")]}" and stack and char == stack[-1]:
            stack.pop()
        elif not stack and char == "\n":
            before = source[start:offset].rstrip()
            after = source[offset + 1 :].lstrip()
            if before.endswith(("?", ":", "&&", "||", "??")) or after.startswith(
                ("?", ":", "&&", "||", "??", ".")
            ):
                continue
            return offset
        elif not stack and char in ",;)]}":
            return offset
    return len(source)


def repeated_for_start(header: str) -> int | None:
    """Find the first top-level semicolon in a classic three-part for header."""
    depth = 0
    semicolons = []
    for offset, char in enumerate(header):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == ";" and depth == 0:
            semicolons.append(offset)
    return semicolons[0] if len(semicolons) == 2 else None


def synchronous_array_callback(prefix: str) -> bool:
    """Recognize built-in callback methods on an array literal receiver."""
    return bool(
        re.search(
            r"\[[^\[\]]*\]\s*\.\s*(?:forEach|map|filter|some|every|find|findIndex|reduce)\s*\(\s*$",
            prefix,
        )
    )


def arrow_iife_prefix(prefix: str) -> bool:
    """Recognize grouped arrow expressions at expression and loop-body starts."""
    grouping = re.search(r"\(\s*(?:async\s+)?$", prefix)
    if not grouping:
        return False
    before = prefix[: grouping.start()].rstrip()
    if not before or before[-1] in "=({[,:;!" or re.search(r"\bdo$", before):
        return True
    for match in re.finditer(r"\b(?:while|for(?:\s+await)?)\s*\(", before):
        if (
            not before[: match.start()].rstrip().endswith(".")
            and closing(before, match.end() - 1, "(", ")") == len(before) - 1
        ):
            return True
    return False


def callback_shadows(callback: str, name: str) -> bool:
    """Recognize simple callback parameters that shadow a recursive owner."""
    parameters = re.match(
        r"(?:async\s+)?(?:function(?:\s+\w+)?\s*)?(?:\(([^()]*)\)|([\w$]+))\s*(?:=>|\{)",
        callback,
    )
    return bool(
        parameters
        and re.search(rf"\b{re.escape(name)}\b", parameters[1] or parameters[2] or "")
    )


def qualified_owner(
    source: str, container: JavaScriptOwner, owner: JavaScriptOwner
) -> bool:
    """Allow object methods and class-qualified static methods as direct owners."""
    prefix = source[: container.start]
    if not re.search(
        r"\bclass\s+" + re.escape(container.symbol) + r"(?:\s+extends\s+[\w$.]+)?\s*$",
        prefix,
    ):
        return True
    method = (
        r"\bstatic\s+(?:async\s+)?"
        + re.escape(owner.symbol)
        + r"\s*(?:<[^{};]*>)?\s*"
        + JAVASCRIPT_PARAMETERS
        + r"\s*(?::[^{};=]+)?\s*$"
    )
    return bool(re.search(method, source[container.start : owner.start]))


def executable_callback(callback: str) -> str:
    """Hide nested deferred functions within a timer callback."""
    chars = list(callback)
    arrows = re.finditer(r"(?:" + JAVASCRIPT_PARAMETERS + r"|[\w$]+)\s*=>\s*", callback)
    functions = re.finditer(
        r"\bfunction\s*(?:[\w$]+\s*)?" + JAVASCRIPT_PARAMETERS + r"\s*\{", callback
    )
    for match in [*arrows, *functions]:
        if not callback[: match.start()].strip():
            continue
        start = match.end() - 1 if match[0].endswith("{") else match.end()
        block = callback[start : start + 1] == "{"
        end = (
            closing(callback, start, "{", "}") + 1
            if block
            else javascript_expression_end(callback, start)
        )
        prefix = callback[: match.start()]
        immediate = bool(
            (
                arrow_iife_prefix(prefix)
                if "=>" in match[0]
                else re.search(r"(?:\(|[=,:!])\s*$", prefix)
            )
            and re.match(r"\s*\)?\s*\(", callback[end:])
            or re.search(
                r"\bnew\s+Promise\s*(?:<[^()]*>)?\s*\(\s*(?:async\s+)?$", prefix
            )
            or synchronous_array_callback(prefix)
        )
        if not immediate:
            chars[match.start() : end] = " " * (end - match.start())
    return "".join(chars)


def timer_declaration(
    source: str, match: re.Match[str], end: int, owners: tuple[JavaScriptOwner, ...]
) -> bool:
    """Distinguish timer-named declarations from calls followed by a block."""
    suffix = re.match(r"\s*(?::[^{};=]+)?\s*\{", source[end + 1 :])
    if not suffix:
        return False
    if re.search(r"\bfunction\s*\*?\s*$", source[: match.start()]):
        return True
    for span in owners:
        if not span.names and span.start <= match.start() < span.end:
            prefix = source[span.start + 1 : match.start()]
            if prefix.count("{") == prefix.count("}"):
                return True
    return False


def javascript_timers(
    analysis: LexicalAnalysis, masked: str, owners: tuple[JavaScriptOwner, ...]
) -> Counter[Site]:
    """Count repeated timers and direct recursive timeouts."""
    path = analysis.document.path
    sites: Counter[Site] = Counter()
    callbacks = []
    event_callbacks = []
    immediate_functions = set()
    for match in re.finditer(
        r"(?:" + JAVASCRIPT_PARAMETERS + r"|[\w$]+)\s*=>\s*", masked
    ):
        start = match.end()
        block = start < len(masked) and masked[start] == "{"
        end = (
            closing(masked, start, "{", "}") + 1
            if block
            else javascript_expression_end(masked, start)
        )
        prefix = masked[: match.start()]
        immediate = bool(
            arrow_iife_prefix(prefix) and re.match(r"\s*\)\s*\(", masked[end:])
        )
        # Literal array callbacks are synchronous; an arbitrary receiver may override
        # these methods, so unknown receiver semantics require manual review.
        if (
            not immediate
            and not re.search(
                r"\bnew\s+Promise\s*(?:<[^()]*>)?\s*\(\s*(?:async\s+)?$", prefix
            )
            and not synchronous_array_callback(prefix)
            and not any(
                span.start == start or span.start <= match.start() and span.end == end
                for span in owners
            )
        ):
            callbacks.append((match.start(), end))
            if re.search(r"\.addEventListener\s*\([^,]*,\s*$", prefix):
                event_callbacks.append((match.start(), end))
    for match in re.finditer(
        r"\bfunction\s*(?:[\w$]+\s*)?" + JAVASCRIPT_PARAMETERS + r"\s*\{", masked
    ):
        start = match.end() - 1
        end = closing(masked, start, "{", "}")
        prefix = masked[: match.start()]
        immediate = bool(
            re.search(r"(?:\(|[=,:!])\s*$", prefix)
            and re.match(r"\s*\)?\s*\(", masked[end + 1 :])
            or re.search(
                r"\bnew\s+Promise\s*(?:<[^()]*>)?\s*\(\s*(?:async\s+)?$", prefix
            )
            or synchronous_array_callback(prefix)
        )
        if immediate:
            immediate_functions.add(start)
        else:
            callbacks.append((start, end))
            if re.search(r"\.addEventListener\s*\([^,]*,\s*$", prefix):
                event_callbacks.append((start, end))
    loops = []
    do_tails = set()
    for match in re.finditer(r"\bdo\s+|\bdo(?=\{)", masked):
        start = match.end()
        end = (
            closing(masked, start, "{", "}")
            if masked[start : start + 1] == "{"
            else javascript_expression_end(masked, start)
        )
        loops.append((start - 1, end))
        tail = re.match(r"\s*;?\s*(while)\s*\(", masked[end + 1 :])
        if tail:
            do_tails.add(end + 1 + tail.start(1))
    for match in re.finditer(r"(?<![\w$.])(?:while|for(?:\s+await)?)\s*\(", masked):
        if masked[: match.start()].rstrip().endswith("."):
            continue
        end = closing(masked, match.end() - 1, "(", ")")
        header = masked[match.end() : end]
        if match[0].startswith("while"):
            loops.append((match.end() - 1, end))
        elif (repeated := repeated_for_start(header)) is not None:
            loops.append((match.end() + repeated, end))
        if match.start() in do_tails:
            continue
        start = end + 1
        while start < len(masked) and masked[start].isspace():
            start += 1
        if start < len(masked) and masked[start] == "{":
            loops.append((start, closing(masked, start, "{", "}")))
        elif start < len(masked):
            loops.append((start - 1, javascript_expression_end(masked, start)))
    for match in re.finditer(
        r"\b(setInterval|setTimeout|sleep)\s*(?:\?\.)?\s*\(", masked
    ):
        call_end = closing(masked, match.end() - 1, "(", ")")
        if timer_declaration(masked, match, call_end, owners):
            continue
        enclosing = sorted(
            (span for span in owners if span.start <= match.start() < span.end),
            reverse=True,
        )
        symbol = ".".join(span.symbol for span in reversed(enclosing)) or "<module>"
        body = masked[match.end() : closing(masked, match.end() - 1, "(", ")")]
        callback = first_javascript_argument(body)
        executable = executable_callback(callback)
        lexical_this = not re.match(r"(?:async\s+)?function\b", callback) or bool(
            re.search(r"\.bind\s*\(\s*this\s*\)\s*$", callback)
        )
        # Failure callbacks can re-enter retry cycles; listener registration alone
        # does not execute the timer again without another external event.
        boundary = max(
            (start for start, end in event_callbacks if start < match.start() < end),
            default=-1,
        )
        recursive = any(
            callback == f"this.{name}"
            or lexical_this
            and re.search(rf"(?<![\w$.])this\.{re.escape(name)}\s*\(", executable)
            or any(
                callback == f"{container.symbol}.{name}"
                or re.search(
                    rf"(?<![\w$.]){re.escape(container.symbol)}\.{re.escape(name)}\s*\(",
                    executable,
                )
                for container in enclosing
                if not container.names
                and container.start < span.start
                and qualified_owner(masked, container, span)
                and not analysis.is_shadowed(container, container.symbol, match.start())
                and not callback_shadows(callback, container.symbol)
            )
            or not analysis.is_shadowed(span, name, match.start())
            and not callback_shadows(callback, name)
            and (
                callback == name
                or re.search(rf"(?<![\w$.]){re.escape(name)}\s*\(", executable)
            )
            for span in enclosing
            for name in span.names
            if span.start >= boundary
        )
        owner_start = max(
            [span.start for span in enclosing if span.start not in immediate_functions]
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
    return sites


def javascript_query_member(source: str, offset: int) -> bool:
    """Recognize option members in object values, excluding bindings and arguments."""
    # Simple parameter annotations and assertions lack object-value context;
    # more complex TypeScript type expressions still need manual review.
    stack: list[tuple[str, int]] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    for index, char in enumerate(source[:offset]):
        if char in "([{":
            stack.append((char, index))
        elif char in pairs and stack and stack[-1][0] == pairs[char]:
            stack.pop()
    if not stack or stack[-1][0] != "{":
        return False
    if not re.search(r"[{,]\s*$", source[:offset]):
        return False
    prefix = source[: stack[-1][1]].rstrip()
    if not re.search(r"(?:[=(:,\[{?]|\b(?:return|yield|default))$", prefix):
        return False
    for opener, index in reversed(stack):
        end = closing(source, index, opener, {"(": ")", "[": "]", "{": "}"}[opener])
        before, after = source[:index].rstrip(), source[end + 1 :].lstrip()
        if re.match(r"=(?!=|>)", after):
            return False
        if re.search(r"\b(?:const|let|var)$", before):
            return False
        if prefix.endswith("="):
            return True
        if opener == "(" and (
            after.startswith(("=>", "{"))
            or re.search(r"\bfunction\s*\*?\s*(?:[\w$]+)?$", before)
        ):
            return False
    return True


def javascript_queries(
    path: str, masked: str, owners: tuple[JavaScriptOwner, ...]
) -> Counter[Site]:
    """Count enabled query refetch intervals under their enclosing owners."""
    sites: Counter[Site] = Counter()
    for match in re.finditer(r"\brefetchInterval\s*(?::\s*|(?=[,}]|\())", masked):
        if not javascript_query_member(masked, match.start()):
            continue
        value = (
            masked[match.end() : javascript_expression_end(masked, match.end())]
            if ":" in match[0]
            else None
        )
        if value is None and masked[match.end() :].lstrip().startswith("("):
            value = "method"
        elif value is None:
            binding = re.search(
                r"\bconst\s+refetchInterval\s*=\s*([^;\n]+);\s*"
                r"(?:return\s+|(?:const|let|var)\s+\w+\s*=\s*)?"
                r"(?:[\w$.]+\s*\(\s*)?\{\s*$",
                masked[: match.start()],
            )
            value = binding[1] if binding else "unknown"
        # The runtime view masks an assertion's type and keeps its keyword.
        value = re.sub(r"\s+(?:as|satisfies)\s*$", "", value.strip())
        if value not in {"false", "false as const", "0", "undefined"}:
            enclosing = sorted(
                (span for span in owners if span.start <= match.start() < span.end),
                reverse=True,
            )
            symbol = ".".join(span.symbol for span in reversed(enclosing)) or "<module>"
            sites[Site(path, symbol, "refetch-interval")] += 1
    return sites


def javascript_sites(analysis: LexicalAnalysis) -> Counter[Site]:
    """Recognize candidates in a supplied analysis, refusing unresolved spans."""
    if analysis.manual:
        raise ParserError(
            f"{analysis.document.path}: manual review spans prevent recognition"
        )
    source = analysis.document.source
    covered = list(analysis.executable)
    for fragment in analysis.fragments:
        covered[fragment.start : fragment.end] = " " * (fragment.end - fragment.start)
    if any(not char.isspace() for char in covered) or any(
        not any(
            fragment.context == owner.context
            and fragment.start <= owner.start < owner.end <= fragment.end
            for fragment in analysis.fragments
        )
        for owner in analysis.owners
    ):
        raise ParserError(f"{analysis.document.path}: incomplete lexical fragments")
    code = analysis.full_code
    chars = list(code)
    pattern = r"\[\s*(['\"])(refetchInterval|setInterval|setTimeout)\1\s*\]"
    for match in re.finditer(pattern, source):
        if code[match.start()] != "[" or code[match.end() - 1] != "]":
            continue
        name = match[2]
        if name != "refetchInterval" and not re.search(
            r"(?<![\w$.])(?:window|globalThis)\s*$", code[: match.start()]
        ):
            continue
        chars[match.start() : match.end()] = [
            char if char in "\r\n" else " "
            for char in code[match.start() : match.end()]
        ]
        chars[match.start(2) : match.end(2)] = name
    masked = "".join(chars)
    sites: Counter[Site] = Counter()
    for fragment in analysis.fragments:
        owners = tuple(
            owner
            for owner in analysis.owners
            if owner.context == fragment.context
            and fragment.start <= owner.start < owner.end <= fragment.end
        )
        fragment_mask = (
            "".join(
                char if char in "\r\n" else " " for char in masked[: fragment.start]
            )
            + masked[fragment.start : fragment.end]
            + "".join(
                char if char in "\r\n" else " " for char in masked[fragment.end :]
            )
        )
        sites += javascript_timers(analysis, fragment_mask, owners)
        sites += javascript_queries(analysis.document.path, fragment_mask, owners)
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
