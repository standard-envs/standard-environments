---
name: in-app-docs
description: >-
  Update and wire in-app documentation guides (services/api/src/ge_api/docs_seed/*.json),
  contextual targets (web/src/lib/docs-targets.ts), and data-docs-target anchors.
  Use whenever adding or updating in-app guides, section bindings, or UI documentation targets.
---

# In-App Documentation Maintenance

Use this workflow whenever updating starter guides in `services/api/src/ge_api/docs_seed/` or contextual bindings in `web/src/lib/docs-targets.ts`.

## 1. Ground Every Fact in Code Before Writing Prose

Never write limits, CLI commands, file paths, or UI labels from memory. Verify each claim against its source of truth:

- **Task & Harness contracts / limits**: `packages/ge-core/src/ge_core/plugins/skill2env/contracts.py`, `packages/ge-core/src/ge_core/harness_package.py`, `packages/ge-core/src/ge_core/repo_tasks.py`
- **API & Settings limits**: `services/api/src/ge_api/services/api_keys.py`, `services/api/src/ge_api/routers/settings.py`, `services/api/src/ge_api/routers/orgs.py`, `packages/ge-core/src/ge_core/credentials/usage.py`
- **CLI subcommands & scaffold outputs**: `cli/src/ge_cli/`
- **UI labels, tabs & lazy-loaded sections**: `web/src/app/(app)/`

## 2. Single Source of Truth in `DOCS_TARGETS`

1. Register every target key in `web/src/lib/docs-targets.ts` (`DOCS_TARGETS`).
2. Put capability gates (`audience: "admin" | "write"`) and route boundaries (`hostExactPaths` for exact routes, `hostPaths` for prefix matches, `excludedPaths` for literal prefix exclusions, and `excludedPathPatterns` for regex exclusions on dynamic segments) directly on the `DOCS_TARGETS` row so `docsTargetAccessible` and `docsTargetHostsPath` enforce them from one registry -- never in ad-hoc sets in `web/src/components/docs/docs-reader.tsx`.
3. If a `data-docs-target` element is conditionally unmounted on a sub-route, exclude its literal prefix via `excludedPaths` (e.g., `"/harnesses/versions"` for `/harnesses/versions/[id]`) or match dynamic segments via `excludedPathPatterns` on the `DOCS_TARGETS` entry so `docsTargetHostsPath` navigates back to a host route on reveal.
4. Ensure any section container with `data-docs-target` that can be revealed programmatically has `tabIndex={-1}` so `DocsProvider` (`web/src/lib/docs-context.tsx`) can focus it.

## 3. Seed Format & Migration Invariants

1. `services/api/src/ge_api/docs_seed.json` is a list of relative file paths (`docs_seed/<slug>.json`).
2. Every `targets` entry in `services/api/src/ge_api/docs_seed/<slug>.json` must reference a registered `DOCS_TARGETS` key and a `block_id` that exists in that file's `blocks` array (or `null` for a page-level fallback).
3. Use ` -- ` instead of em dashes (`—`) in seeded guide prose, lead each section with what the surface does and how the reader uses it, order procedural steps in execution order, and name exact UI labels, CLI flags, and limits.
4. When splitting or renaming a seeded guide slug or moving target keys between guides, update `services/api/src/ge_api/services/docs_pages.py` and `services/api/src/ge_api/services/docs_seed.py` so existing databases with the legacy slug (in draft or published revisions) transfer or retire the moved target keys cleanly.

## 4. Verification & Review Batching

Run only the checks that exercise the surfaces changed in your diff (from the repository root):

- When `web/` target definitions or documentation components change, run the affected test file(s) and `tsc`:
  ```bash
  python3 scripts/suite_lock.py -- bash -c 'cd web && npm exec -- vitest run src/lib/docs-context.test.tsx src/components/docs/docs-reader.test.tsx && npm exec -- tsc --noEmit'
  ```
- When `services/api/src/ge_api/docs_seed*` or API docs services change (plus the cross-surface `DOCS_TARGETS` registry test when seed `targets` bindings change; `tsc` is not needed for JSON-only edits):
  ```bash
  GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/ge_test_<ticket>" python3 scripts/suite_lock.py -- uv run pytest services/api/tests/test_docs_seed.py
  python3 scripts/suite_lock.py -- bash -c 'cd web && npm exec -- vitest run src/lib/docs-context.test.tsx -t "connects seeded guide targets to registered DOCS_TARGETS"'
  ```

When addressing automated PR reviews, wait for all active review checks on the current HEAD (`Code review/review`, `chatgpt-codex-connector`, and `Greptile Review`) to complete before pushing a combined fix commit so `cancel-in-progress` workflows do not restart mid-run.
