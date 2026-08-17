---
id: 307
title: Component registry publishing flow — one path for all five component kinds
spec: "§8.4, §4 (`ng component publish`), §2 (`registry-index/`)"
depends_on: [301, 303]
estimate: M
---

## Context
§8.4 defines the registry as **one publishing flow** across every contributable type: catalog
apps, reward functions, custom harnesses, and UI modules — with a fifth, environment base image
build contexts, already present in the code's `ComponentKind`
(`packages/ge-core/src/ge_core/models/catalog.py:131`). Each is "versioned, content-hashed,
manifest-validated, security-reviewed before public listing."

§4 lists `ng component publish` as the entry point and the CLI has no such command
(`cli/src/ng_cli/main.py` implements `task init/validate/run/grade`, `criteria list`, and
`doctor`). Server-side, `RegistryComponent` and a `create_component` route exist
(`services/api/src/ge_api/db/tables/catalog.py:191`,
`services/api/src/ge_api/routers/catalog.py:284`), but nothing validates a manifest, computes a
content digest over the component's own bytes, or stores those bytes anywhere.

The reason to build it properly is §8.4's own claim: "base images and harnesses are useful to
anyone running plain Harbor — the registry is a contribution to the open ecosystem, not only to
our platform, which is what makes contributing to it attractive." A registry whose components
only work inside our product is a much smaller thing than the one the vision describes, and it
is the difference between a contributor economy and a plugin folder.

## Scope
In:
- **`ng component publish`**: package the component directory, validate its manifest, compute
  the content digest, upload, create the registry row. Same canonicalization discipline as the
  bundle digest — 018 already makes this point about build specs, and a third digest algorithm
  in this codebase would be two too many.
- **A per-kind manifest schema**, validated at publish. The table deliberately carries no
  per-kind blob — its docstring explains that kind-specific content is content-addressed in
  object storage and referenced by digest, "which keeps this table normalized while letting
  each kind's manifest evolve on its own schedule." Honor that: manifests live with the
  content, not in Postgres.
- **Content storage by digest** through the existing storage port
  (`packages/ge-core/src/ge_core/ports/storage.py`), reusing 005's store-by-reference
  discipline rather than copying bytes around.
- **Version identity.** `(org, name, version)` is already unique (`catalog.py:202`). Publishing
  the same version with different bytes is refused; `superseded_by_component_id` (`:249`) is how
  a replacement is expressed.
- **Review routing on publish.** A component enters `private` (301) and, for kinds that execute
  code — apps, harnesses, reward functions, base images — must clear 303/304 before it can be
  set `community`. UI modules have a different boundary (309) and must not be waved through on
  the strength of a container scan that does not apply to them.
- **`ng component install <ref>`** — resolve `org/name@version`, verify the digest, place it
  where a task bundle or a local Harbor checkout can use it. A registry you can publish to but
  not consume from is a database.
- **`/registry` page** (`web/src/app/(app)/registry/page.tsx` exists as a stub): browse by kind,
  see manifest, version history, publisher, review state, license, and visibility.

Not in:
- Paid components and revenue share (310) — `is_paid` and `price_usd_cents` exist
  (`catalog.py:239`) with their constraint; the mechanics do not.
- Publishing outward to Harbor's registry (§8.7 "Promotion outward") — different artifact,
  different channel, and a task/dataset path rather than a component one.
- Dependency resolution between components. A component may name another by digest; solving a
  version graph is not v1 and the spec never asks for one.

## Acceptance
```
ng component publish ./my-criteria --kind reward_function --org <org> --name <name> --version 0.1.0
```
validates the manifest, prints the content digest, and creates the row at `private`.

```
ng component install <org>/<name>@0.1.0 --into ./task/tests
ng component publish ./my-criteria --version 0.1.0     # again, one byte changed
```
the install verifies the digest before writing; the second publish is refused with a
same-version-different-bytes error.

```
uv run pytest services/api/tests/test_component_publish.py cli/tests/test_component.py -q
```
passes, including: a manifest missing a required field for its kind fails before upload; two
publishes of identical content produce the same digest; a component is `private` on publish
regardless of what the caller requested; an unreviewed executable-kind component cannot be set
`community` (301's constraint, asserted from the publish path).

## Spec gap
**§8.4 says components are "manifest-validated" and never says what a manifest contains for any
of the five kinds.** That adjective is the entire extension contract for third parties. Each
kind needs its fields written down before contributors depend on them: an app manifest is
largely `AppDefinition`'s shape and is closest to solved; a reward function needs its criterion
ids, dependencies, and target rewardkit version; a harness needs its agent interface, credential
requirements, and which Harbor agent contract it implements (308); a UI module needs the
resource and action keys from `web/src/modules/types.ts` (309); a base image build context needs
its declared verbs and verb prefix (D16). Propose writing all five into §8.4 as a table before
this ticket freezes the schemas — changing a manifest format after third parties have published
against it is the expensive kind of mistake, and it is the one this wave is most likely to make.

## Notes
- `ComponentKind` already has five values including `ENVIRONMENT_IMAGE`'s build-context framing,
  and its comment explains why the component is the *source*, never the image bytes. Do not add
  a sixth kind without the same reasoning.
- `services/api/src/ge_api/services/bundles.py` is the reference for how content-addressed
  ingest already works here; the component path should read as a sibling of it.
- The `ng` CLI is typer-based (`cli/src/ng_cli/main.py`); `ge_api.cli` is argparse and explains
  why at `services/api/src/ge_api/cli.py:19`. Contributor-facing commands go in `ng`.
