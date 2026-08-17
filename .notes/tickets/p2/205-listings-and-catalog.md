---
id: 205
title: Listings and the catalog — customer-visible, never public
spec: "§8.1, VISION_RFC §6, §6.2, D17, §8.6 (provenance)"
depends_on: [007, 202]
estimate: M
---

## Context
The catalog is the lab's buying surface and the contributor's "what should I build" signal
(§8.1, VISION_RFC §5). Its schema is in place — `listings`, `listing_sample_tasks`,
`listing_domain_tags` (`services/api/src/ge_api/db/tables/market.py:35-105`) — along with the
one invariant that matters commercially: `LISTING_PROVENANCE_TRIGGER`
(`db/tables/tasks.py:186`) refuses at the database level to list a task whose provenance is
`benchmark_reference`, so the converted apex corpus cannot be sold or leaked into a lab's
hands by any write path, including a backfill script at 2am.

What is missing is everything above the tables: no route creates a listing, nothing publishes
or delists one, and `/catalog` in the web app is a `RouteStub`
(`web/src/app/(app)/catalog/page.tsx`) whose only real behaviour is the nav predicate that
gates it to `lab` and `admin` (`web/src/lib/nav.ts`).

"Customer-visible, never public" is the load-bearing property here (VISION_RFC §6): labs see
exactly what kind of tasks measure them, while the task pool stays out of public training
data. That has to be a query-layer rule for the same reason 007's visibility is — a filter
that lives in a page component is a filter that the second read path forgets.

## Scope
In:
- Listing lifecycle service + routes: create (contributor, on an `accepted` task version
  they own), publish, delist, and price/license edit while `draft`. `draft → published →
  delisted` only; a delisted listing is never re-published, a new one is created — the
  same reasoning that makes a task version immutable.
- Preconditions at create, all 4xx with the specific reason: the task version is `accepted`,
  the caller is its contributor or admin, provenance is sellable (the trigger is the backstop,
  not the error message), and the sample tasks named are ones the contributor owns.
- Catalog read surface: `GET /catalog/listings` with facets over `listing_domain_tags`,
  license, price band, and domain; `GET /catalog/listings/{id}` with sample task ids.
  Restricted to `lab` and `admin` in the query layer. A `contributor` sees their **own**
  listings through a contributor-scoped route, never through the catalog route — that is the
  distinction "customer-visible, never public" is actually making.
- Sample access: viewing a listing grants nothing; requesting its samples mints
  `source = sample` grants for the named sample tasks (206 owns grant mechanics). Samples are
  free to view and free to replay per §5.5.
- `web/src/lib/nav.ts` gets `/rfqs`; `/catalog` stays lab+admin. Route stubs are replaced in
  213, not here.

Not in:
- Purchase. Creating a grant from a purchase, and the money, are 206 and 209.
- The delivered package (207).
- Benchmark-only listings feeding suite composition (210).
- Frontend beyond the nav entry (213).

## Spec gap
**Exclusive licensing has no defined effect.** `LicenseKind.EXCLUSIVE` exists in the model
(`packages/ge-core/src/ge_core/models/market.py`) and §8.1 lists it as one of three license
values, but the spec never says what an exclusive sale *does*: whether the listing delists
automatically, whether the task may still appear in a benchmark suite, whether a second lab
may buy it, and what happens to sample grants already issued to other labs. Every one of
those is a data-model consequence, not a policy footnote. This ticket implements
`non_exclusive` and `benchmark_only` fully and records `exclusive` while refusing to sell it
until the semantics are settled — better a 501 than a wrong sale.

**Which labs see which listings is also unspecified.** VISION_RFC §6 says customer-visible;
it does not say *all* customers. Per-lab catalog scoping (an allowlist, an account tier, or
nothing) is a product decision with a schema attached. This ticket implements "every `lab`
sees every published listing" and flags it as the assumption it is.

## Acceptance
```
uv run pytest services/api/tests/test_listings.py -q
```
passing, including:
- `test_listing_requires_accepted_task` — a `submitted` or `changes_requested` version is
  refused.
- `test_benchmark_reference_task_cannot_be_listed` — asserts the database trigger fires, so
  the guarantee is proven at the level it is claimed at, not at the route.
- `test_contributor_cannot_list_another_contributors_task`.
- `test_catalog_route_forbidden_for_contributor` and
  `test_contributor_sees_own_listing_on_contributor_route`.
- `test_publish_then_delist_cannot_republish`.
- `test_sample_request_mints_sample_grants_for_named_tasks_only`.
- `test_exclusive_listing_cannot_be_purchased_yet` — explicit 501 with the gap named, so the
  hole is visible in the test suite rather than in a comment.
- `test_facet_filter_by_domain_tag_and_license`.

```
cd web && pnpm type-check && pnpm lint:fix
```
clean after the regenerated contracts land.

## Notes
- Tables: `Listing` (`db/tables/market.py:35`), `ListingSampleTask:73`,
  `ListingDomainTag:94` (its own table because faceted browse queries from the tag side).
- The provenance trigger and its rationale: `db/tables/tasks.py:170-186`; `TaskProvenance` is
  documented at `packages/ge-core/src/ge_core/models/task.py:31`.
- Role dependencies: `services/api/src/ge_api/deps.py:177-180`.
- Catalog router already exists for *apps and components* (`routers/catalog.py`) — listings
  are a different noun under the same prefix, or a `/market` router. Pick one and keep
  operation ids stable (`main.py:_operation_id`).
- 007 introduces `tasks.visibility` with a `listed` value that only review may set; listing
  publication is the event that should set it. Do not add a second flag meaning the same
  thing.
- Web: `web/src/app/(app)/catalog/page.tsx`, `web/src/lib/nav.ts`, generated client in
  `web/src/data/client.ts` + `web/src/contracts/index.ts`.
