---
type: architecture
title: "External skill intake"
description: "External skill intake delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/sources.py"
verified:
  by: "claude/code-review-history"
  at: "2026-10-09T20:40:10Z"
  method: "Attestation only (code-review run-folder row, 2026-10-09): control_plane_allowlist.toml gains one [[outside]] row for .code-review/src/review_core/launcher/run.py, which names /tmp only to refuse it as the review's run folder; searched the body for code-review, code review, /tmp, temp folder and outside rows: no sentence names this file or row (skill2env-02's one 'code review' hit is an unrelated restack passage). Earlier: Attestation only (allow-list row name, 2026-10-06): control_plane_allowlist.toml's row for skill2env/local_runtime.py names _run_phase, the function that calls materialise_bundle, where it named run_phase; searched the body for run_phase, allow-list, control-plane and materialis: hits only on the intake's SCRATCH row and its own regressions; no sentence names the row's function. Earlier: No host state (2026-10-05): read the added paragraph against sources.intake_root and _intake_directory, contracts.MAX_SOURCE_BYTES, control_plane_allowlist.toml and infra/main-vm/compose.yaml; the rest of the note is unchanged. Earlier: Read sources.py against this note on the merged upstream base; fresh regressions and real-input checks are recorded below. Hosted generation acceptance remains deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/tests/plugins/skill2env/test_intake_selection_lifecycle.py"
  - "packages/ge-core/tests/plugins/skill2env/test_intake_snapshot_fidelity.py"
  - "packages/ge-core/tests/plugins/skill2env/test_intake_fourth_wave.py"
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "packages/ge-core/src/ge_core/plugins/skill2env/sources.py"
  - "packages/ge-core/tests/plugins/skill2env/test_sources.py"
  - "packages/ge-core/tests/plugins/skill2env/test_intake_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_intake_second_wave.py"
  - "packages/ge-core/tests/plugins/skill2env/test_intake_third_wave.py"
---

Source intake reads skill contents without executing them. GitHub selections freeze a commit and ZIP intake rejects traversal, links, special files and expanded-size violations. SkillHub discovery reads a cached GitHub index and downloads only the selected skill and its license assets.

Intake refuses file/directory collisions, corrupt compression and YAML nesting beyond 64 levels. A source may expose at most 32 skills before any snapshot is stored. Archive expansion, bundle inspection, copying and spool cleanup run off the API event loop. Executable bits come from GitHub or ZIP metadata; a shell suffix grants no permission. The local API stages bounded source spools beneath its configured bundle root, which remains an explicitly recorded control-plane disk write.

GitHub refusal tests verify that truncated inventories, declared-size mismatches and local spool failure write no source object. Local and stored snapshots retain the repository's execute bits. Discovery's ten-minute advisory cache and commit refresh are tested separately from immutable source admission.

GitHub import resolves slash-containing branches and tags through two bounded matching-ref inventories and one commit request. Default and immutable commit refs use one commit request. HTTPS hostname casing and explicit port 443 are accepted; credentials and other origins are refused. Selected submodules fail admission instead of disappearing. License remapping refuses exact, ancestor and descendant file conflicts before snapshot copying or storage; compatible layouts retain the original license and asset bytes. Downloaded licenses preserve their execute bits. Selected blobs and ancestor licenses must match their Git blob identifiers before persistence; license download and permission I/O failures map to the same actionable intake refusal.

Canonical source paths are limited to 255 UTF-8 bytes per component, 512 bytes overall and 32 components before host staging. GitHub JSON decoding and metadata spool cleanup run off the event loop. Unsupported ZIP compression already maps to the existing actionable refusal because `NotImplementedError` inherits `RuntimeError`; a real unsupported-method archive covers that behavior.

Download spool opening, chunk writes and closure run off the event loop. Cancellation waits for each in-flight disk operation before closing its spool; a cancelled slow open also closes the eventual file handle. HTTP streaming and byte limits remain unchanged.

Multi-skill intake prepares and validates every snapshot before its first storage write. A valid first skill followed by invalid frontmatter writes no source object. Content-addressed storage has no batch transaction: a later storage failure can leave unreferenced content, and intake does not delete blobs that may be shared with other references.

Each final selected mapping, including injected license assets, must satisfy the 10,000-file and 128 MiB source limits before copying. Retained snapshot copies collectively stay within 128 MiB and 10,000 file and directory entries. Unique relative directories count once within each snapshot; copies in another snapshot count again. Each mapping must fit both remaining allowances before copying starts. A staging-budget refusal removes earlier prepared spools without writing a source object. Recursive parent assets and separately selectable descendant skills remain intact when their combined snapshots fit.

