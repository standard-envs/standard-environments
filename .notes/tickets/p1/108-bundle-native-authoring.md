---
id: 108
title: Bundle-native authoring — edit a task in the workbench, mint a draft digest
spec: "§5.3d, D15, §6.3, §6.4, §5.2 item 4, §3.2"
depends_on: [007, 010]
estimate: L
---

## Context
§5.3d states the authoring invariant and the reason for it: "a task is written as a Harbor
bundle from the first keystroke… there is no platform-internal task representation that gets
converted at export time, because a conversion step is where portability promises quietly
die — it works until a field has no counterpart, and then the exported package is subtly not
the task."

The repo currently has one write path for task content and it is whole-archive:
`POST /bundles` takes a `.tar.gz`, extracts it, re-packs it deterministically, digests it,
and indexes it (`services/api/src/ge_api/routers/bundles.py:38`,
`services/api/src/ge_api/services/bundles.py:357`). There is no way to change one file. On
the web side, `instruction-editor` and `criteria-list` modules exist and their write actions
are declared in the contract (`task.setInstruction`, `criteria.setWeight`,
`criteria.setStatement`, `criteria.remove` — `web/src/modules/types.ts`), but they resolve
against an in-memory fixture store (`web/src/data/client.ts:85-141`).

So the authoring UI is a shell over nothing. This ticket connects it to the bundle, on the
terms §5.3d sets: the edit target is bundle files, and versioning is approval-triggered.

## Scope
In:
- A bundle-content write API scoped to a task's draft: read a file, write a file, list the
  tree. Editing `instruction.md`, `task.toml`, `tests/**`, and `solution/**` is in scope;
  arbitrary binary upload into `environment/` is not (see Not in).
- **Draft semantics exactly as §5.3d specifies them.** Before first approval a task is a
  freely-mutable draft. After approval it is sealed, and the next edit starts a new draft
  that becomes the next version on its own approval. Concretely: an edit to an `accepted`
  task creates a draft; an edit to a draft mutates it in place; approval mints the version and
  the digest.
- **A byte-identical edit is not a new version.** §5.3d makes this a named property: "an edit
  that leaves the bundle byte-identical produces the same digest, so it is not a new version
  and nothing is re-reviewed or invalidated. An incrementing integer cannot do that." Assert
  it, because it is the property that distinguishes this design from a version counter.
- Digest recomputation on every write, using the existing packer
  (`harbor_content_digest`, `services/api/src/ge_api/services/bundles.py:155`) so an authored
  task and an ingested one are addressed identically. 001 pinned that determinism; this
  ticket must not fork it.
- Criteria authoring over rewardkit's `tests/` convention (§5.2 item 4: "a UI over the
  `tests/` directory so a domain expert who will never write Python can compose criteria and
  rubrics"). The editor writes real `.py` and `.toml` files. It is an editor over the
  directory, not a parallel format — §3.2 deletes the `[[criteria]]` table idea for exactly
  this reason.
- The §5.3a constraints enforced at write time, because they are silent-failure shaped:
  reward names come from the *directory* not the TOML filename, so one rubric per
  subdirectory (`tests/<name>/rubric.toml`, never `tests/<name>.toml`); multiple TOMLs in one
  directory silently merge into one averaged score. The editor refuses the second TOML rather
  than letting a contributor discover an averaged score weeks later.
- `ng task init`'s scaffolding is the starting shape for a new task, so the CLI and the web
  produce the same bundle (`cli/src/ng_cli/main.py:57`).
- Visibility (007) enforced in the query layer on every read and write. A draft is private by
  default and a fork inherits `private` regardless of its parent.
- Autosave with an unsaved-changes guard, which the §6.3 first-party module list already
  names as a property of the schema-driven field editor.

Not in:
- `environment/` data staging and image composition. That is 018's territory and a large
  upload path; authoring against an existing base image is enough for this wave.
- Fork lineage and the parent-vs-fork view (109).
- The structured-prompt and typed-metadata profile extensions (§3.2's `prompt/messages.json`,
  `fields/schema.json`). Optional by spec, not needed to author a working task, and each is
  its own surface.
- Agent-assisted authoring (§8.4j, D22, P2+). This is the loop that has to work before an
  agent is pointed at it — §8.4j's own sequencing note says building it first would mean "an
  agent confidently producing tasks nothing can yet validate."

## Acceptance
```
uv run pytest services/api/tests/test_authoring.py -q
```
passes, including:
- `test_editing_a_draft_does_not_mint_a_version` — three writes, one draft row, three
  digests recorded as draft state and no new `tasks` version row.
- `test_identical_content_yields_the_same_digest` — write a file, write the original bytes
  back, and assert the digest returns to its earlier value and no version is minted. This is
  §5.3d's stated property and the reason a digest beats a counter.
- `test_approval_seals_the_version` — approve, then edit, and assert the edit lands on a new
  draft while the approved version's bytes are unchanged.
- `test_second_toml_in_a_reward_directory_is_refused` — 422 naming the §5.3a merge behaviour.
- `test_write_to_another_users_draft_is_404` — visibility, not authorization leakage.
- `test_authored_bundle_runs_under_stock_harbor` — pack the authored draft and run
  `harbor run -a oracle` against it. §3.1 requires any NG task to remain runnable by stock
  Harbor; a test that only exercises our own reader cannot detect the day that stops being
  true.

```
cd web && pnpm test && pnpm type-check
```
passes, with the instruction editor and criteria list writing through the real client and the
unsaved-changes guard covered.

Manual: create a task in the workbench, write an instruction and one criterion, run the gate
(107) to green, and confirm `psql -c "select version, digest, state from tasks where name=…"`
shows a single draft row until approval.

## Notes
- Digest and packer: `services/api/src/ge_api/services/bundles.py:105`
  (`collect_hashed_files`), `:155` (`harbor_content_digest`), `:501` (`archive_dir`).
  `ingest_bundle` at `:357` is the existing whole-archive path and should end up sharing the
  indexing half with this one rather than growing a second copy.
- Task table and versioning columns: `services/api/src/ge_api/db/tables/tasks.py:35`
  (`Task`, with `version` at `:75`, `digest` at `:80`, `superseded_by_task_id` at `:149`).
- Module contract and declared write actions: `web/src/modules/types.ts` (`ActionMap` and
  `ACTION_CAPABILITY`, which is exhaustive by construction — adding an action without
  deciding who may call it is a type error, and that property is worth keeping).
- Fixture-backed client to replace: `web/src/data/client.ts:85` onward. Its docstring says
  swapping in the generated client is a change to that file only; hold that line.
- The NG/GE profile spelling collision is live here (P0 README gap 6): SPEC §3.2 declares
  `[ng] profile_version`, the repo writes `[ge]`
  (`services/api/src/ge_api/services/bundles.py` names `ge_core` as the authority). An
  authoring surface that writes `task.toml` picks one, and this is the ticket that forces the
  decision.

## Spec gap
**§7 exposes no write API for bundle content.** §5.3d requires the workbench to edit
`instruction.md`, `task.toml`, `environment/`, `solution/`, and `tests/` directly, but §7's
service list gives `bundles` only "ingest/index" and the repo's only route is a whole-archive
upload. The per-file contract above is invented here.

Second: **§5.3d's versioning rule has no draft storage model.** "Before first approval a task
is a freely-mutable draft" implies mutable bundle content, which contradicts §2's
content-addressed immutable blobs. Something must hold the mutable working tree — this ticket
assumes a draft workspace distinct from the blob store, and the spec does not describe one.
