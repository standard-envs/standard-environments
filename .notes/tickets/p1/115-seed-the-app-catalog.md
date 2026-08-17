---
id: 115
title: Seed the app catalog — a launch set worth selecting from
spec: "§5.3, §10 open question 5, D9, D16"
depends_on: [012, 113]
estimate: L
---

## Context
113 builds the selector. This ticket gives it something to show. Without it a contributor
browses an empty list, picks `ge-minimal`, and the feature the principal moved into P1 does
not exist in practice.

§5.3 is candid that this is unstarted work and that it is not engineering: "**catalog
curation is real work and unstarted.** Which applications, whether usable MCP servers exist or
we must write them, license compatibility for commercial redistribution, image size, and
seedability all need a research pass before P1. The shortlist above is direction, not a bill
of materials." §10 open question 5 restates it as unresolved and marks it "needed by P1",
adding two more unanswered questions: how many we maintain first-party versus accept from
contributors, and who security-reviews a contributed app image.

So this ticket is a research pass followed by a small number of real integrations, and its
first deliverable is a decision document, not code. The schema is waiting for it —
`catalog_apps` and its three child tables (P0) model everything a launch entry needs, and
`catalog/` at the repo root is an empty directory.

§5.3's direction, restated so the research has a starting point: favour real open-source
software an agent can genuinely operate and whose state we can seed and dump — office
(spreadsheets, documents, mail, calendar), data (Postgres, table/BI tools), business
(ERP/accounting, CRM, project tracking, chat), dev (git server, code execution, terminal),
web (headless browser, replayed search), verticals (EMR, document management). And explicitly
**not** the ArCo service set: "those wrap proprietary SaaS and aren't good enough."

## Scope
In:
- **A research pass, written down, before any image is built.** Per candidate: what it is,
  whether a usable MCP server exists upstream or we must write one, license and whether it
  permits commercial redistribution, image size, and how state is seeded and dumped. The
  last two decide whether an app is gradeable at all under D9's topology and are the ones
  most likely to eliminate an otherwise attractive candidate.
- **A launch set chosen from that pass and deliberately small.** Aim for enough breadth that
  a contributor in a few common domains finds something, not for coverage. Every entry costs
  ongoing maintenance, and a catalog of half-working apps is worse for authoring than a
  catalog of three that work — a contributor who picks a broken app discovers it as a failed
  metered run.
- Each entry is a complete `catalog_apps` row plus children: transport, command/args or
  localhost url, install lines, image ref, domains, the tool surface with destructive tools
  marked, declared credentials, and — for stateful apps — `seed_data_digest`,
  `state_dump_command`, and `state_dump_path`. The schema's own constraints enforce most of
  this: an app declaring neither command nor url is rejected (`transport_has_endpoint`), and
  a stateful app with no dump command is rejected (`stateful_app_dumps_state`), because it
  "would pass review and then fail every task that tried to use it."
- Seed data that makes an app worth operating. An empty CRM teaches an agent nothing and
  grades nothing; realistic seeded state is what makes a task about it a task. Seed data is
  content-addressed like everything else (`seed_data_digest` already exists).
- **We rebuild from the pinned commit; we never ship someone else's binary.** `source_repo_url`
  and `source_commit` are `NOT NULL` on the table for this reason, and §5.4 makes it explicit
  for promoted entries.
- Where no usable MCP server exists for an otherwise good app, either write a minimal one or
  drop the candidate — and say which, per app, in the decision document. Writing one is a real
  cost and it should be a visible choice rather than a discovery made three apps in.
- A verification pass per entry: a smoke task per app that mounts it, exercises one tool, and
  clears nop/oracle. An app in the catalog that has never been proven to run in a task is a
  claim, not a capability. This is also the fixture set 113's acceptance needs.
- Repo home: `catalog/` (currently empty) holds the definitions, seed data references, and any
  MCP servers we write, in a shape the ingest path can load — matching how P0 treats corpus
  definitions rather than inventing a second convention.

