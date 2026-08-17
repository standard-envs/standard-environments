---
id: 203
title: Give `ng component publish` an artifact contract — bytes, not just a row
spec: "§4, §8.4, §5.4, §2"
depends_on: [005]
estimate: M
---

## Context
`POST /catalog/components` exists and takes a **client-supplied digest** with no artifact
attached (`services/api/src/ge_api/routers/catalog.py:284`, `ComponentCreate` in
`schemas.py:347`). The row records `kind`, `org/name/version`, `digest`, publisher, license,
and a `review_state` of `submitted` — and the platform never receives the thing the digest
describes. A registry that indexes artifacts it does not hold cannot rebuild them, cannot
verify them, cannot security-review them, and cannot hand them to anyone. §8.4 requires the
opposite: components are "versioned, content-hashed, manifest-validated, security-reviewed
before public listing", and §5.4 is explicit that we never promote a contributor-supplied
binary — approved entries are **rebuilt by us from the pinned commit**.

§4's `ng component publish` has the same shape of hole as `ng task submit` (202): a CLI verb
with no server contract. This ticket closes it for all four component kinds — catalog apps,
reward functions, custom harnesses, UI modules.

## Scope
In:
- Artifact upload on publish. The component payload (a source tree for a criteria package or
  a UI module; a build context for an image; a manifest plus source for a harness) is
  uploaded, stored through `ObjectStorage` by digest exactly as bundles are, and the digest is
  **computed server-side**. A client-supplied digest that disagrees is a 409 — the client
  proposes, the server decides, which is the same rule §2 applies to task bundles.
- Manifest validation per kind, rejecting at publish rather than at review:
  - `ui_module` — manifest with `id`, `name`, config schema, data requirements; must not
    import the API client (the §6.3 rule). A static check on the uploaded source is enough
    this wave.
  - `reward_function` — importable, exposes at least one rewardkit `@criterion`, declares its
    dependency set.
  - `harness` / `app` — pinned `source_repo_url` + `source_commit` (already columns on
    `catalog_apps`), plus the declared tool surface for an app.
- Immutability. `(org, name, version)` is published once; republishing the same version with
  different bytes is a 409, and a new version supersedes via the existing
  `superseded_by_component_id`.
- `ng component publish <path> --kind <kind>` in the CLI, printing the resolved digest and
  the review state it landed in.
- Component download for approved components, so the registry is usable by someone running
  plain Harbor (§8.4's argument for why contributing is attractive at all).

Not in:
- Running the security review itself — the checklist fields already exist on `mcp_intake`
  (`db/tables/catalog.py:255`) and app review is already an admin route
  (`routers/catalog.py:183`). This ticket feeds those, it does not automate them.
- Paid component mechanics. `is_paid` and `price_usd_cents` stay recorded and unenforced;
  §8.4 puts paid components post-prototype.
- Building or signing images from an approved component — that is the image work in
  017/018's line, not this one.

## Spec gap
§8.4 says components are "manifest-validated" and never says what a manifest is for three of
the four kinds. Only the app manifest is specified (§5.3: transport, tool surface, seed data,
statefulness), and only `catalog_apps` has columns for it. Reward functions, harnesses, and
UI modules are named as component kinds with no declared shape at all. This ticket proposes
the minimum above; the full manifest schema per kind belongs in `format/` alongside the task
profile and should be written into the spec rather than living in a validator.

Related, and worth deciding at the same time: a component's digest currently has no stated
computation. Task bundles have one (`harbor_content_digest`, asserted by 001/002). Components
should reuse it rather than inventing a second content-addressing scheme.

## Acceptance
```
uv run pytest services/api/tests/test_component_publish.py -q
```
passing, including:
- `test_publish_stores_artifact_and_computes_digest` — the returned digest matches a
  recomputation over the uploaded tree, and the blob is readable back from storage.
- `test_client_supplied_digest_mismatch_is_rejected`.
- `test_republishing_a_version_with_different_bytes_is_409`.
- `test_ui_module_importing_api_client_is_rejected`.
- `test_reward_function_without_a_criterion_is_rejected`.
- `test_approved_component_is_downloadable_and_submitted_is_not`.

```
cd cli && uv run pytest tests/ -q -k publish
uv run python -m ng_cli component publish ./example/demo-sheet --kind reward_function --dry-run
```
prints the digest it would publish and exits 0 without writing.

## Notes
- Table: `RegistryComponent` (`services/api/src/ge_api/db/tables/catalog.py:191`) —
  `digest`, `superseded_by_component_id`, `review_state`, `is_paid`, `price_usd_cents`.
- App tables it sits next to: `CatalogApp:44`, `CatalogAppTool:143`,
  `CatalogAppCredential:165`, `McpIntake:255`.
- Existing publish route and its schema: `routers/catalog.py:278`, `schemas.py:347`
  (`ComponentCreate`), `:360` (`ComponentRead`).
- Storage port: `packages/ge-core/src/ge_core/ports/storage.py`; local adapter
  `packages/ge-core/src/ge_core/adapters/local_storage.py`. 005 changes how trees are
  stored — publish should use whatever it lands on rather than reintroducing per-artifact
  archiving.
- First-party module manifests to validate against:
  `web/src/modules/{criteria-list,grade-panel,instruction-editor,transcript-viewer}/manifest.ts`
  and the contract in `web/src/modules/types.ts`.
- CLI app is typer (`cli/src/ng_cli/main.py:21`), with sub-apps registered at `:33` and `:38`
  — `component` is a third sub-app, not a flag on `task`.
