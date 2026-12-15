---
type: adr
title: "ADR-0050: Retire the draft app catalog selector"
description: "Retire the legacy draft app selector and its composition path in stages while preserving live task metadata and database tables."
resource: "web/src/app/(app)/tasks/drafts/[id]/workbench.tsx"
tags: [adr, authoring, mcp, catalog]
status: stable
timestamp: "2026-12-15"
sources:
  - "web/src/app/(app)/tasks/drafts/[id]/workbench.tsx"
  - "web/src/data/authoring-client.ts"
  - "services/api/src/ge_api/services/mcp_catalog.py"
  - "services/api/src/ge_api/services/image_compose.py"
related:
  - "okf/adrs/adr-0022-alert-triage-eval-apps-are-our-mcp-servers.md"
  - "okf/adrs/adr-0031-cli-task-fork-roundtrip.md"
  - "okf/architectures/mcp-catalog.md"
  - "okf/architectures/per-task-image-builds.md"
links:
  - "https://linear.app/standard-environments/issue/STA-972"
---

# ADR-0050: Retire the draft app catalog selector

## Context

The draft workbench offered a selector that composed reviewed catalog apps onto a
certified base. The separate MCP catalogue stores source archives and metadata,
not the install and runtime recipes required by that composer. Its source browser
provides a task configuration template for authors to adapt.

The composer produces local Docker image tags. The draft selector queued Docker
image builds, which the hosted VM refused because it permits only the GCP Batch
lane. Task authors can edit Harbor configuration and files in the workbench,
use `/mcp` and `se mcp pull`, build task images on demand, and use `se task fork`
and `se push` for local edits. ADR-0022 also rejects running catalogue servers
as-is for the alert-triage eval.

## Decision

Retire the draft app catalog selector rather than wire it to `mcp_catalog_servers`.
The first change removed the web selector and its client calls. The draft
footer still counts the task's `app_slugs`. The second removed
`GET /app-catalog/base-images`, `PUT /drafts/{id}/apps`, the selection planner,
the workspace's `base_image_id`, and the edit refusals for its `task.toml` marker.
The API no longer queues `image_build` jobs.

The third change retired `GET /catalog/apps`, `POST /catalog/apps` and
`POST /catalog/apps/{app_id}/review`. Both GET and POST remain available at
`/catalog/components`. The fourth change retired catalog resolution,
`mcp_catalog_root` and `catalog/mcp/`. The `CATALOG` enum value remains for
persisted rows. Legacy `image_build` attempts fail while terminal progress
recovery remains.

Keep the `catalog_apps`, `registry_components`, `image_build_specs`, and
`image_build_spec_mcps` tables: existing ORM and foreign-key callers still use
them. The separate MCP source catalogue and `app_slugs` metadata remain.

## Alternative

Wiring the selector to the source catalogue would require new per-server build
recipes and a registry-backed build path for Batch. It would preserve a composition
workflow that conflicts with the current Harbor task editing path.
