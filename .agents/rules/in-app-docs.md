# In-App Documentation & PR Review Rules

1. Every numeric limit, CLI flag, path, UI label, and target binding in `services/api/src/ge_api/docs_seed/` or `web/src/lib/docs-targets.ts` must be verified against the code that enforces it before commit (`contracts.py`, `harness_package.py`, API routers, `cli/src/ge_cli/`, and `web/src/app/(app)/`).
2. Keep target capability gates (`audience` or `SETTINGS_SECTIONS` derivation) and route boundaries (`hostPaths`, `excludedPaths`) on `DOCS_TARGETS` entries in `web/src/lib/docs-targets.ts` rather than in reader or component filters.
3. Load the `in-app-docs` skill (`.agents/skills/in-app-docs/SKILL.md`) whenever adding or updating in-app guides, section bindings, or `data-docs-target` anchors.
4. When addressing automated PR reviews, wait for all active review checks on the current HEAD (`Code review/review`, `chatgpt-codex-connector`, and `Greptile Review`) to complete before pushing a combined fix commit so `cancel-in-progress` workflows do not restart mid-run.
