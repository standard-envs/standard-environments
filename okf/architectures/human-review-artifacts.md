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
  - "services/api/src/ge_api/services/human_review_renderer.py"
  - "services/api/src/ge_api/services/human_review_images.py"
  - "services/api/src/ge_api/services/human_review_execution.py"
  - "services/api/src/ge_api/services/human_review_contract.py"
  - "services/api/src/ge_api/services/human_review_json.py"
  - "services/api/src/ge_api/services/human_review_credentials.py"
  - "services/api/src/ge_api/services/human_review_admission.py"
  - "services/api/src/ge_api/services/human_review_access.py"
  - "services/api/src/ge_api/services/human_review_reads.py"
  - "services/api/tests/test_human_review_artifacts.py"
  - "services/api/tests/test_human_review_renderer.py"
  - "services/api/tests/test_human_review_assets.py"
  - "services/api/tests/test_human_review_artifact_lifecycle.py"
  - "services/api/tests/human_review_artifact_fixtures.py"
  - "services/api/tests/test_human_review_json_security.py"
  - "services/api/tests/test_human_review_credential_security.py"
  - "services/api/tests/test_human_review_credential_renewal.py"
  - "services/api/tests/test_human_review_common_original.py"
  - "services/api/tests/test_human_review_metadata_io.py"
  - "services/api/tests/test_human_review_open_serialization.py"
  - "services/api/tests/test_human_review_renderer_boundaries.py"
  - "services/api/tests/test_human_review_private_bindings.py"
  - "services/api/tests/test_human_review_preparation_encoding.py"
---

`prepare_trial_review_artifacts` uses the existing trial authorization and retained-tree
resolver, including local, phase-tree and CLI-original storage, then closes the database
session before blocking artifact preparation. Callers must recheck collection and every
sample's access when fetching prepared documents; preparation grants no durable access.
Cancellation waits for the executor thread to finish before closing the retained
storage reference, including when a caller is cancelled repeatedly. Storage ownership
begins before closing the request session, so cancellation or failure during that close
also drains the retained reference exactly once. The neutral shared contract module
owns the shared refusal type and input limits; artifact preparation passes its current
limits to metadata preflight. Execution never imports the renderer.
Initial preparation and policy rebuild close the request session before one retained
worker converts and encodes the full private payload. The shared encoder processes
strings in 16 Ki character pieces; preparation sorts object keys to preserve canonical
CAS bytes, while document delivery keeps its existing insertion order and size cap.
Cancellation drains this worker before releasing admission. Frozen evidence checks
and configuration recertification still precede CAS publication. The entrypoints
forward explicit original-storage, lane-storage and secret-store dependencies.

The artifact service owns retained reads, final-boundary and provenance checks,
preparation orchestration, payload models and evidence hashes. `human_review_renderer.py`
owns passive HTML, CSS, SVG and raster reconstruction plus document and redline output.
It receives scrubbed evidence through a structural protocol and records transformed
bytes through that evidence owner. It imports the neutral contract, image parser and
ge-core packages. Artifact storage, execution, SQLAlchemy and API orchestration remain
outside the renderer. Artifacts imports the renderer entrypoint, CSP and policy version
and re-exports the existing policy-version name. `human_review_contract.py` owns `review_relative_path`
and the shared refusal and input limits used by both artifact reading and rendering.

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
Every authority JSON record rejects non-finite numbers, duplicate keys and lone
surrogate keys or values. Valid escaped pairs and literal backslash-u prose remain
valid. `human_review_json.py` preserves the standard decoder's accepted UTF-8/16/32
encodings and checks source structure before allocating the decoded object graph.
Its 100,000-unit budget counts container openings, colons and commas outside strings;
the decoded walk uses iterator frames bounded by nesting depth. This applies to native
result/collection records and authored changes, provenance and completion.
Structured artifact display decodes the original bytes through that same authority
decoder before scrubbing; BOM-marked UTF-16/32 records therefore share the accepted
encoding contract. Plain text remains strict UTF-8, and source hashes retain raw bytes.
Provenance verification and document rendering run as separate preparation phases,
preserving the read order, complete documents and raw, scrubbed and display hashes.

