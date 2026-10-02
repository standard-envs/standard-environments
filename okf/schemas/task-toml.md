---
type: schema
title: "Schema: Harbor task.toml Specification"
description: "Formal schema specification and validation rules for Harbor task.toml configuration files."
resource: "docs/spike/a2-sep/task.toml"
tags:
  - schema
  - task-toml
  - harbor
  - toml-schema
  - verifier-modes
timestamp: "2026-10-02T12:00:00Z"
status: stable
sources:
  - ".notes/planning/131-harbor-task-shape.md"
  - "docs/spike/a2-pg/task.toml"
  - "docs/spike/a2-sep/task.toml"
verified:
  by: "claude/continue-until-budget"
  at: "2026-10-02T12:00:00Z"
  method: "Continue until budget (2026-10-02): new [metadata.ge] continue_until_budget section, read against ge_core/harbor/continuation.task_continuation and continuation_kwargs."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/datasets/harbor-task-shape.md"
  - "okf/architectures/two-vm-gcp-batch.md"
depends_on: []
implements:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
supersedes:
  - ".notes/planning/131-harbor-task-shape.md"
---

# Schema: Harbor task.toml Specification

## Specification Overview

The `task.toml` manifest defines the configuration, execution limits, environment images, verifier topologies, and artifact boundaries for an individual evaluation task in Harbor and `general-environments`.

## Complete TOML Schema Definition

```toml
# ==============================================================================
# SECTION 1: TASK IDENTIFICATION & METADATA
# ==============================================================================
[task]
name = "task-apex-office-001"           # Required: Unique string identifier
version = "1.0.0"                      # Required: Semantic version
author = "General Environments Team"    # Optional: Author / Organization
description = "Analyze sales data in SQLite and generate a summary report."

# ==============================================================================
# SECTION 2: AGENT EXECUTION ENVIRONMENT (PHASE 1)
# ==============================================================================
[environment]
docker_image = "us-east1-docker.pkg.dev/ge/datasets/apex-env:v1.0" # Agent world image
cpus = 2                               # Required: CPU core allocation
memory_gb = 4                          # Required: Memory allocation in GB
timeout_sec = 600                      # Required: Maximum execution duration in seconds
workdir = "/workspace"                 # Optional: Starting working directory

# ==============================================================================
# SECTION 3: VERIFIER EXECUTION ENVIRONMENT (PHASE 2)
# ==============================================================================
[verifier]
environment_mode = "separate"          # Required: "separate" (Two-VM) | "shared" (Single-VM)
timeout_sec = 300                      # Required: Verifier maximum timeout in seconds

[verifier.environment]
docker_image = "us-east1-docker.pkg.dev/ge/datasets/apex-grader:v1.0" # Grader base image

[verifier.env]
REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-codex}" # Safe secret interpolation syntax
OPENAI_API_KEY = "${OPENAI_API_KEY:-}"

# ==============================================================================
# SECTION 4: ARTIFACT PASSING BOUNDARY
# ==============================================================================
# List of explicit files copied from Agent VM to Grader VM upon agent completion
artifacts = [
  "/workspace/report.md",
  "/workspace/output.json"
]

# ==============================================================================
# SECTION 5: PLATFORM COMPOSITION METADATA (OPTIONAL)
# ==============================================================================
[ge]
base_image = "python:3.12-slim"
app_slugs = ["sqlite-tools", "filesystem-mcp"]
spec_digest = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
```

## Validation Invariants

1. **`environment_mode` Enforcement**: Production datasets intended for GCP Batch execution MUST set `environment_mode = "separate"`.
2. **Safe Interpolation (`${VAR:-}`)**: All credentials listed under `[verifier.env]` MUST use default fallback syntax (`${VAR:-}`) to prevent container launch crashes when optional secrets are omitted.
3. **Artifact Path Specificity**: Paths in `artifacts` must be absolute paths inside the container filesystem.

## GE launch default: `[metadata.ge] continue_until_budget` (2026-10-02)

```toml
[metadata.ge]
continue_until_budget = true   # optional; true or false
```

Whether a launch keeps a supporting agent working until its time budget. Absent,
GE turns it on when `[agent].timeout_sec` is at least 8 h and off otherwise; a user
can still flip it per launch. When `[environment.env]` sets `TASK_BUDGET_SECS`, codex
reads the remaining time from `sandbox-timer remaining`; otherwise its budget is
`[agent].timeout_sec`. Any value other than a boolean refuses the launch.
