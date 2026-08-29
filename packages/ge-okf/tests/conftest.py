"""Shared pytest fixtures for ge-okf tests."""

import textwrap
from pathlib import Path

import pytest


@pytest.fixture
def temp_okf_workspace(tmp_path: Path) -> Path:
    """Create a temporary standard OKF directory structure."""
    okf_root = tmp_path / "okf"
    for domain in [
        "architectures",
        "adrs",
        "runbooks",
        "datasets",
        "research",
        "schemas",
    ]:
        (okf_root / domain).mkdir(parents=True, exist_ok=True)
    return okf_root


@pytest.fixture
def valid_concept_markdown() -> str:
    """Valid OKF markdown document text."""
    return textwrap.dedent("""
        ---
        type: architecture
        title: Task Store Architecture
        description: Storage and ingestion layer for Harbor task artifacts.
        resource: packages/ge-core/src/ge_core/models/task.py
        tags:
          - task-store
          - harbor
        timestamp: 2026-08-29T16:00:00Z
        sources:
          - docs/benchmark-onboarding.md
        stale_after: 2026-11-29T00:00:00Z
        status: stable
        related:
          - okf/schemas/task-shape.md
        depends_on:
          - okf/schemas/task-shape.md
        implements:
          - okf/adrs/0001-dataset-boundary.md
        ---

        # Task Store Architecture

        Detailed architecture documentation goes here.
        See [Task Shape](../schemas/task-shape.md).
    """).strip()


@pytest.fixture
def sample_populated_kb(
    temp_okf_workspace: Path, valid_concept_markdown: str, tmp_path: Path
) -> Path:
    """Populate temporary OKF workspace with valid interrelated concepts."""
    # Write architecture concept
    arch_file = temp_okf_workspace / "architectures" / "task-store.md"
    arch_file.write_text(valid_concept_markdown, encoding="utf-8")

    # Write target schema concept
    schema_file = temp_okf_workspace / "schemas" / "task-shape.md"
    schema_file.write_text(
        textwrap.dedent("""
        ---
        type: schema
        title: Task Shape Schema
        description: Formal schema contract for Harbor task bundles.
        tags: [schema, harbor]
        timestamp: 2026-08-29T16:00:00Z
        status: stable
        ---

        # Task Shape Schema

        Schema body content with a section.

        ## Field Specification

        Specification details.
    """).strip(),
        encoding="utf-8",
    )

    # Write target ADR concept
    adr_file = temp_okf_workspace / "adrs" / "0001-dataset-boundary.md"
    adr_file.write_text(
        textwrap.dedent("""
        ---
        type: adr
        title: Dataset Conversion Boundary ADR
        description: Seam between conversion and ingestion.
        tags: [adr, dataset]
        timestamp: 2026-08-29T16:00:00Z
        status: stable
        ---

        # Dataset Conversion Boundary ADR

        ADR body content.
    """).strip(),
        encoding="utf-8",
    )

    # Write root index
    index_file = temp_okf_workspace / "INDEX.md"
    index_file.write_text(
        textwrap.dedent("""
        ---
        type: index
        title: Open Knowledge Format Root Index
        description: Root navigation hub for general-environments knowledge base.
        tags: [index, navigation]
        timestamp: 2026-08-29T16:00:00Z
        status: stable
        ---

        # Open Knowledge Format Root Index

        Root catalog index.
    """).strip(),
        encoding="utf-8",
    )

    # Create dummy source and docs referenced
    fake_pkg = tmp_path / "packages" / "ge-core" / "src" / "ge_core" / "models"
    fake_pkg.mkdir(parents=True, exist_ok=True)
    (fake_pkg / "task.py").write_text("# Task model", encoding="utf-8")

    fake_docs = tmp_path / "docs"
    fake_docs.mkdir(parents=True, exist_ok=True)
    (fake_docs / "benchmark-onboarding.md").write_text(
        textwrap.dedent("""
        ---
        deprecated: true
        canonical_okf_path: okf/architectures/task-store.md
        ---

        # Deprecated Doc
        Moved to OKF.
    """).strip(),
        encoding="utf-8",
    )

    return temp_okf_workspace
