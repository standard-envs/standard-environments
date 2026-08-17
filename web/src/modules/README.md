# Modules

A module is a lazily-loaded React component that renders one capability from
typed props and nothing else. Modules compose into surfaces via layout config
(SPEC §6.3). This directory is the whole system:

| File | Role |
|---|---|
| `types.ts` | **The contract.** `ResourceMap`, `ActionMap`, `ACTION_CAPABILITY`, `ModuleProps`, `ModuleManifest`, `LayoutConfig`. |
| `registry.ts` | Manifest-only index. Implementations stay behind `manifest.load()`. |
| `layout.ts` | Zod schemas for layout config + whole-layout validation. |
| `host.tsx` | `ModuleHost` — resolves, validates, projects, gates, lazy-loads. |
| `<module-id>/manifest.ts` | Static metadata + config schema + `load` thunk. |
| `<module-id>/module.tsx` | The default-exported component. |

## The rule: modules may not import the API client

Enforced by `no-restricted-imports` in `eslint.config.mjs`, scoped to
`src/modules/**`. Blocked:

- `@/data/*` — the API seam (client, hooks, fixtures, layouts)
- `@tanstack/react-query` — no module owns a query or a mutation
- `next/navigation`, `next/router` — no module knows what page it is on

Allowed: `@/contracts` (types only), `@/components/ui/*`, `@/lib/utils`.

### Why

This is the single most expensive lesson from the predecessor codebase. Its
93 annotation views shared a `TaskDetailContext` with **75 fields**, and **87
of the 93 bypassed it to call the API directly anyway**. The result was 1,083
files and ~401k lines — 65% of that frontend — in which no two views fetched
the same thing the same way, and none could be refactored together.

The failure was not that the context was badly designed. It was that an
ambient data channel existed at all. Once a view *can* fetch, "this view needs
X" stops being a fact anyone can read, and the contract stops describing
reality. Every divergence after that is free.

So the fix is subtraction, and it has three consequences worth stating:

1. **A module's data requirements are legible without reading its code.**
   `requires: ["grade", "criteria"]` is the whole answer, and the host can
   check it before rendering.
2. **Modules are testable and embeddable by construction.** Props in, DOM out.
   The same module renders in a page, a drawer, a Storybook story, or a
   third-party host with no adapter.
3. **Widening the contract has a visible cost.** Adding a key to
   `ResourceMap` is a diff in a shared file that a reviewer sees. Adding a
   `fetch()` inside a module is a diff nobody sees. That asymmetry is the
   entire point.

### When a module needs something it does not have

That is a **contract bug**, not an integration problem. Fix it in the open:

1. Add the resource to `ResourceMap` (or the action to `ActionMap`, along with
   its entry in `ACTION_CAPABILITY` — the `Record` is exhaustive, so you
   cannot skip that decision).
2. Add it to the module's `requires` / `writes`.
3. Make the host supply it.

The host renders a loud error card naming the missing key rather than an empty
state, specifically so this cannot be quietly worked around.

## Capability gating

Two independent layers, both required:

- **The host strips writes.** `ModuleHost` replaces any action whose required
  capability the viewer lacks with a shape-compatible no-op. A module cannot
  mutate even if it tries. This does not depend on module authors behaving,
  which is what makes it a security property rather than a convention.
- **The module hides affordances.** `capabilities` is in props so a module can
  render a disabled control or omit it. A button that silently does nothing is
  worse than no button.

Which capability each action needs is declared once, centrally, in
`ACTION_CAPABILITY` — not per module, so two modules can never disagree about
the same write.

## Adding a module

```ts
// src/modules/my-module/manifest.ts
export const myModuleManifest = defineModule({
  id: "my-module",
  name: "My module",
  description: "…",
  version: "1.0.0",
  configSchema: z.object({ dense: z.boolean().default(false) }),
  requires: ["task"],
  writes: ["task.setTitle"],
  load: () => import("./module"),
});
```

Register it in `registry.ts`, then place it in a layout. `defineModule` uses
`const` type parameters, so `ModuleProps<Config, "task", "task.setTitle">` is
derived from the manifest rather than restated — a mismatch between what a
module declares and what it reads is a type error.