Source hashes bind full retained raw bytes before scrubbing. Scrubbed hashes bind bytes
after the source job's canonical credential scrubber. Rendered hashes bind the final
srcdoc or sanitized asset bytes. The scrub policy fingerprint includes its Python
implementation and shared sensitive-key policy. The renderer records native result/manifest hashes and
every final document hash, including the host-generated complete text redline. Original
artifacts remain untouched. Candidates share both the raw baseline hash and complete
rendered Original hash, including embedded CSS/SVG/raster dependencies. Initial
preparation and display rebuilds compare both hashes across candidates. Revised-only
assets may differ.
Renderer or scrubber changes create a new display-policy
version. Preparation can rebuild an older ready collection from the same retained
samples when their raw evidence still matches; it leaves the old display hashes and
saved decisions attached to that earlier presentation. Every frozen source must
remain eligible: any preparation refusal or missing source aborts the rebuild
before a new collection is recorded. A policy change cannot publish a smaller
ready cohort, even when two or more sources still prepare successfully.

`human_review_credentials.py` loads canonical job materials before artifact I/O.
The context includes the current job and an original agent job contributing copied
artifacts through regrade lineage. The caller must have trial and job evidence access for
each contributor before vault reads. The shared trial access helper returns an authorized
row and refreshes existing ORM state; inherited grants retain their full lineage check.
Owner, lineage, credential generation and capture metadata are checked again before
publication or delivery. `Scrubber.combine` merges canonical registered material before
any shape pass, preserving composite auth.json matching across contributors.
The persisted certificate records source ownership, lineage and digests of raw
credential material. It stays private in sample rows and prepared CAS objects;
canonical revalidation still compares those stored certificates.
Revealed identities, historical reads and exports share the public evidence
allowlist in `human_review_schemas.py`, including file hashes and byte counts.
The same projection applies when constructing response models from older stored
dictionaries, and copies public fields without mutating private records.

The evidence owner supplies the scrubber to text, structured values and retained names.
Preparation refuses credential-bearing paths and names. Text decoded from HTML entities,
combined title text and reconstructed CSS are scrubbed after transformation. SVG and raster
checks use the same context. The same scrubber processes changes, provenance, completion
and revealed configuration. Unavailable, revoked or changed context withholds cached
bytes with a fixed safe error. Every review lane uses the same credential checks.
The shared HTML/SVG parser also checks accepted scrubbed text concatenated exactly
across markup nodes. If it reconstructs registered material, preparation refuses the
complete display. Ignored head metadata and invented redline separators are excluded
from this check; existing title scrubbing stays separate. The policy version changes
so an older cached display must be rebuilt from the same frozen source membership.

A private per-document certificate marks accepted raster and SVG use, including
inline/external SVG, nested image dependencies and repeated image bytes. Delivery compares
it against both the frozen sample and verified CAS payload.
Image-bearing Original/Revised documents require the
reviewer to own every contributing run; unknown owners also refuse. Same-owner images
retain complete bytes, while text redline and evidence remain available to other authorized
reviewers. Older policies require a rebuild. Public evidence projections omit this marker.
This narrow ownership boundary does not prevent arbitrary covert encoding in authored
pixels, CSS, text or structured output; keeping credentials out of agent execution is separate.

The renderer reconstructs allowlisted HTML, passive SVG and a restricted CSS subset.
Display policy `html-revision-passive-v6-image-ownership` retains the v2 scoped `data-*`
attributes, intact hyphenated layout properties, child/pseudo selectors and
media/container range queries.
Accepted attribute keys are tracked incrementally after sanitization, preserving
first-accepted values, attribute ordering, rejection notices and existing SVG casing.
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
checked before embedding without decompressing pixels. Media groups and common layout
properties survive; unsupported CSS is reported rather than claimed visually identical.

