---
type: architecture
title: "Documentation authoring"
description: "Operator drafts, publication and revision-aware editing."
resource: "web/src/components/docs/docs-editor-visual.tsx"
status: draft
tags: [architecture, web, documentation]
sources:
  - resource: "okf/architectures/in-app-docs.md"
  - resource: "okf/architectures/docs-rendering.md"
covers:
  - "web/src/components/docs/docs-editor*"
  - "web/src/components/docs/docs-discussion*"
  - "web/src/components/docs/docs-feedback*"
  - "web/src/components/docs/docs-contributions.test.tsx"
  - "web/src/app/(app)/docs/**/edit/page.tsx"
  - "services/api/src/ge_api/docs_seed.json"
  - "services/api/src/ge_api/docs_seed/*.json"
  - "services/api/src/ge_api/services/docs_seed.py"
  - "services/api/tests/test_docs_seed.py"
---

# Documentation authoring

Admin and Dev operators create and edit private drafts in a full-screen BlockNote
editor. Edits preserve block IDs, support image upload and Mermaid preview, and
are saved after 900 ms without further edits. Publishing requires an explicit
operator action after the current local snapshot has been saved.
Opening an existing editor loads its draft and complete hierarchy before enabling
editing. A failed load offers Retry; each attempt cancels the preceding request.

Every save, publication and restore uses the expected draft revision. A conflict
halts autosave and keeps local work until the operator chooses a resolution.
Recovery stays in memory for the current operator across in-app navigation; role
change, sign-out and shell unmount clear it. History restores a selected revision
as a private draft rather than publishing it.

## Discussion and review

Readers can comment on a page or select a passage and suggest changes. Comments
keep their original revision and show earlier text when its anchor changes.
Operators review contributions in a queue. Acceptance creates a private draft;
publication remains a separate action. Decisions show the recorded operator ID,
name and time when present; older decisions without those fields remain unknown.

## Initial guides

Seven checked-in guides (`getting-started`, `tasks` titled `Evaluations`, `harnesses`,
`benchmarks`, `runs`, `campaigns`, and `credentials`) distill the cited OKF notes in
application navigation order and are maintained manually. `Evaluations` (`tasks`) and
`Harnesses` (`harnesses`) are separate top-level guides with section-level context targets
across `Evaluations`, `Harnesses`, and `Settings`.
An operator can import missing guides as private drafts; import never publishes or
replaces an existing page. When importing onto an installation that still holds a
legacy starter guide (`tasks-and-harnesses`, `starting-runs`, `results`, `benchmarks`,
or `task-qa`) whose targets moved to a separate starter guide (`tasks`, `harnesses`,
`runs`, `campaigns`, or `benchmarks`), import retires the split target bindings from the
legacy guide's draft revision so the new drafts receive their route bindings, and
publishing a replacement guide transfers its published bindings from the legacy guide's
published revision.
Historical published slugs retain their page identity
and remain valid parent references. If all guides already exist, import opens a
matching private editor by stable ID.
Concurrent imports serialize before checking which guides exist. Campaign and human
review context links target their corresponding guide headings. If the new-page form has
entered fields, an operator confirms before importing; while a request is pending,
leaving the form prevents its completion from redirecting back into the editor.
Created and imported drafts retain the originating workspace and selected passage
through the editor return link.
