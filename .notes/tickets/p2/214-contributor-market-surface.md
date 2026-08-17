---
id: 214
title: Contributor market surface — open RFQs, claims, submissions, earnings
spec: "§6.2, §6.4, §8.2, §8.1, §8.8, VISION_RFC §3, §5"
depends_on: [201, 202, 209, 019]
estimate: M
---

## Context
§6.2 gives the contributor four things to see: "workbench, my submissions, open RFQs,
earnings". The workbench exists in prototype form
(`web/src/app/(app)/tasks/[id]/workbench.tsx`); the other three do not exist anywhere. A
contributor today cannot discover what a lab is asking for, cannot claim a slot, cannot see
where a submission is in review, and cannot see what they are owed.

That is the demand-signal half of the marketplace. VISION_RFC §5 makes the catalog "a signal
generator: what sells tells contributors what to build next" — a signal with no surface is not
a signal. And §5's economics only work if the contributor can see the cost side too: they
carry upfront cost, so "what did this task cost me and what has it earned" needs to be legible
rather than inferred from a bank statement that does not exist yet.

Same constraints as 213: one route tree, capability-gated (§6.2), and gated on §6.4's design
phase for the screens it touches — the RFQ detail screen is explicitly on §6.4's list as "the
contributor's 'what should I build' surface".

## Scope
In:
- `/rfqs` (contributor view of the same route 213 introduces): open and accepting RFQs with
  their domain tags, price band, target volume, remaining slots, verification standard, and
  deadline. Claim and withdraw actions with the slot accounting visible — a contributor must
  see that a slot is reserved for them and when the reservation expires (201).
- `/submissions` — my submissions across all channels, with review state, reviewer feedback
  anchored where the reviewer put it (`review_comments.anchor` is a bundle path or criterion
  id, and rendering it anywhere other than next to the thing it is about wastes the design),
  the RFQ or catalog target (202), and the resubmission path.
- `/earnings` — credited, paid, and outstanding, each drilling into the ledger entries behind
  it (209). Figures derived from entries, never from a cached balance; the UI must not invent
  a total the server did not compute.
- Listing management for the contributor's own accepted tasks: create, price, license, choose
  sample tasks, publish, delist (205's contributor-scoped routes — **not** the lab catalog
  route).
- Cost visibility on a task: what self-testing has spent against it (`cost_attribution`), so
  §5's "contributors carry upfront cost" is a number they can see rather than a policy they
  discover.

Not in:
- The lab console (213) and the benchmark surface (211).
- The authoring workbench itself, agent-assisted authoring, or the credential vault — P1
  surfaces this one links to and does not duplicate.
- Payout initiation. `payout` is a stub kind in the ledger (§8.8) and must not grow a button
  that implies money moves.
- New modules; same rule as 213.

## Acceptance
```
cd web && pnpm check
```
clean.

```
cd web && pnpm test
```
passing, including:
- `rfq-list-contributor` — only `open` and `accepting` RFQs render for a contributor identity;
  a closed one is absent rather than greyed out (the server does not return it).
- `claim-flow` — claiming shows the reservation and its expiry; the action disables when the
  RFQ has no remaining slots.
- `submissions-list` renders review comments against their anchors.
- `earnings-drilldown` — each figure links to the entries that produced it, and no total is
  computed client-side.
- `listing-form-blocks-unaccepted-task` — the create action is unavailable for a task version
  that is not `accepted`.

```
cd web && pnpm exec playwright test tests/e2e/contributor-rfq.spec.ts
```
one end-to-end path: dev contributor identity opens an accepting RFQ, claims a slot, submits a
validated task against it, and sees it in `/submissions` with the RFQ named.

## Notes
- Existing contributor surface to sit beside, not rewrite:
  `web/src/app/(app)/tasks/[id]/workbench.tsx`, `web/src/app/(app)/tasks/page.tsx`.
- Nav: `web/src/lib/nav.ts` — add `/rfqs`, `/submissions`, `/earnings` with predicates; the
  file's docstring is the rule this ticket is held to (one route tree, no role segments).
- Data seam: `web/src/data/client.ts` + `hooks.ts`; 213 converts the market calls to the
  generated client first, so land after it or coordinate the swap.
- Review feedback shape: `services/api/src/ge_api/db/tables/review.py:125` (`ReviewComment`,
  `anchor`, `position`) and `schemas.py:239` (`ReviewCommentRead`).
- Ledger reads: 209's `/earnings`; entries at
  `services/api/src/ge_api/db/tables/ledger.py:30`, cost at `:71`.
- Identity switching in dev: `web/src/lib/identity.tsx` (the `X-Dev-User` seam, D2).
- Frontend rules: no hardcoded colors, shadcn first, `web/src/components/ui/`.
