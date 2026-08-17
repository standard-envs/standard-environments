---
id: 113
title: App selection — pick the tools a task's environment mounts
spec: "§5.3, §8.4c, D9, D16, §5.3f, §5.3e"
depends_on: [018, 108]
estimate: L
---

## Context
You cannot author a task unless you have your tools. Tool selection is a precondition of
authoring, not a marketplace feature, which is why this sits in the authoring loop.

§5.3 specifies the mechanism in one sentence: "selecting apps in the workbench writes the
`[[environment.mcp_servers]]` entries and the corresponding install lines into
`environment/Dockerfile`." §8.4c adds the economics: a contributor's selection determines
which servers are built into the image, the resulting set is content-hashed, and an identical
selection resolves to a cached image so only novel combinations pay a build — "a task needing
three apps does not carry twenty."

**The data model is already built and this ticket must not rebuild it.** P0 shipped
`catalog_apps` with everything needed to generate both halves of that write —
transport, command, args, url, image_ref, install_lines, is_stateful, seed_data_digest,
state_dump_command — plus `catalog_app_domains`, `catalog_app_tools` (recorded at review
time, with `is_destructive`), and `catalog_app_credentials`
(`services/api/src/ge_api/db/tables/catalog.py:44,132,143,165`). The read route exists
(`GET /catalog/apps`, `routers/catalog.py:48`). 018 owns the build spec and the
content-addressed image build and explicitly excludes the selector: "Not in: the MCP selector
UI… this ticket assumes a selection has already been made."

What is missing is the selection itself. `tasks.app_slugs`
(`db/tables/tasks.py:144`) is *derived* — `_app_slugs`
(`services/api/src/ge_api/services/bundles.py:324`) reads it back out of
`[[environment.mcp_servers]]` at ingest. Nothing writes in the other direction.

## Scope
In:
- A browse-and-select surface over `catalog_apps`: filter by domain
  (`catalog_app_domains`), see the tool surface (`catalog_app_tools`, with destructive tools
  marked), see declared credentials (`catalog_app_credentials`) and whether the app is
  stateful. A contributor picking an app should be able to see what it can actually do before
  they pick it, which is the whole reason the tool surface was recorded at review time.
- Selection writes the bundle, not a side table. Per §5.3 and §5.3d's authoring invariant
  (the bundle is the task from the first keystroke): selecting an app appends its
  `[[environment.mcp_servers]]` entry to `task.toml` and its `install_lines` to
  `environment/Dockerfile`, through 108's write path, minting a new draft digest. Deselecting
  removes both. `tasks.app_slugs` stays derived — it is read back from the bundle exactly as
  it is today, and this ticket does not make it authoritative.
- Selection feeds 018's build spec. The selected set plus the base image is the build spec;
  its digest is the image tag; an identical selection is a cache hit. This ticket produces
  the spec and calls the builder; it does not build.
- **The five-verb contract is what makes generation mechanical** (D16, §5.3f item 2): "the
  workbench generates `task.toml` from the contract, so a contributor picks apps and gets
  correct healthcheck, MCP, collect, and artifact stanzas without hand-writing TOML." Generate
  all four stanzas, not just the MCP entries — a selection that produces MCP servers but no
  `collect` hook yields a task that grades empty, which 012's checker catches for images and
  nothing catches for bundles.
