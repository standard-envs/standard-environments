"""Compose every polling scanner over one set of runtime source files."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from pathlib import Path

import yaml

from scripts.polling_guard.common import Site
from scripts.polling_guard.config import JS_MODES, configuration_sites
from scripts.polling_guard.javascript import (
    LexicalAnalysis,
    ParserError,
    SourceDocument,
    analyze_batch,
)
from scripts.polling_guard.javascript_recognition import javascript_sites
from scripts.polling_guard.shell import docker_shell_sites, python_sites, shell_sites


def template_texts(shown: str, hidden: str) -> list[str]:
    """Recover each template literal's text from where the two views differ."""
    texts: list[str] = []
    # One entry per open template (its text) or open interpolation (None).
    stack: list[list[str] | None] = []
    index = 0
    while index < len(shown):
        char, differs = shown[index], shown[index] != hidden[index]
        text = stack[-1] if stack else None
        if text is None:
            if differs and char == "`":
                stack.append([])
            elif differs and char == "}" and stack:
                stack.pop()
        elif differs and char == "\\":
            text.append(shown[index : index + 2])
            index += 1
        elif differs and char == "`":
            stack.pop()
            texts.append("".join(text))
        elif differs and shown.startswith("${", index):
            text.append("${_}")
            stack.append(None)
            index += 1
        else:
            text.append(char)
        index += 1
    return texts


def template_shell_sites(analysis: LexicalAnalysis) -> Counter[Site]:
    """Scan JavaScript template literal text as shell, with `${_}` per interpolation."""
    sites: Counter[Site] = Counter()
    for text in template_texts(analysis.comments_masked, analysis.template_masked):
        sites.update(shell_sites(analysis.document.path, text, "<embedded-shell>"))
    return sites


def file_sites(path: str, source: str) -> Counter[Site]:
    """Count one non-JavaScript file's candidates with the scanners its type selects."""
    name, suffix = Path(path).name, Path(path).suffix
    if suffix == ".py":
        return python_sites(path, source)
    sites: Counter[Site] = Counter()
    if name == "Dockerfile" or name.endswith(".Dockerfile"):
        sites.update(docker_shell_sites(path, source))
    elif suffix == ".sh" or (not suffix and name != "Makefile"):
        sites.update(shell_sites(path, source))
    sites.update(configuration_sites(path, source))
    return sites


def scan_sources(sources: Mapping[str, str]) -> Counter[Site]:
    """Count candidates in Python, JavaScript, Shell, Docker and configuration files."""
    sites: Counter[Site] = Counter()
    documents: list[SourceDocument] = []
    for path, source in sources.items():
        suffix = Path(path).suffix
        if suffix in JS_MODES:
            documents.append(SourceDocument(path, source, JS_MODES[suffix]))
            continue
        try:
            sites.update(file_sites(path, source))
        except (SyntaxError, ValueError, yaml.YAMLError) as error:
            raise ParserError(f"{path}: cannot be parsed ({error})") from error
    for analysis in analyze_batch(documents) if documents else ():
        document = analysis.document
        sites.update(javascript_sites(analysis))
        sites.update(template_shell_sites(analysis))
        sites.update(configuration_sites(document.path, document.source, analysis))
    return sites