Not in:
- Contributed apps and their security review (§5.4 stage 2) — **P3**, per the README's split.
  114 covers a contributor bringing a server privately.
- Prebuilt per-app layers and cached popular combinations (§5.3, §8.4c). Worth doing when
  selection volume justifies it; 018's content-addressed build already makes it an
  optimization rather than a redesign.
- Paid or third-party components (§8.4's registry economy) — P3.

## Acceptance
The decision document lands first and names, per candidate considered: MCP server status,
license and redistribution verdict, image size, seed/dump story, and the accept-or-drop call
with its reason. A candidate dropped for licensing is as useful a record as one accepted.

```
uv run python -m ge_api.cli catalog load catalog/
psql -U ge -d ge -c "select slug, version, is_stateful, license_allows_commercial_redistribution from catalog_apps order by slug"
```
lists the launch set, and every row with `is_stateful = true` also has a non-null
`state_dump_command` (the constraint guarantees it; assert it anyway so a future migration
cannot relax it unnoticed).

```
uv run pytest services/api/tests/test_catalog_load.py -q
```
passes, including:
- `test_every_app_generates_valid_toml_and_dockerfile_lines` — each entry, run through 113's
  generator, produces a `task.toml` that `harbor` parses and Dockerfile lines that build.
  This is the property the whole selector depends on and it should be asserted per app, not
  per catalog.
- `test_load_is_idempotent` — re-loading changes no rows.
- `test_no_app_lacks_a_pinned_commit`.

```
uv run pytest services/api/tests/test_catalog_smoke_tasks.py -q -m docker
```
runs the per-app smoke tasks; each clears nop 0.0 / oracle 1.0 with zero exceptions. Marked
`docker` and skipped in CI per 019's rule, with the skip visible in the CI summary rather
than silent.

## Notes
- Table and constraints: `services/api/src/ge_api/db/tables/catalog.py:44` (`CatalogApp`),
  `:132` domains, `:143` tools, `:165` credentials. The module docstring explains the
  array-versus-child-table line used there — follow it rather than re-deciding per app.
- Propose route that already exists: `POST /catalog/apps`
  (`services/api/src/ge_api/routers/catalog.py:101`). A bulk loader should go through the same
  validation, not around it.
- Reference for a working eleven-server layout, including how servers are launched and staged:
  `/Users/djb/Projects/datasets/data/harbor/apex-agents/environment/mcps/` and the five-verb
  shim described in §5.3f. Apex bakes all eleven into one 20.6 GB image; we compose instead
  (§8.4c), so per-app layers must be independently installable.
- §5.3a constraints that will bite during packaging: `mcp` SDK 2.0.0 removed `FastMCP`, so pin
  `mcp>=1.9,<2` or port; and `no-network` is unsupported on local Docker, so an app's network
  isolation cannot be validated locally and must be checked on GKE.
- The verified Postgres sidecar `pg_dump` collect hook (§5.3a) is the working precedent for a
  stateful app's dump path — a legitimate architecture choice for a database-backed
  environment, chosen for how the app works and not as a trust mechanism (§5.3b).

## Spec gap
**This is the largest unresolved item the wave inherits, and the spec says so itself.** §10
open question 5 is open, §5.3's shortlist is "direction, not a bill of materials", and three
questions inside it have no answer anywhere: which applications make the launch set, how many
we maintain first-party versus accept from contributors, and who security-reviews a
contributed app image. This ticket answers the first for a launch set and deliberately leaves
the other two to the P3 promotion work.

Two consequences worth stating rather than absorbing:
1. **The estimate is soft.** "Research, then integrate N apps" is an L only if N is small and
   the research does not eliminate most candidates on licensing or seedability. If the pass
   finds that most attractive apps lack usable MCP servers, this becomes a programme of work
   and the wave should be told, not silently extended.
2. **§5.3 says the research pass is needed *before* P1.** It has not happened, and P1 now
   depends on it. That inversion is the honest reason this ticket is a risk rather than a
   task.