One `_DisplayBudget` enforces the 64 MiB display cap across all three final documents
in each preparation. It reserves fixed CSP/document wrappers and the redline `<pre>` wrapper before parsing. Each body
fragment, escaped attribute and text, title, repeated asset URI, redline fragment and
newline consumes the same UTF-8 byte allowance. Escaped text and attributes are sized
before escaping and emitted in slices of at most 8,192 source characters. Unified-diff
lines stream through the charged emitter rather than being joined into a complete
redline first. Sanitized linked and inline CSS consumes the same allowance when emitted.
Raster data URIs preflight their exact base64 size; SVG parsing gets
scratch capacity derived from the parent's remaining allowance, and the finished SVG
URI is charged once when emitted in the outer document. Repeated asset references each
consume output bytes, while the raster pixel ledger deduplicates source digests. An
overflow refuses the complete result; output is never truncated. The R5 budget refactor
preserved fitting documents and hashes under its unchanged policy. The budget bounds
accepted rendered output; it does not cap peak process memory. Raw
and scrubbed sources, text projections, CSS/JSON transformations, scratch buffers and
final joins may coexist.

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
resources. Binding, policy, reveal state, source grants and canonical credential context
are rechecked after encoding. Final locked checks read metadata only; no vault or CAS
access occurs under those locks. The request transaction closes before delivery.

Metadata and export reads resolve all sample credential contexts under the same
four-global/one-principal review budget. Nested context work may reuse only the
existing reservation's actor, request session and asyncio task; an unrelated task
or actor must obtain separate capacity. Overlapping vault reads can refuse with 409.
A review-only secret reader closes the read-phase session before each canonical
vault get, drains that get through cancellation, and retains the existing scrubber,
lineage, ACL and generation rechecks. These read phases precede mutation; pending
ORM changes refuse rather than being discarded. Prepared-context projections in
open/save/preparation retain their caller's write transaction for its final commit.
Complete revision exports use 64-row keyset pages and an anonymous private spool under
shared read admission. Page conversion and bounded JSON encoding run after the request
transaction closes; a final metadata and credential check precedes any response bytes.
No retained revision is truncated, including legacy histories above the new save limit.

External metadata and export projections close their final read transaction before
returning. Document reads acquire their retained delivery reservation before the
first credential-context lookup and keep it through encoding and outer sends.

Current runs keep no per-run key copies. Review preparation resolves current credential
material from the vault. API and worker callers supply their existing secret store;
automatic preparation has no separate credential fallback.
Explicit preparation can renew a display from frozen outputs when vault material changes.
For a previously credential-certified sample, changed bindings may publish only when new
document and scrubbed-file hashes match the parent. Otherwise rebuilding could expose an
older opaque value whose material is gone, so preparation refuses without a new row.
A legacy sample with no credential certificate can be rebuilt under the current
canonical policy. The repository-review note defines version selection and history.

Limits fail explicitly without clipping: 16 MiB per file, 64 MiB combined retained
sources, 64 MiB combined document output, 256 files, 100,000 HTML nodes, depth 128,
40,000 redline input lines, JSON depth 64, the 100,000-unit JSON structure budget and
CSS media depth 8. Raster headers allow
at most 8,192 pixels per dimension, 16 million pixels per image, 64 million pixels
across distinct image bytes and 4,096 container chunks/segments/sub-blocks. A retained article
inspection found approximately 3.86 MB each for original/revised and 10.56 MB for its
additional declared review file; these caps accommodate that example without a throughput
claim. Focused tests use unchanged checked-in native single/two-step execution results
and the current Harbor collection writer against local and CLI-shaped CAS trees.
Direct inspection also prepared unchanged retained native oracle article and six-step
landing results, resolving their final `author` and `r1-revise` boundaries respectively.
Those oracle outputs establish artifact mapping; no genuine model comparison is present.
One admitted collection has a shared 128 MiB retained-input budget across candidates,
including failed reads. Exhaustion refuses the preparation rather than freezing a
subset as if the remaining candidates were invalid. The same refusal applies to any
per-file, source, display or parser limit, including policy rebuilds. Admission and coalescing are
described in [repository human review](repository-human-review.md).
Browser sandbox/network acceptance, remote lane publication and complete authorized CLI
import acceptance remain required before public activation. The R5 cap regression
reproduced on original `59dd42c` with 8,414 emitted bytes under an 8,192-byte scaled
cap. R5 at `3041f74` passed 121 focused cases and two complete-payload byte comparisons.
The original R4 60% loop-lag reduction target remains failed. R6 JSON before-proof on304
retains pytest1 with 67 matched failures and 43 controls; R6 after-fix verification remains
pending. These records do not establish browser, provider, migration or release acceptance.
