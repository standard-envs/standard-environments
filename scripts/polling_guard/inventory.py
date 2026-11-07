"""Compose every polling scanner over one set of runtime source files."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from scripts.polling_guard.common import Site
from scripts.polling_guard.config import JS_MODES, configuration_sites
from scripts.polling_guard.javascript import (
    LexicalAnalysis,
    SourceDocument,
    analyze_batch,
)
from scripts.polling_guard.javascript_recognition import javascript_sites
from scripts.polling_guard.python import scan_python
from scripts.polling_guard.shell import docker_shell_sites, shell_sites


def template_texts(shown: str, hidden: str) -> list[str]:
    """Recover template literal text; only template delimiters differ between views."""
    texts: list[str] = []
    current: list[str] = []
    inside = code = False
    index = 0
    while index < len(shown):
        char, differs = shown[index], shown[index] != hidden[index]
        if not inside:
            inside = differs and char == "`"
            current = []
        elif code:
            # Nested templates inside an interpolation are not recovered.
            code = not (differs and char == "}")
        elif differs and char == "\\":
            current.append(shown[index : index + 2])
            index += 1
        elif differs and char == "`":
            texts.append("".join(current))
            inside = False
        elif differs and shown.startswith("${", index):
            current.append("${_}")
            code = True
            index += 1
        else:
            current.append(char)
        index += 1
    return texts


def template_shell_sites(analysis: LexicalAnalysis) -> Counter[Site]:
    """Scan JavaScript template literal text as shell; interpolations become `_`."""
    sites: Counter[Site] = Counter()
    for text in template_texts(analysis.comments_masked, analysis.template_masked):
        sites.update(shell_sites(analysis.document.path, text, "<embedded-shell>"))
    return sites


def scan_sources(sources: Mapping[str, str]) -> Counter[Site]:
    """Count candidates in Python, JavaScript, Shell, Docker and configuration files."""
    sites: Counter[Site] = Counter()
    documents: list[SourceDocument] = []
    for path, source in sources.items():
        name, suffix = Path(path).name, Path(path).suffix
        if suffix == ".py":
            scan = scan_python(path, source)
            sites.update(scan.sites)
            for owner, literal in scan.shell_literals:
                sites.update(shell_sites(path, literal, owner))
            continue
        if suffix in JS_MODES:
            documents.append(SourceDocument(path, source, JS_MODES[suffix]))
            continue
        if name == "Dockerfile" or name.endswith(".Dockerfile"):
            sites.update(docker_shell_sites(path, source))
        elif suffix == ".sh" or (not suffix and name != "Makefile"):
            sites.update(shell_sites(path, source))
        sites.update(configuration_sites(path, source))
    for analysis in analyze_batch(documents) if documents else ():
        document = analysis.document
        sites.update(javascript_sites(analysis))
        sites.update(template_shell_sites(analysis))
        sites.update(configuration_sites(document.path, document.source, analysis))
    return sites
