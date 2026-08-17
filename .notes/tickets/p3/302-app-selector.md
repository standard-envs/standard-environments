---
id: 302
title: App selector — turn an app selection into a build spec and a generated task.toml
spec: "§5.3, §5.3f, §8.4c, D16"
depends_on: [012, 017, 018, 301]
estimate: M
---

## Context
018 builds a task's agent image from an MCP selection and says plainly what it does not do:
"the MCP selector UI, and the security review that gates a GitHub-sourced MCP into the public
catalog. This ticket assumes a selection has already been made and approved." This ticket is
the first half of that exclusion.

Two spec sentences define the work. §5.3: "Selecting apps in the workbench writes the
`[[environment.mcp_servers]]` entries and the corresponding install lines into
`environment/Dockerfile`." §5.3f item 2: "The workbench generates `task.toml` from the
contract, so a contributor picks apps and gets correct healthcheck, MCP, collect, and artifact
stanzas without hand-writing TOML."

The manifest already carries enough to do both — `CatalogApp` has `transport`, `command`,
`args`, `url`, `image_ref`, and `install_lines`
(`services/api/src/ge_api/db/tables/catalog.py:44`), and the docstring there says explicitly
that those are columns rather than free text *because* both artifacts are generated from
them. What is missing is the function from a selected set to (build spec, `task.toml`) and the
surface that makes the selection.

## Scope
In:
- **Selection → build spec.** A deterministic, ordered normalization of the selected app
  versions into 018's build-spec record. Ordering is part of the canonical serialization, so
  the same set selected in a different click order must produce the same build-spec digest and
  therefore a cache hit, not a rebuild.
- **Selection → `task.toml`.** Generate from the five-verb contract (D16, §5.3f), not from a
  per-image template: `[environment] docker_image`, `[environment.healthcheck]` invoking
  `stage`, one `[[environment.mcp_servers]]` per selected app, `[[verifier.collect]]` invoking
  `collect`, and `[verifier] environment_mode = "separate"`. The `mcp <name>` shim exists
  because Harbor's `[[environment.mcp_servers]]` carries only `command` and `args` — no `cwd`,
  no `env` (§5.3f) — so the generator emits the shim call, never a raw interpreter path.
- **Credentials surface at selection time.** `catalog_app_credentials` rows (`catalog.py:165`)
  become the task's declared run-time prompt list. An app with `third_party_api = true` sets a
  reproducibility flag on the task that submission can read — §5.4 says such tasks are
  "inherently less reproducible" and must be flagged, and the flag has no home today.
- **Stateful apps are refused unless their state reaches the verifier.** A separate verifier
  container sees only copied artifacts (§5.2a). Selecting an app with `is_stateful = true`
  wires its `state_dump_command` / `state_dump_path` into a pre-verify step and into
  `artifacts = [...]`; if it cannot, the selection is rejected with the reason, at selection
  time rather than at the first metered trial.
- **The selector UI** in the workbench (`web/src/app/(app)/tasks/[id]/workbench.tsx`), listing
  only apps visible to the selecting user per 301, filterable by domain
  (`catalog_app_domains`), showing each app's tool surface and whether it is stateful.

Not in:
- Building the image (018) or certifying it (012).
- Adding an app by GitHub URL (307) and its review (303, 304).
- Remixing an existing task's selection. Editing a selection produces a new build spec by the
  same path; there is no separate edit flow.

## Acceptance
```
uv run python -m ge_api.cli task generate-toml --task <id> > /tmp/task.toml
harbor tasks check /tmp/... # or the validation entry point 011 proved
```
produces a `task.toml` Harbor accepts, with one `[[environment.mcp_servers]]` per selected app
and a `[environment.healthcheck]` that calls the base image's `stage` verb.

```
uv run pytest services/api/tests/test_app_selection.py -q
```
passes, including: the same app set selected in two different orders yields one build-spec
digest; selecting a stateful app with no `state_dump_command` is rejected before any build;
an app not visible to the caller (301) cannot be selected; a selection containing an app whose
`transport = 'stdio'` with no `command` is impossible by construction (the
`transport_has_endpoint` constraint already guarantees it — assert the generator relies on it
rather than re-checking).

End to end: a two-app selection produces a build spec, 018 builds and certifies the image, and
the generated `task.toml` runs through `harbor run` and grades — the same code path an apex
task takes.

## Spec gap
§5.3f names the five verbs but not how a task refers to them across image families. Apex ships
`apex-stage` / `apex-collect` (visible in
`/Users/djb/Projects/datasets/data/harbor/apex-agents/tasks/cw134-aditi-01/task.toml`); ours
will ship `ge-*`. The generator therefore needs the verb prefix as a **property of the image**,
not a constant — otherwise a generated `task.toml` is only correct for images we happened to
build. Propose a `verb_prefix` column on `environment_images` alongside 012's contract fields,
and write the requirement back into §5.3f.

## Notes
- `AppDefinition` (`packages/ge-core/src/ge_core/models/catalog.py`) is the shared shape; the
  generator should consume it, not the ORM row, so the CLI and the API generate identically.
- Image resolution already exists: `services/api/src/ge_api/services/images.py`.
- The verified in-container stdio probe is the reference for what a correct generated stanza
  looks like: `docs/spike/a3-mcp/task.toml`.
