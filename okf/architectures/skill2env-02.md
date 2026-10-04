---
type: architecture
title: "External skill intake"
description: "External skill intake delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/sources.py"
verified:
  by: "codex/skill2env"
  at: "2026-10-04T05:17:54Z"
  method: "Read against the intake feedback fixes; local ZIP, mocked GitHub and materialized snapshot regressions passed. Hosted acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "packages/ge-core/src/ge_core/plugins/skill2env/sources.py"
  - "packages/ge-core/tests/plugins/skill2env/test_sources.py"
  - "packages/ge-core/tests/plugins/skill2env/test_intake_feedback.py"
---

Source intake reads skill contents without executing them. GitHub selections freeze a commit and ZIP intake rejects traversal, links, special files and expanded-size violations. SkillHub discovery reads a cached GitHub index and downloads only the selected skill and its license assets.

Intake refuses file/directory collisions, corrupt compression and YAML nesting beyond 64 levels. A source may expose at most 32 skills before any snapshot is stored. Archive expansion, bundle inspection, copying and spool cleanup run off the API event loop. Executable bits come from GitHub or ZIP metadata; a shell suffix grants no permission. The local API stages bounded source spools beneath its configured bundle root, which remains an explicitly recorded control-plane disk write.

GitHub refusal tests verify that truncated inventories, declared-size mismatches and local spool failure write no source object. Local and stored snapshots retain the repository's execute bits. Discovery's ten-minute advisory cache and commit refresh are tested separately from immutable source admission.

GitHub import resolves the longest existing ref before selecting the folder, preserving slash-containing branch and tag names. Selected submodules fail admission instead of disappearing. License remapping refuses collisions with selected assets, and downloaded licenses preserve their execute bits.

Canonical source paths are limited to 255 UTF-8 bytes per component, 512 bytes overall and 32 components before host staging. GitHub JSON decoding and metadata spool cleanup run off the event loop. Unsupported ZIP compression already maps to the existing actionable refusal because `NotImplementedError` inherits `RuntimeError`; a real unsupported-method archive covers that behavior.

Multi-skill intake prepares and validates every snapshot before its first storage write. A valid first skill followed by invalid frontmatter writes no source object. Content-addressed storage has no batch transaction: a later storage failure can leave unreferenced content, and intake does not delete blobs that may be shared with other references.