Preview names, descriptions and licenses come from the validated upstream bundle after the existing bounded YAML safety guard. Each prepared snapshot uses a stable selected-root child within its owned intake spool, so missing or blank names fall back to the selected folder or skill rather than a random temporary basename. That child is the bundle root; admitted bytes, digests and file/directory inventory accounting remain unchanged. Round-trip tests materialize the stored manifest and retain original frontmatter and asset bytes while checking the normalized fields.

Catalog CSV opening, decoding, path checks and URL validation run through the existing shielded off-loop spool operation. Cancellation waits for the parser before the async intake context removes its spool off the event loop; cancelled parsing publishes no cache. Actual parser-thread and blocked-worker tests cover loop scheduling, repeated cancellation and cleanup ordering.

Every required catalog row field must be a string and skill IDs must be nonblank before cache publication. Reordered CSV columns with an omitted trailing ID, missing required cells and blank IDs produce an actionable index refusal. A corrected next fetch succeeds immediately because no malformed rows enter the ten-minute metadata cache. Commit pinning, cache expiry and selected-content-only downloads retain their existing behavior.

On 2026-10-05, the intake layer was restacked onto merged #678 with prior registry entries preserved. The published source failed 14 unchanged regressions; the prepared fix passed all 124 intake and control-plane checks. Actual intake round-tripped the installed code-review skill (one file) and downloaded the public awesome-skills/code-review-skill repository at immutable revision 4850184dfd7765ea7b3c5c4e9b6cf8e0815ee7cb (50 files); stored bundles matched their admitted digests and intake spools were removed. These checks cover source intake, not generation or a hosted solver trial.

The matching-refs pagination finding was invalid: the documented endpoint has no page or per_page parameters. A live torvalds/linux tags/v6 response returned 164 references without a Link header, and the actual bounded resolver retained all 164; pagination machinery was not added.

Ancestor licenses discovered inside a selected collection use repository-relative paths under source-licenses, matching licenses downloaded from outside that selection. Real-storage regressions for one- and two-level collection paths failed on the prior source and pass with the correction, retaining repository, collection and child license bytes; uploads keep their existing paths.

Metadata spool open, write and read failures now produce actionable intake refusals. Final GitHub admission uses the already verified download-byte budget without filesystem stats on the API event loop. ZIP snapshots retain explicit empty directories, count them within the existing aggregate entry limit, and refuse directory collisions with injected licenses before copying or persistence. Ancestor THIRD_PARTY_NOTICES files survive GitHub and ZIP intake verbatim.

SkillHub previews retain the catalog author URL in optional original_source_url while source_url and source_revision continue to identify the pinned NVIDIA mirror. Catalog licenses are stripped and blank values become unknown before preview overrides. All 15 new regression cases fail on published 877bbc492 and pass unchanged with these corrections; round-trip cases use actual local content-addressed storage. These checks cover intake and attribution, not a fresh hosted conversion or solver trial.

Intake creation and cleanup, ZIP extraction, metadata and blob reads, and snapshot preparation now use the existing joined-worker helper. Repeated cancellation waits for active work before removing its spools. Recursive GitHub tree selection runs in one worker pass; spool permissions and license remapping also leave the API loop. Preparation I/O failures become actionable refusals before persistence.

SkillHub admits only the catalog-selected entry document; nested skills remain complete assets of that snapshot without becoming extra selections or inheriting another row’s provenance. A missing selected entry cannot substitute a descendant. Tree URLs and explicit folder overrides retain directories named SKILL.md; only blob targets lose the entry-document suffix. On published 2e8818032, the final unchanged assertions fail 16 cases with two blob-URL controls passing. The fixes pass all 173 intake, contract and control-plane storage checks, including actual local CAS round trips. This evidence does not establish a fresh hosted conversion or solver trial.

Snapshot persistence now joins the storage operation before cancellation removes its staged source. A regression pauses the real local CAS worker, cancels twice, and materializes its completed manifest after cleanup. CSV download and parser open failures produce an actionable SkillHub index refusal, leave the cache empty and allow a corrected next fetch.

Direct SKILL.md blob links select only their entry root and keep nested files as assets. Missing entries refuse instead of substituting a descendant; tree links and explicit folder overrides retain recursive collection discovery. The final assertions fail seven cases on published f3cc577396, with three controls passing, and all ten pass after the fixes. Claude Opus 5.5 independently agreed with the URL-selection correction. These are intake checks, not hosted conversion or solver acceptance.

The intake's temporary folder (a `TemporaryDirectory` under `bundle_root/skill2env-intake`, removed on exit) is a `SCRATCH` row in the control-plane allow-list since 2026-10-05, the class for files written and removed within one call. On the hosted VM `bundle_root` sits under a `tmpfs` at `/run/ge` capped at 512 MiB per container, so one intake at the 128 MiB source limit fits, and several large intakes at once can fill it and fail with no space left ([main VM runbook](../runbooks/main-vm.md), "Host state").
