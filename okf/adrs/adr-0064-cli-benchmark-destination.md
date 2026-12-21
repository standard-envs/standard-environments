---
type: adr
title: "ADR-0064: Choose a private benchmark on push"
description: "A named destination groups the versions returned by a private task upload."
resource: "cli/src/ge_cli/_push.py"
tags: [adr, cli, benchmarks]
status: stable
timestamp: "2026-12-17"
sources:
  - "cli/src/ge_cli/main.py"
  - "cli/src/ge_cli/_push.py"
  - "services/api/src/ge_api/routers/custom_benchmarks.py"
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "web/src/data/custom-benchmarks-client.ts"
related:
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/architectures/repo-imports.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1070"
---

# ADR-0064: Choose a private benchmark on push

[STA-1070](https://linear.app/standard-environments/issue/STA-1070) calls for
choosing a collection on each push. The same task can belong to several
benchmarks. The destination belongs on the command line so a contributor can
reuse a task directory without editing its manifest.

`se push` keeps its private upload flow. With `--benchmark NAME`, the CLI finds
an exact name among the caller's live benchmarks. It uses the existing create
and append endpoints, passing the task ID and Harbor digest from each upload.
Creation takes the first batch and uses the website's primary label defaults
unless the caller supplies keys. An existing private benchmark keeps its labels
and other members. The CLI skips public destinations. Each committed launcher
package (ADR-0073) contributes one task. The connected repository still owns
membership after its next successful import.

Uploads and benchmark requests commit separately. A failed upload or trust
receipt skips the explicit benchmark step. A later failure leaves completed
writes in place. Repeating the command reuses identical versions and the
append endpoint ignores existing members.
