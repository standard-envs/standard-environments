---
id: 213
title: Lab console — catalog, RFQs, deliveries, on the real API
spec: "§6.2, §6.4, §8.1, §8.2, §8.1a, VISION_RFC §3"
depends_on: [201, 205, 206, 207, 019]
estimate: L
---

## Context
The lab has no product. `/catalog` and `/bench` are `RouteStub`s
(`web/src/app/(app)/catalog/page.tsx`, `bench/page.tsx`), there is no `/rfqs` route in the nav
at all (`web/src/lib/nav.ts`), and the entire data layer is fixtures behind a seam:
`web/src/data/client.ts` is "the shape of an eventual `openapi-fetch` call" resolving
`fixtures.ts` behind a 120 ms delay. That was the right call for the workbench prototype and it
is not a product a lab can buy through.

§6.2's rule holds and this ticket must not break it: **one route tree, no role segments.** A
lab console is capability-gated rendering on `/catalog`, `/rfqs`, and `/deliveries`, never a
second copy of a page for a second role. rl-studio's nine parallel page trees, with ~40 files
existing only to pass a role string around, are the thing being avoided.

§6.4 is also binding: design comes before the module contract, and P-design gates real
frontend work. This ticket is the *lab* half of that output — it should not start until the
catalog and RFQ-detail screens from §6.4's screen list have been prototyped, and it should
read the module contract off those screens rather than inventing panels.

## Scope
In:
- Swap `web/src/data/client.ts` from fixtures to the generated `openapi-fetch` client for the
  market endpoints only, keeping the seam intact — hooks, host, and modules stay untouched,
  which is the property that file's docstring promises. Fixtures remain for anything not yet
  served.
- `/catalog` — faceted browse (domain tags, license, price band), listing detail with sample
  tasks, and the purchase action. Lab and admin only, matching the existing nav predicate,
  with the server-side entitlement (206) as the real boundary and the nav as convenience.
- `/rfqs` — post an RFQ (spec markdown, tags, volume, price band, verification standard,
  required apps), track claims and submissions against it, and see the acceptance bar's
  per-check result on each submission (204). New nav entry, visible to lab, contributor, and
  admin with different content — one route, one component tree, capability-gated sections.
- `/deliveries` — what this lab has access to and why (grant provenance: purchase, sample,
  RFQ delivery), and the package export flow from 207: pick a SKU, build, download, with the
  package's contents itemised so a buyer knows what they got.
- Sample-versus-purchase is visible everywhere it differs: a sample can be browsed and
  replayed, not exported (§5.5, 206).
- Loading, empty, and refused states are real. A 404 for an unentitled task must render as
  "not available", never as an error boundary — the server deliberately does not leak
  existence and the UI must not undo that.

Not in:
- Contributor-side surfaces (214).
- Benchmark UI (`/bench`) — 211 provides the data; the surface follows the design phase.
- Payment UI beyond recording a purchase (no processor exists).
- New modules in `web/src/modules/`. If a screen needs one, that is a module ticket read off
  the design, not a panel improvised here.
- Design tokens or a component library beyond what `web/src/components/ui/` already carries.

## Acceptance
```
cd web && pnpm check
```
clean (`type-check`, `lint`, `build`).

```
cd web && pnpm test
```
passing, with vitest coverage (harness from 019) including:
- `catalog-page` renders facets and filters against a mocked client.
- `entitlement-states` — a task without a grant renders "not available", not an error.
- `sample-grant-hides-export` — the export action is absent for a sample-only listing.
- `rfq-form` posts the verification standard fields it collects.
- `nav-visibility` — `/catalog` is absent for a contributor identity, present for lab and
  admin.

```
cd web && pnpm exec playwright test tests/e2e/lab-purchase.spec.ts
```
one end-to-end path against a seeded local server: log in as the dev lab identity, browse the
catalog, open a listing, purchase, and see the task appear under `/deliveries`.

## Notes
- API seam and its promise: `web/src/data/client.ts` (top-of-file docstring), hooks in
  `web/src/data/hooks.ts` (TanStack Query, `queryKeys` at `:17`), fixtures in
  `web/src/data/fixtures.ts`.
- Route tree and shell: `web/src/app/(app)/layout.tsx`, `web/src/components/app-shell.tsx`,
  nav predicate list at `web/src/lib/nav.ts` (`NAV`, `visibleNav`).
- Identity in the browser: `web/src/lib/identity.tsx`, `web/src/lib/identity-store.ts` — the
  dev-header seam (D2), so "log in as a lab" is a header switch this wave.
- Module host and contract, if a panel is needed:
  `web/src/modules/{host.tsx,types.ts,registry.ts,layout.ts}`; existing modules under
  `web/src/modules/*/manifest.ts`.
- Generated types come from `mise openapi`'s equivalent here — regenerate whenever 201–207
  change a route; operation ids are stable by construction
  (`services/api/src/ge_api/main.py:_operation_id`).
- Repo frontend rules that apply: no hardcoded colors (use the tokens in
  `web/src/app/globals.css`), shadcn components over bespoke ones.
- 019 is what makes `pnpm test` and the playwright run exist at all; do not invent a second
  test harness here.
