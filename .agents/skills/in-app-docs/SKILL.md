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

- **Task & Harness contracts / limits**: `packages/ge-core/src/ge_core/domain/contracts.py`, `packages/ge-core/src/ge_core/harnesses/harness_package.py`
- **API & Settings limits**: `services/api/src/ge_api/routers/api_keys.py`, `services/api/src/ge_api/routers/orgs.py`, `services/api/src/ge_api/routers/repo_tasks.py`, `packages/ge-core/src/ge_core/credentials/usage.py`
- **CLI subcommands & scaffold outputs**: `cli/src/ge_cli/`
- **UI labels, tabs & lazy-loaded sections**: `web/src/app/(app)/`

## 2. Single Source of Truth in `DOCS_TARGETS`

1. Register every target key in `web/src/lib/docs-targets.ts` (`DOCS_TARGETS`).
2. Put capability gates (`audience: "admin" | "write" | "all"` or derivation from `SETTINGS_SECTIONS`) and route boundaries (`hostPaths`, `excludedPaths`) directly on the `DOCS_TARGETS` row — never in ad-hoc sets in `docs-reader.tsx`.
3. If a `data-docs-target` element is conditionally unmounted on a sub-route (e.g., `/harnesses/versions/[id]`), add that sub-route to `excludedPaths` on the `DOCS_TARGETS` entry so `docsTargetHostsPath` navigates back to a host route on reveal.
4. Ensure any section container with `data-docs-target` that can be revealed programmatically has `tabIndex={-1}` so `DocsProvider` can focus it.

## 3. Seed Format & Migration Invariants

1. `services/api/src/ge_api/docs_seed.json` is a list of relative file paths (`docs_seed/<slug>.json`).
2. Every `targets` entry in `docs_seed/<slug>.json` must reference a registered `DOCS_TARGETS` key and a `block_id` that exists in that file's `blocks` array (or `null` for a page-level fallback).
3. Use ` -- ` instead of em dashes (`—`) in seeded guide prose, and keep prose concise and action-oriented (load `writing-core` and `writing-documentation`).
4. When splitting or renaming a seeded guide slug or moving target keys between guides, update `docs_pages.py` / `docs_seed.py` so existing databases with the legacy slug (in draft or published revisions) transfer or retire the moved target keys cleanly.

## 4. Verification Commands

Run these targeted checks before committing:

```bash
cd web && npx vitest run src/lib/docs-context.test.tsx src/components/docs/docs-reader.test.tsx && npx tsc --noEmit
uv run pytest services/api/tests/test_docs_seed.py
```