- Base-image selection alongside apps, filtered to certified images (012's `contract_ok`) and
  by origin (017). `ge-minimal` is a first-class choice for a task needing no apps at all —
  §5.3f item 3 requires the contract to degrade cleanly to almost-nothing, and a selector
  that forces an app choice contradicts that.
- **Stateful apps carry a grading consequence and the UI must say so.** §5.2a: a separate
  verifier container sees only copied artifacts, not live container state, so a task grading
  application state must dump it to an artifact path. `catalog_apps.state_dump_command` and
  `state_dump_path` exist precisely for this; selecting a stateful app should offer to wire
  the dump into the collect step rather than leaving the contributor to discover the
  constraint from a zero score.
- Per-run credential prompting for apps that declare one. §5.4: "catalog apps declare required
  credentials in their manifest; the platform prompts at run time and injects per-run, never
  persisting a contributor's key into an image." Reuse 101's vault and injection path;
  `catalog_app_credentials.third_party_api` flags the tasks whose grading depends on a live
  third-party API, which §5.4 says to flag at submission and prefer replayed equivalents.
- Naming: this is the **app catalog** (§5.3), not the marketplace catalog (§8.1) that
  `/catalog` in the web already claims (`web/src/app/(app)/catalog/page.tsx` is a stub for the
  lab's buying surface). Two different things share a word; pick a distinct route and label so
  a contributor and a lab are never looking at the same nav item expecting different things.

Not in:
- Building the image (018) or certifying it (012).
- Contributor-supplied MCP servers (114).
- Security review and promotion of an app into the shared catalog — **stays P3**, per the
  scope split in the README.
- Seeding the catalog with actual apps (115). This ticket is the surface; without 115 it has
  nothing to show but `ge-minimal`.

## Acceptance
```
uv run pytest services/api/tests/test_app_selection.py -q
```
passes, including:
- `test_selection_writes_both_halves` — selecting an app appends its
  `[[environment.mcp_servers]]` entry **and** its Dockerfile install lines, asserted by
  reading the draft bundle's files back. One without the other is a task that declares a
  server it never installed, which fails at run time with a confusing error.
- `test_deselect_is_a_clean_inverse` — select then deselect returns the bundle to its
  previous digest, byte for byte. 108's identical-content property makes this assertable.
- `test_generated_toml_includes_collect_and_healthcheck` — all four D16 stanzas, not just
  MCP entries.
- `test_stateful_app_wires_its_state_dump` — selecting an app with `is_stateful = true`
  produces a collect step referencing its `state_dump_path`.
- `test_selection_produces_a_stable_build_spec_digest` — same apps in a different selection
  order yield the same 018 build-spec digest. Order-dependence here would defeat the image
  cache §8.4c depends on.
- `test_app_slugs_stays_derived` — after selection, `tasks.app_slugs` matches what
  `_app_slugs` reads out of the bundle. Two sources of truth for the same list is the bug.

```
cd web && pnpm test && pnpm type-check
```
includes a selector test that a destructive tool is visibly marked and that an app declaring
a required credential shows it before selection, not after.

Manual, end to end: author a task in the workbench (108), select two apps, run 018's compose,
and run the task through 104 — the agent's shell tools must be able to read files the MCP
tool wrote, which is D9's core premise and was verified in the spike (§5.3a).

## Notes
- Catalog tables: `services/api/src/ge_api/db/tables/catalog.py:44` (`CatalogApp` — read its
  docstring first, it explains why transport/command/image are explicit columns: so an entry
  can generate *both* the TOML and the Dockerfile lines), `:132` (domains), `:143` (tools),
  `:165` (credentials).
- Existing routes: `services/api/src/ge_api/routers/catalog.py:48` (`GET /catalog/apps`),
  `:101` (propose), `:178` (review — that one is the P3 promotion path, not ours).
- Derived slugs: `services/api/src/ge_api/services/bundles.py:324` (`_app_slugs`). Note it
  already honours an explicit `[ge] app_slugs` override "since a task may install an app
  whose server name does not match its catalog slug" — the selector should write the override
  when that is the case rather than relying on name coincidence.
- Reference for a working multi-MCP layout: apex's eleven servers at
  `/Users/djb/Projects/datasets/data/harbor/apex-agents/environment/mcps/`. It is the shape
  we are composing instead of baking (§8.4c).
- §5.3a constraint to respect in generated images: the `mcp` SDK 2.0.0 removed `FastMCP`, so
  app images pin `mcp>=1.9,<2` or port to the new API.
- Spike proof that in-container stdio MCP works with the harness's native tools:
  `docs/spike/a3-mcp/` and its jobs under `docs/spike/jobs/a3mcp-1`, `a3mcp-2` (oracle 1.000).

## Spec gap
§5.3 says selection writes the MCP entries and the install lines, and §5.3f item 2 says the
workbench generates `task.toml` from the five-verb contract — but **no section defines the
generation rules**. Which stanza a stateful app contributes, how two apps' collect steps
compose into the single archive `collect` is specified to produce (§5.3f: "one archive, not
an artifact list"), and what happens when two selected apps want the same port or the same
`mcp <name>` are all undefined. The rules above are ours.

Second: **the app catalog and the marketplace catalog share a name** (§5.3 vs §8.1) and the
spec never distinguishes them in prose, which has already produced a route stub claiming
`/catalog` for the wrong one. Worth renaming one of them in the spec.
