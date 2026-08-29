---
type: research
title: "Research: Task Artifacts to Composed Images Gap Matrix"
description: "Empirical verification and gap analysis of task creation artifacts, catalog MCP composition, and OCI image generation."
resource: ".notes/Research/ticket-133-task-artifacts-to-image-gap-matrix.md"
tags:
  - research
  - task-authoring
  - image-composition
  - mcp-intake
  - gap-analysis
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/Research/ticket-133-task-artifacts-to-image-gap-matrix.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/schemas/task-toml.md"
  - "okf/architectures/content-addressed-storage.md"
depends_on: []
implements: []
supersedes:
  - ".notes/Research/ticket-133-task-artifacts-to-image-gap-matrix.md"
---

# Research: Task Artifacts to Composed Images Gap Matrix

## Scope and Objectives

Ticket 133 established the formal gap analysis evaluating how task authoring artifacts (prompts, filesystem files, custom dependencies) translate into deterministic composed OCI images (`ge-composed:<digest>`) versus runtime mounted volumes.

## Capabilities Matrix & Findings

| Capability Area | Implemented Pattern | Gap Identified | Resolution / Target Architecture |
|---|---|---|---|
| **Base Image Selection** | Pinned base platform tags (Python 3.12, Node 20) | Outdated minor tags caused layer thrashing | Pin base images by immutable SHA-256 digest |
| **Catalog MCP Composition** | Reviewed MCP servers bundled during image build | Long build times if compiled per task | Pre-build catalog MCP layer caches |
| **Custom User Files** | User uploads in `environment/**` | Baking user files into images created registry pollution | Stage task files at runtime from CAS; bake only environment tools |
| **Five-Verb Certification** | Verify `build`, `solve`, `test`, `scrub`, `stream` | Lack of automated pre-flight certification | Added automated 5-verb verification harness in Task Workbench |

## Architectural Outcome

The research validated that **static runtime tools** belong in composed OCI images (`ge-composed`), while **per-task data files** must be injected dynamically via CAS volume mounts.
