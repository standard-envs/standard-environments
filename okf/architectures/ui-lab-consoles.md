---
type: architecture
title: "UI Lab and Workbench Console Architecture"
description: "Frontend architecture for task authoring, bundle inspection, catalog administration, and live trajectory streaming."
resource: "web/src/app/(app)/tasks/[id]/inspect/hero-task-inspector-view.tsx"
tags:
  - architecture
  - frontend
  - ui-lab
  - nextjs
  - workbench
  - sse-streaming
timestamp: "2026-09-10T18:00:13Z"
status: stable
sources:
  - ".notes/planning/131-authoring-ui-spec.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - ".notes/tickets/functional/137-streaming-everywhere.md"
  - ".notes/acceptance/p1-118-ticket113/README.md"
verified:
  by: "controller"
  at: "2026-09-10T18:00:13Z"
  method: "Published task file preview verified with focused API visibility/content tests, the complete 1,381-test Vitest suite, TypeScript, and ESLint. The index collects every manifest page; each click reads one bounded, digest-verified UTF-8 layer blob. No cloud deployment claimed."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/schemas/agent-roster.md"
  - "okf/schemas/task-toml.md"
depends_on:
  - "okf/architectures/conversion-import-boundary.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/task-toml.md"
supersedes:
  - ".notes/planning/131-authoring-ui-spec.md"
covers:
  - "services/api/src/ge_api/services/task_tree.py"
  - "services/api/src/ge_api/routers/tasks.py"
  - "web/src/app/(app)/tasks/[[]id]/inspect/hero-task-inspector-view.tsx"
  - "web/src/app/(app)/tasks/[[]id]/inspect/hero-task-inspector-view.module.css"
  - "web/src/components/file-tree.tsx"
---

# UI Lab and Workbench Console Architecture

## Frontend Overview and Stack

The user interface of `general-environments` (`web/`) is built on Next.js (App Router), React 19, Tailwind CSS, and Server-Sent Events (SSE). It provides a cohesive suite of interactive engineering consoles designed for task authoring, benchmark exploration, real-time agent observability, and catalog administration.

```
+-----------------------------------------------------------------------------+
|                          GENERAL ENVIRONMENTS UI LAB                        |
|                                                                             |
|  +---------------------------+  +----------------------------------------+  |
|  | Task Authoring Workbench  |  | App & Base Selector (Ticket 113)       |  |
|  | - Live TOML projection    |  | - Verified platform catalog browser    |  |
|  | - Natural language prompt |  | - Auto-rewrite task.toml to composed   |  |
|  | - In-browser AST validator|  |   images: ge-composed:<sha256>         |  |
|  +---------------------------+  +----------------------------------------+  |
|                                                                             |
|  +---------------------------+  +----------------------------------------+  |
|  | Live Trajectory Streamer  |  | Dataset Catalog Admin Console (117)    |  |
|  | - Multi-agent SSE feed    |  | - Beast-native import dashboard        |  |
|  | - Tool call inspections   |  | - Temporal workflow inspection         |  |
|  | - Real-time reward scoring|  | - Private MCP app promotion gates      |  |
|  +---------------------------+  +----------------------------------------+  |
+-----------------------------------------------------------------------------+
```

## Primary UI Lab Consoles

### 1. Task Authoring Workbench (Ticket 131)
The Task Authoring Workbench (`web/src/app/(app)/tasks/`) provides a full visual authoring environment for Harbor evaluation tasks:
- **Bi-Directional TOML Projection**: Changes in UI form controls (memory limits, timeouts, artifact arrays) reflect immediately in an embedded code editor projection of `task.toml`.
- **Markdown Prompt Editor**: Dedicated editing surface for `instruction.md` with preview and variable injection hints.
- **Client-Side Schema Validation**: Validates syntax, required sections (`[task]`, `[environment]`, `[verifier]`), and link references before saving drafts.

### 2. App & Base Selection Interface (Ticket 113 / 133)
Allows benchmark engineers to select certified software bases (e.g., Python 3.12, Node 20, Ubuntu 24.04) and compose them with reviewed catalog applications (e.g., SQLite tools, PostgreSQL client, browser automation servers):
- **Deterministic Image Rewriting**: When an app bundle is selected, the workbench computes the resulting OCI image digest and updates `task.toml` to reference `ge-composed:<digest>`.
- **Capability Matrix Filtering**: Disables incompatible tool combinations based on target agent architecture.

### 3. Dataset Catalog Admin Console (Ticket 117)
Enables administrators to inspect, manage, and promote benchmark datasets:
- **Conversion Monitor**: Visualizes running Temporal dataset conversion workflows, error logs, and task extraction statistics.
- **Private MCP Promotion Gate**: Lists newly imported private MCP servers and provides approval buttons to promote them to the global public catalog.

### 4. Streaming Trajectory Console (Ticket 137)
Provides real-time terminal and tool telemetry for active evaluation trials:
- **SSE Multiplexing**: Connects to the backend SSE endpoint (`/runs/{run_id}/stream`), receiving structured events for terminal keystrokes, tool inputs/outputs, LLM thought streams, and RewardKit judge verdicts.
- **Zero-Refresh Updates**: Renders live cost estimations, step counters, and token counters dynamically.

### 5. Published Task Bundle Inspector

The task inspector presents a collapsible manifest tree beside an on-demand text
preview. Selecting a file authorizes through the visible task, resolves the path
against its immutable layer manifest, and reads only that file's content-addressed
GCS object. The API caps previews at 2 MiB, verifies size and SHA-256, and accepts
UTF-8 text only; directories, binary files, missing blobs, and corrupt content
return explicit failures. No bucket listing or bundle materialization participates.
