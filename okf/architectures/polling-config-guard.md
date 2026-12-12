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
  - resource: "scripts/polling_parser_install.py"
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
masking; it is not parsed as JavaScript. Its tests request the shared `parser_setup`
fixture (`cli/tests/parser_install.py`), which installs the parser's packages through
`scripts/polling_parser_install.py` only when the install receipt setup recorded
(`node_modules/.bun-install-receipt.json`) is missing or no longer matches the hashes of
`package.json`, `bun.lock` and `bunfig.toml` and each direct package's installed version.

Literal workflow job and composite-action steps use the supported shell or Python
scanner selected by their configuration. Other interpreters require manual review. Compose
entrypoint and command arguments combine before literal shell `-c` recognition;
post-start, pre-start and pre-stop hooks execute their own argument vectors. Null and omitted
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

The following source-audited CI readiness site is existing sampling under Code rule 11.
The push check refuses only new sites, so it needs no marker.

| Path | Symbol | Kind | Count | Category | Reason |
| --- | --- | --- | --- | --- | --- |
| `.github/workflows/ci.yml` | `service-healthcheck[python-tests.postgres;10s;pg_isready -U ge -d ge_test_ci;timeout=5s;retries=5]` | `healthcheck` | 1 | `sampling` | Samples PostgreSQL service readiness for CI safety; it does not reread application job or row state. |

The source workflow blob was `328612a94458514f8de86c9edc2ff22cd3ec4536` when audited.
`scripts/polling_guard/inventory.py` composes this helper for the push check in
`okf/runbooks/pre-push-reviews.md`; there is no ledger of allowed sites.
An absent candidate does not prove the absence of polling.
