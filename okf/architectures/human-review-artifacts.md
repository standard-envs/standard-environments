---
type: architecture
title: "Retained human review documents"
description: "Complete final-boundary evidence and passive HTML review preparation."
resource: "services/api/src/ge_api/services/human_review_artifacts.py"
status: draft
tags: [architecture, human-review, artifacts]
sources:
  - "okf/architectures/run-submission.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/human_review_artifacts.py"
  - "services/api/src/ge_api/services/human_review_images.py"
  - "services/api/src/ge_api/services/human_review_execution.py"
  - "services/api/src/ge_api/services/human_review_contract.py"
  - "services/api/tests/test_human_review_artifacts.py"
---

`prepare_trial_review_artifacts` uses the existing trial authorization and retained-tree
resolver, including local, phase-tree and CLI-original storage, then closes the database
session before blocking artifact preparation. Callers must recheck collection and every
sample's access when fetching prepared documents; preparation grants no durable access.
Cancellation waits for the executor thread to finish before closing the retained
storage reference, including when a caller is cancelled repeatedly. Storage ownership
begins before closing the request session, so cancellation or failure during that close
also drains the retained reference exactly once. The dependency-free contract module
owns the shared refusal type and input limits; artifact preparation passes its current
limits to metadata preflight. Execution never imports the renderer.

The native sealed `result.json` supplies execution order. The final recorded step must
have executed an agent; a later invalid or unexecuted boundary refuses preparation instead
of recovering an earlier valid cumulative snapshot. Single-step results use the trial
root. Container artifact directories resolve only through successful main-service Harbor
collection manifest `source`/`destination` records. Missing or conflicting mappings fail.
The same rule applies to every lane and retained CLI import; no folder sorting, host path
interpretation, remote fetch or repository command participates.

Required original, revised, changes, provenance and completion entries are checked
against retained metadata before bulk reads; available files are then read completely.
Version 1 provenance must bind original bytes through `baseline_sha256` and every required
output except provenance itself through `output_sha256`; every additional declared hash is
also checked. Authored source/task labels remain claims, with an explicit notice, because
renderer v1 has no descriptor binding them to immutable task source files. Host execution
identity remains authoritative. Completion must match the descriptor's exact top-level
field and accepted marker values. Missing evidence is distinct from invalid completion.
Authored JSON rejects non-finite constants and overflowing numbers at every depth,
so preparation cannot retain values that strict HTTP JSON serialization would reject.
Provenance verification and document rendering run as separate preparation phases,
preserving the read order, complete documents and raw, scrubbed and display hashes.

Source hashes bind full retained raw bytes before scrubbing. Scrubbed hashes bind bytes
after the shared credential scrubber; rendered hashes bind the exact final srcdoc or
sanitized asset bytes. The scrub policy fingerprint includes its Python implementation
and shared sensitive-key policy. The renderer records native result/manifest hashes and
every final document hash, including the host-generated complete text redline. Original
artifacts remain untouched. Renderer or scrubber changes create a new display-policy
version. Preparation can rebuild an older ready collection from the same retained
samples when their raw evidence still matches; it leaves the old display hashes and
saved decisions attached to that earlier presentation. Every frozen source must
remain eligible: any preparation refusal or missing source aborts the rebuild
before a new collection is recorded. A policy change cannot publish a smaller
ready cohort, even when two or more sources still prepare successfully.

The renderer reconstructs allowlisted HTML, passive SVG and a restricted CSS subset.
Display policy `html-revision-passive-v2` preserves scoped `data-*` attributes, intact
hyphenated layout properties, child/pseudo selectors and media/container range queries.
Anchors keep their tag for CSS matching with all navigation attributes removed; buttons
retain passive layout as forced-disabled `type=button` elements with no form authority.
HTML head title stays scrubbed document metadata outside body text/redlines, while SVG
titles remain graphic content. The retained native article exposed these v1 layout and
metadata defects; focused regressions failed before the v2 correction and passed after.
Scripts, events, forms, frames, active SVG, navigation and remote loads are removed with
notices. Local stylesheet files are sanitized and inlined; safe relative SVG/raster images
are sanitized or checked, scrubbed and embedded. Raster bytes whose scrubbing changes them
refuse display. Relative traversal, remote fonts, authored data SVG and CSS URL assets are
unsupported and visibly removed. Animated PNG/GIF/WebP, ambiguous frame headers and
truncated containers refuse preparation. Static PNG/GIF/JPEG/WebP canvas headers are
checked before embedding without decompressing pixels. Media groups and common layout properties survive;
unsupported CSS is reported rather than claimed visually identical.

Prepared documents contain a deny-by-default CSP and no-referrer metadata and must be
assigned only to an iframe `srcdoc` with an empty `sandbox` attribute. Never navigate to
these bytes under the application origin or add `allow-same-origin`, scripts, forms,
popups or navigation permissions. Host controls own choices and identity revelation;
authored markup cannot save decisions. Prepared payloads and opaque handles stay private,
and document delivery must use private/no-store and nosniff response headers.
Document and evidence reads retain admission through complete CAS decoding,
encoding and actual outer response sends. JSON encoding runs in the CAS worker,
with strings escaped in pieces of at most 16 Ki characters. The response is staged
in a private anonymous 0600 file under the 0700 `settings.data_dir/review-delivery`
directory, then read in 64 KiB pieces. Its encoded byte count is capped by the
sample's complete prepared-CAS `prepared_size`; exceeding the cap refuses with 409
before headers rather than clipping bytes. The compact UTF-8 encoding preserves
the existing `srcdoc` and evidence envelopes; each selects a subset of the prepared
payload with no larger enclosing JSON overhead.
The outer delivery owner retains the spool and reservation until sends and cleanup
finish. Actual sends share a 30-second deadline from the first admitted send;
disconnect, timeout and repeated cancellation drain owned work before releasing
resources. Binding, policy, reveal state and all source grants are rechecked after
encoding, and the request transaction closes before delivery.

Limits fail explicitly without clipping: 16 MiB per file, 64 MiB combined retained
sources, 64 MiB combined document output, 256 files, 100,000 HTML nodes, depth 128,
40,000 redline input lines, JSON depth 64 and CSS media depth 8. Raster headers allow
at most 8,192 pixels per dimension, 16 million pixels per image, 64 million pixels
across distinct image bytes and 4,096 container chunks/segments/sub-blocks. A retained article
inspection found approximately 3.86 MB each for original/revised and 10.56 MB for its
additional declared review file; these caps accommodate that example without a throughput
claim. Focused tests use unchanged checked-in native single/two-step execution results
and the current Harbor collection writer against local and CLI-shaped CAS trees.
Direct inspection also prepared unchanged retained native oracle article and six-step
landing results, resolving their final `author` and `r1-revise` boundaries respectively.
Those oracle outputs establish artifact mapping, not a genuine model comparison.
One admitted collection has a shared 128 MiB retained-input budget across candidates,
including failed reads. Exhaustion refuses the preparation rather than freezing a
subset as if the remaining candidates were invalid. The same refusal applies to any
per-file, source, display or parser limit, including policy rebuilds. Admission and coalescing are
described in [repository human review](repository-human-review.md).
Browser sandbox/network acceptance, remote lane publication and complete authorized CLI
import acceptance remain required before public activation.
