---
type: architecture
title: "Skill2Env task creation tool"
description: "External-source selection, native model efforts and generation retry behavior in My Tasks."
status: draft
tags: [skill2env, authoring, harbor]
sources:
  - resource: "web/src/components/skill2env-section.tsx"
verified:
  by: "codex/skill2env"
  at: "2026-10-06T18:04:27Z"
  method: "Read the task-tool and paginated history contract against current main. Two pagination regressions failed before the fix and passed after; six web files passed 51 tests. TypeScript and touched ESLint passed. A local browser loaded all 53 owner conversions in an isolated database copy: 50 labelled failed fixtures plus three retained conversions. Collapse/reopen preserved history and the selected seven-file source. No fresh conversion or solver ran; earlier dated README evidence and hosted/ZIP limitations remain."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/skill2env.md"
  - "okf/architectures/skill2env-11.md"
depends_on: []
covers:
  - "web/src/components/skill2env-section.tsx"
  - "web/src/components/skill2env-section.test.tsx"
  - "web/src/components/skill2env-feedback.test-support.tsx"
  - "web/src/components/skill2env-intake-feedback.test.tsx"
  - "web/src/components/skill2env-model-feedback.test.tsx"
  - "web/src/components/skill2env-generation-pagination.test.tsx"
  - "web/src/data/skill2env-client.ts"
  - "web/src/data/skill2env-client.test.ts"
---

The My Tasks tile opens Skill2Env on demand. Closing it keeps entered values and the mounted workflow's active-generation polling. A terminal response stops polling; closing never requests cancellation. NVIDIA Research attribution remains visible on the tile.

History starts with the newest 50 conversions. Load more conversions fetches the next owner-scoped page; a failed fetch retains earlier pages for retry. Polling checks every loaded page, including while collapsed, and stops when all loaded conversions are terminal.

Editing a GitHub URL removes the previous preview and selected source ID. Generation waits for a fresh preview of the current URL. Switching source kinds clears any retained ZIP file, so returning to Upload requires a new file selection. A pending preview still prevents history reuse from racing its response.

The converter's configured reasoning efforts constrain the native model catalog. An empty native effort list imposes no further restriction, matching API admission. A nonempty list intersects with the converter's choices. The selected effort stays valid after model changes and catalog refreshes: the form uses a supported explicit choice, otherwise a supported configured default, otherwise the first supported choice. The menu and submitted request use the same value. Missing models and models with no supported effort remain unavailable for generation.

An uncertain response keeps the source, credential, model, effort, cap and idempotency key frozen for retry. Session storage reads, writes and removals are best-effort. Blocked writes cannot prevent the API request or strand Submitting; blocked removals cannot mask success or a definite refusal. Retry remains available in the mounted form through collapse/reopen. Recovery across navigation requires working storage; failed removal may leave an earlier envelope there, whose idempotency key remains unchanged.

Rendered regressions use isolated query caches and mocked API responses to check source identity, replacement file identity, posted model/effort envelopes, retry and hidden polling. Fresh local browser validation also exercised collapse/reopen, immutable GitHub preview clearing, retained-source conversion, real Harbor execution, output and grade views, and exact-version private benchmark membership. The first generated candidate was rejected; the second passed Oracle/NOP and the solver retained a 0.9 traceability score. The [plugin README](../../packages/ge-core/src/ge_core/plugins/skill2env/README.md#review-fix-validation-2026-10-04) records the receipts and grading limitations. Browser ZIP upload was blocked by extension file access; the raw ZIP API was exercised separately. No hosted acceptance or security approval is claimed.

## Supplied project input (2026-10-07)

The collapsed Skill2Env tool offers an optional project-at-commit section after skill selection. It submits the public repository URL, exact target SHA, optional comparison SHA and assignment in the same retry envelope as model options. Pending requests keep those values across retries; conversion history displays repository, commits and assignment. Ordinary no-project conversions remain available.
