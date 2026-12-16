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
  - "services/api/src/ge_api/services/human_review_contract.py"
  - "services/api/src/ge_api/services/human_review_access.py"
  - "services/api/src/ge_api/services/human_review_reads.py"
  - "services/api/tests/test_human_review_artifacts.py"
  - "services/api/tests/test_human_review_renderer.py"
  - "services/api/tests/test_human_review_assets.py"
  - "services/api/tests/test_human_review_artifact_lifecycle.py"
  - "services/api/tests/human_review_artifact_fixtures.py"
  - "services/api/tests/test_human_review_renderer_boundaries.py"
---

# Retained human review documents

A review document exposes nothing the reader cannot already download from the trial
routes, so scrub parity with those routes is the whole contract. A secret split across
files therefore stays visible, as it does in a download. When a run's credential
material cannot be read, the review scrubs with the shape scrubber instead of stranding
the review; since 2026-11-15 the trial routes answer 503 in that case, so this fallback
shows text they withhold.

## Reading retained evidence

`prepare_trial_review_artifacts` runs in the worker. It uses the existing trial
authorization and retained-tree resolver, including local, phase-tree and CLI-original
storage, then closes the database session before blocking artifact work. It always closes the retained storage reference
exactly once. Preparation grants no durable access; every later read rechecks it.

The artifact service owns retained reads, final-boundary and provenance checks, payload
models and evidence hashes. `human_review_renderer.py` owns passive HTML, CSS and SVG
reconstruction plus document and redline output, receives scrubbed evidence through a
structural protocol, and imports no storage, execution or SQLAlchemy code.
`human_review_contract.py` owns the shared refusal type and `review_relative_path`.

## Final boundary and provenance

The native sealed `result.json` supplies execution order. The final recorded step must
have executed an agent, or be one Harbor recorded as `agent_skipped`, whose artifacts are
still collected; a later invalid or unexecuted boundary refuses preparation
instead of recovering an earlier cumulative snapshot. Single-step results use the trial
root. Container artifact directories resolve only through successful main-service
Harbor collection manifest `source` and `destination` records, and missing or
conflicting mappings fail. The same rule applies to every lane and retained CLI import.
Rows Harbor writes since fork commit `6eec8148` also carry an integer `provenance`; the
reader decides from `service`, `source`, `destination`, `type` and `status` only, so the key
changes no mapping. `test_saved_native_result_and_current_harbor_collection_writer` writes
its rows through Harbor's own writer and asserts the key is there.

A trial with no sealed `result.json` is still publishing. A lane ships a job folder as
one CAS tree, and a tree that is not there yet resolves to nothing, so a readable
`result.json` means every file arrived. A declared file still absent past that point is
final, with code `missing_output`. A succeeded job with no trial row for a slot gets the
same code: ingestion commits with the terminal status and skips a structurally invalid
trial on purpose, so that row never arrives.
Required original, revised, changes, provenance and completion entries are read
completely. Version 1 provenance must bind original bytes through `baseline_sha256` and
every required output except provenance through `output_sha256`, and every additional
declared hash is also checked. Authored source and task labels remain claims, with an
explicit notice; host execution identity stays authoritative. Completion must match the
descriptor's exact top-level field and accepted values, and missing evidence is distinct
from invalid completion. Authority JSON refuses non-finite numbers, including values
that overflow to infinity, and text that cannot encode as UTF-8.

## Hashes

Source hashes bind full retained raw bytes before scrubbing, scrubbed hashes bind bytes
after the scrubber, and rendered hashes bind the final document or sanitized asset.
Candidates of one task version share both the raw Original hash and the complete
rendered Original hash, including embedded CSS, SVG and raster dependencies; each
version keeps its own. Revised-only assets may differ.
A revealed identity and an export carry scrubbed and rendered hashes only. Raw hashes
stay server-side, because one could confirm a guess at a secret the scrubber removed.

## Scrubbing

Preparation builds the submitting job's canonical scrubber once with `run_scrubber`,
combined through `Scrubber.combine` with the source agent job's for a regrade, because a
regrade copies that agent's artifacts. The result covers text, structured values,
retained names, reconstructed CSS and revealed configuration, and preparation refuses
credential-bearing paths and names. Reads do no vault work. Since 2026-11-15
`open_output_member_download` and the other trial file routes serve the same files under
the same `run_scrubber` (`run-submission.md`), so the two match except for the fallback above;
since 2026-12-01 (STA-115), revoking the source run's credential no longer withholds a
regrade's files, continuing to mask with remaining live keys and shape patterns.

A raster whose bytes the scrubber would change refuses display, because changing them
would corrupt the image.

## Rendering

The renderer reconstructs allowlisted HTML, passive SVG and a restricted CSS subset
under display policy `html-revision-passive-v2`. Anchors keep their tag for CSS matching
with navigation attributes removed, and buttons stay as forced-disabled `type=button`
elements. An HTML head title stays document metadata outside body text and redlines.

Scripts, events, forms, frames, active SVG, navigation and remote loads are removed with
notices. Local stylesheets are sanitized and inlined, and safe relative SVG and raster
images are embedded. Relative traversal, remote fonts, authored data SVG and CSS URL
assets are removed visibly. So are a local image or stylesheet the output never wrote,
one that is not valid UTF-8, a local image in a format the renderer cannot embed, and an
embedded `data:` image with invalid base64 or no recognized image header, so one broken
reference never costs a candidate its document. An image is judged by its header only, so
one cut off after a valid header shows as a broken image. Unsupported CSS is reported
rather than claimed identical.
The text redline is generated by the host from the two documents' accepted text. The
reader shows it only as Redline's fallback: Redline marks the changes on the revised page
in the browser, as [the review note](repository-human-review.md) describes.

Nothing here carries a size or count limit, and a very large output is processed in
full, one file at a time, because sanitizing needs the parsed document. This is the
one place reviews read whole objects, and only the worker runs it. Output nested past the
interpreter's stack is final for that candidate, with code `unprocessable_output`, so the
repair sweep does not repeat it.

## Serving documents

Each final document is stored as its own CAS object, and explanations and provenance
as one JSON object. Routes stream the object after authorizing and closing the session.
Documents are `text/plain` with private, no-store, nosniff and `sandbox;
default-src 'none'` response headers, so navigating to one directly cannot run it.

Prepared documents carry a deny-by-default CSP and no-referrer metadata and are assigned
only to an iframe `srcdoc` with an empty `sandbox` attribute. Never add
`allow-same-origin`, scripts, forms, popups or navigation permissions. Host controls own
choices and identity revelation, so authored markup cannot save a decision.
The v2 CSP omits the unsupported `navigate-to` directive; previously stored documents
keep their original CSP and can still report it as unrecognized.
Working rounds record the policy used for their latest preparation; ready rounds retain
their frozen documents and policy label.

Public activation requires verified browser sandbox and network isolation, remote lane
publication and complete authorized CLI import, each recorded with the change that
claims it.
