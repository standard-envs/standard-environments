---
type: architecture
title: "Configuration polling inventory helper"
description: "Bounded helpers identify polling settings and deployment cadence candidates."
resource: "scripts/polling_guard/config.py"
tags:
  - architecture
  - tooling
timestamp: "2026-11-07T00:44:00Z"
status: draft
sources:
  - resource: "scripts/polling_guard/config.py"
  - resource: "scripts/polling_guard/common.py"
  - resource: "scripts/polling_guard/python.py"
  - resource: "scripts/polling_guard/javascript.py"
  - resource: "scripts/polling_guard/shell.py"
covers:
  - "scripts/polling_guard/config.py"
  - "cli/tests/test_polling_guard_config.py"
---

`configuration_sites` reports non-Python polling settings and literal decoded
TOML tasks, workflow and Compose commands, Terraform scheduler cadences, systemd
timers, and Docker/Compose health probes. It composes YAML nodes without object
construction and uses the pinned JavaScript parser for JavaScript, TypeScript and
Astro configuration. Terraform uses its own bounded comment, string and heredoc
masking; it is not parsed as JavaScript.

Literal workflow job and composite-action steps use the supported shell or Python
scanner selected by their configuration. Other interpreters require manual review. Compose
entrypoint and command arguments combine before literal shell `-c` recognition;
post-start and pre-stop hooks execute their own argument vectors. Null and omitted
entrypoints and pre-start image defaults require manual review when the image supplies
an entrypoint. Unsupported shells, dynamic expressions and complex YAML/HCL need manual
review. Bash invocation recognition includes the literal flags named in the tests.

Mise `run_windows`, custom interpreter and shebang dispatch remain manual boundaries;
TOML `run` strings are scanned as shell. Terraform provisioner commands, Terraform
JSON, systemd timer drop-ins and image-inherited healthchecks require manual review.
A fixed calendar date with a named zone is treated as one-shot; wildcard or repeated
calendar fields remain candidates. Dockerfile healthchecks use the last instruction
in each independently targetable stage.

Workflow service health flags are recognized in bounded literal option forms; unknown
separate options and dynamic values need manual review. Terraform scheduler identities
include cron text but not timezone; timezone edits change execution and require manual
review. Settings whose identity aggregates values also require manual review for
value-only changes.

The following source-audited CI readiness site is preserved for later ledger
integration. It is not an active policy allowance in this helper-only stage.

| Path | Symbol | Kind | Count | Category | Reason |
| --- | --- | --- | --- | --- | --- |
| `.github/workflows/ci.yml` | `service-healthcheck[python-tests.postgres;10s;pg_isready -U ge -d ge_test_ci;timeout=5s;retries=5]` | `healthcheck` | 1 | `sampling` | Samples PostgreSQL service readiness for CI safety; it does not reread application job or row state. |

The source workflow blob was `328612a94458514f8de86c9edc2ff22cd3ec4536` when audited.
The helper does not enumerate a repository, compare a ledger, or enforce a hook; the
missing CLI and ledger integration tests are listed in the replacement PR description.
An absent candidate does not prove the absence of polling.
