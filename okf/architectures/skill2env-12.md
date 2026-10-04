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
  at: "2026-10-04T08:08:00Z"
  method: "Read the complete task-tool component and API/native model contracts; 34 UI tests passed across four files, with corrected causal reds retained. Full TypeScript and touched ESLint passed. Browser conversion/trial and hosted acceptance are separate gates."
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
---

The My Tasks tile opens Skill2Env on demand. Closing it keeps entered values and the mounted workflow's active-generation polling. A terminal response stops polling; closing never requests cancellation. NVIDIA Research attribution remains visible on the tile.

Editing a GitHub URL removes the previous preview and selected source ID. Generation waits for a fresh preview of the current URL. Switching source kinds clears any retained ZIP file, so returning to Upload requires a new file selection. A pending preview still prevents history reuse from racing its response.

The converter's configured reasoning efforts constrain the native model catalog. An empty native effort list imposes no further restriction, matching API admission. A nonempty list intersects with the converter's choices. The selected effort stays valid after model changes and catalog refreshes: the form uses a supported explicit choice, otherwise a supported configured default, otherwise the first supported choice. The menu and submitted request use the same value. Missing models and models with no supported effort remain unavailable for generation.

An uncertain response keeps the source, credential, model, effort, cap and idempotency key frozen for retry. Session storage reads, writes and removals are best-effort. Blocked writes cannot prevent the API request or strand Submitting; blocked removals cannot mask success or a definite refusal. Retry remains available in the mounted form through collapse/reopen. Recovery across navigation requires working storage; failed removal may leave an earlier envelope there, whose idempotency key remains unchanged.

Current review validation uses rendered components, isolated query caches and mocked API responses. It checks source identity, replacement file identity, posted model/effort envelopes, retry and hidden polling. It does not provide a new browser conversion, solver trial or hosted acceptance result.
