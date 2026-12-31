---
type: architecture
title: "In-app documentation persistence"
description: "Documentation persistence, live events, and the page, image and video API."
resource: "services/api/src/ge_api/db/tables/docs.py"
status: draft
tags: [architecture, api, database, documentation]
sources:
  - resource: "okf/architectures/live-events.md"
covers:
  - "services/api/src/ge_api/db/tables/docs.py"
  - "services/api/src/ge_api/db/tables/__init__.py"
  - "services/api/src/ge_api/db/schema_revision.py"
  - "services/api/migrations/versions/20261105_collaborative_docs.py"
  - "services/api/src/ge_api/services/docs_content.py"
  - "services/api/tests/test_docs_content.py"
  - "services/api/tests/fixtures/docs-editor-blocknote.json"
  - "services/api/src/ge_api/services/docs_pages.py"
  - "services/api/tests/test_docs_pages_unit.py"
  - "services/api/tests/test_docs_content_admission_decisions.py"
  - "services/api/tests/test_docs_page_write_decisions.py"
  - "services/api/tests/docs_unit_support.py"
  - "services/api/src/ge_api/services/docs_responses.py"
  - "services/api/pyproject.toml"
  - "services/api/src/ge_api/routers/docs.py"
  - "services/api/src/ge_api/services/docs_comments.py"
  - "services/api/src/ge_api/services/docs_collections.py"
  - "services/api/src/ge_api/services/docs_proposals.py"
  - "services/api/migrations/versions/20261105_docs_proposal_decision.py"
  - "services/api/tests/test_docs_image_candidates.py"
  - "services/api/tests/test_docs_image_admission.py"
  - "web/src/proxy.test.ts"
  - "web/src/app/api/ge/[[]...path[]]/route.test.ts"
---

# In-app documentation persistence

The foundation added documentation tables and live subjects. The page and image API is
now present; the reader, editor, seed import and published guides remain later layers.

## Stored documents

`doc_pages` keeps separate draft and published revision pointers. Composite foreign keys
require each pointer to name a revision of that same page. `doc_revisions` stores complete
snapshots, including blocks, navigation metadata, search text and source references.
The snapshot arrays and proposal blocks remain serialized text; database checks reject
malformed JSON and non-array roots. Typed block validation belongs to the later API.
Database triggers refuse updates and deletes of revisions and publication records.
`doc_publications` records who published a revision and when, separately from its content.
The published pointer also requires that record at commit. Its foreign key is deferred
so a publishing transaction can flush the pointer before inserting the publication.

Comments retain their revision, block and selection anchors. A composite foreign key
requires the anchored revision to belong to the comment's page. Their `public` audience
defaults to false, and a trigger refuses any later audience change. A parent foreign key
requires replies to share their parent's page, revision and audience.
Publishing later therefore keeps a draft-created thread private. Other comment fields
may still change within those constraints.

Proposals store their base revision, suggested content, audience and pending, accepted or
rejected status. Replacement and insertion proposals require a page and base revision
that belong together; new-page proposals require both unset. Accepted proposals require
a result revision; pending and rejected proposals cannot have one. A rejected proposal
requires a nonblank decision note. An accepted revision must belong to the named proposal
page. New-page acceptance names a revision while keeping the original page/base pair
unset. Image rows store CAS metadata; this change writes no image bytes.

## Live subjects

Page, comment and proposal inserts, updates and deletes notify `docs_drafts` on the
existing `ge_live_changes` channel. A changed published pointer, a public comment or a
public proposal also notifies `docs`. Deletes use the removed row's stored audience.
A private thread stays private even when its revision is published.
Empty private pages can be deleted; existing revision foreign keys prevent deleting pages
with history.
Proposal updates notify `docs` when either the old or new audience is public, including
withdrawal from public view. Postgres delivers notifications at commit and discards them
on rollback. Admin and Dev may subscribe to `docs_drafts`; signed-in viewers may subscribe
to `docs`. These subjects expose change names only.

## Migration and verification boundary

The creation migration is `acc71bf3f720` → `09c37f5a812d`, the runtime schema revision
when it landed; decision audit migration `b5d3a9f728e1` follows it. The creation migration
adds the final stored audiences and constraints directly; no released
documentation schema or legacy discussion data needs conversion. Downgrading to the
former main head removes the documentation tables and all three trigger functions.

Focused database tests cover this round trip, model/schema parity, immutable records,
page and contribution revision ownership, publication autoflush, nested threads,
proposal base kinds, accepted result/status coupling, rejection reasons and notification
audiences. Decision tests reject invalid inserts and updates after valid outcome controls.
SQLAlchemy 2.0.52 recognized a phantom `spac` token in the rejection regex during text
construction and 2.0.58 does not; PostgreSQL compilation has no bound parameters on either,
and fresh migrations execute the unchanged POSIX expression successfully.
Delete regressions also verify rollback silence, row removal and preservation of other data.
Comment inserts and updates retain their stored audience; unpublishing a page wakes readers.
Page API authorization is covered below; browser behavior belongs to later rollout steps.
Mocked unit tests cover the page writes and the media cursor here without a database:
they drive the services through `DocsSession` (`services/api/tests/docs_unit_support.py`),
which answers each read from stored rows through `selected_rows` and the cursor from queued pages.
The lock's own statement text, each write entry point's place in its order and the cursor's
DECLARE, `FETCH FORWARD 8` and CLOSE statements with their digest binds are asserted as text;
PostgreSQL never executes them here, so the advisory lock's behaviour and the cursor's
batches stay unproven.
Stored-row unit tests also check discussion queues and reply anchors, proposal filters,
slug ownership, parent visibility and proposal conflicts.
Service defenses against malformed comment input and an unavailable revision use injected
inputs or reads; request validation and database constraints normally prevent those cases.

## Content contracts

Document and proposal inputs share a bounded BlockNote subset. Blocks have unique IDs,
links use web, mail, fragment or application-relative destinations, and images reference
uploaded documentation assets. Snapshots reject dangling contextual targets and reserve
the creation route slug. A block array is limited to 256,000 UTF-8 bytes in its JSON
representation. Snapshot metadata is separately bounded: up to 100 targets and 100
source references, each reference at most 1,000 characters. Documentation JSON request
bodies are capped at 2 MiB. Page titles must contain non-whitespace text. Backslashes
and protocol-relative links are rejected. Comment
selections require a quote with paired, ordered offsets; page, block and inherited reply
anchors remain valid.
Selections name a nonempty block and quote; replies supply only their parent anchor.
Offsets fit the database integer columns; block proposals cannot set page positions, and
new-page proposals cannot set a target block. Shared block properties are admitted only
for types in the configured editor schema. Image and divider blocks cannot hide inline
text; table header counts and width arrays fit the rectangular grid, and merged cells
neither overlap nor extend beyond its final row. A row may have no new cells only when
earlier rowspans cover its full width. The block-depth guard runs before size measurement.
All input strings, including nested snapshot strings, reject NUL and invalid Unicode before
PostgreSQL checks; contributions require nonblank text.
Malformed link arrays and block type values produce validation errors rather than uncaught
type errors. The page API uses these contracts for complete revisions and removes rejected
input and exception context before encoding validation errors.

## Page and image API

Signed-in readers can list, search and read published snapshots. Admin and Dev operators
can create private drafts, edit against an expected revision, publish, restore and read
history. Search text includes nested blocks, table cells and image captions. Page and
image lists have bounded inputs; hierarchy, slug ownership, target keys
and image references are validated before writes. Image uploads use the shared CAS, with
byte, frame and decoded-pixel limits. The image upload route bounds the request body to
8 MiB plus 64 KiB of multipart overhead before parsing, then bounds the file to 8 MiB.
Image uploads acquire the existing per-user upload slot before consuming their bodies.
Other documentation write bodies are capped at 2 MiB before JSON parsing. Page, search
and history responses expose their fields in OpenAPI. Image authorization releases its
database connection before a CAS read; four image responses can run per API process at
once, with at most two per principal. Excess reads receive 429 without waiting. They hold
admission through 64 KiB chunked delivery with a 30-second response-send deadline, and a
cancelled read keeps its slot until the storage worker finishes.
Readers can fetch an image only when a published snapshot references it; responses use
private no-store caching, including errors, and advertise PNG, JPEG, WebP and GIF binary
content. All bridge sign-in lanes admit image uploads under the same request-body limit.
The API
pins Pillow at the version already resolved in the shared lock for image validation.

Video uploads use the same operator check and per-user upload slot as images. `POST
/docs/videos?size=<bytes>` takes the raw MP4 or WebM body; the size is in the query because the
web bridge forwards the body chunked, with no Content-Length. When the first 12 bytes are not an
MP4 `ftyp` box or a WebM EBML header it answers 422 and stores nothing; otherwise it streams the
body into the shared CAS without holding it whole, and a body longer or shorter than `size` is
refused with 422 and leaves no row. Neither the API nor the web bridge sets a size limit. A video is
recorded as a `DocImage` row with a `video/mp4` or `video/webm` content type; its `size_bytes` is
BIGINT (migration `3b8e5d1f9a27`), so a video of 2 GiB or more records its size. A `video` block must name `/api/ge/docs/videos/<sha256>` and an
`image` block the image route; either naming the other's route is refused. `GET
/docs/videos/{sha256}` authorizes as image reads do, answers one `Range` header with 206 and
`Content-Range` (416 with `bytes */<size>` past the end; a position longer than 19 digits is ignored and the whole video served), and reads storage 1 MiB at a time. It
does not take the image route's read slots or 30-second send deadline, which would cut playback.
The image route answers 404 for a video row.

A local in-process ASGI and PostgreSQL experiment read the same 75-byte image from
1, 10 and 100 published pages with 245,271-byte blocks. Six-read warm medians were
4.625, 6.736 and 27.918 ms; streaming one candidate at a time measured 5.123, 6.321
and 23.490 ms with identical bytes. The 15.9% improvement at 100 pages missed the
predeclared 30% latency target.

A separate negative-authorization experiment used 100 published 244,875-byte snapshots
that mention an image digest only in text. Buffering candidates peaked at 25,091,230
traced Python bytes; an eight-row PostgreSQL cursor peaked at 3,035,523 bytes, an
87.9% reduction. Six-read warm medians were 24.04 and 28.66 ms, within the predeclared
29.04 ms ceiling, and the largest sampled 1 ms heartbeat gap fell from 12.4 to 1.76 ms.
Both implementations denied the text-only reference and returned identical image bytes
for a published image block. One-page warm medians were 4.75 and 5.16 ms. The cursor
closes on completion or cancellation and yields between decoded candidates. These are
synthetic local ASGI/PostgreSQL reads, not production or operating-system cold reads;
the sparse process RSS samples did not establish a reliable memory comparison.

## Discussions

Signed-in viewers can comment on the current published revision, and operators can
comment on the current draft. Block anchors tolerate whitespace-only changes; a selection
anchor stays current only while its stored offsets still identify the quoted text. Changed
anchors retain their original text. An image anchor also compares the original and current
image URLs, so replacing an image cannot leave the anchor current just because the caption
is unchanged. Each response loads each needed revision once, flattens it once for anchored
comments and loads no revision rows for an all-page-level queue. In a local warm-fixture
ASGI/PostgreSQL queue with 30 distinct 240,000-character pages and one page-level comment
each, peak traced Python allocation fell from 15,947,644 to 1,025,539 bytes, and the warm
median fell from 18.97 to 12.90 ms; normalized response content and ordering matched.
This is not a production or operating-system cold-cache measurement. In an earlier case with
100 comments on a 239,893-byte revision, six-read warm medians were 13.30 ms before and
5.77 ms after batching revision reads; responses matched. This is not a production measure.
A thread's audience is fixed at creation and replies inherit it; publishing a page does not expose a private thread. An
operator can explicitly create a private root with `?view=draft`, even when draft and
published revisions match; an omitted view keeps the existing revision-based audience.
Readers cannot select the draft view. Explicit views require the matching current revision;
a reply with an explicitly mismatched thread audience is rejected rather than relabelled.
Only
operators resolve threads and read the cross-page queue. Committed events follow the stored
audience. Reply and resolution responses preserve the thread's original revision while comparing anchors
with the current published revision for public threads, or the draft for private threads
and pages no longer published.
Replies to a resolved thread remain resolved in the API; the reader hides its reply form.

Discussion pages use a 2 MiB encoded-content budget before full comment rows are loaded.
The item schema, order, total and original anchors stay intact; clients advance offsets by
the number of returned items. At least one whole item is returned for progress, with the
existing per-item admission bounds still applying. PostgreSQL measures escaped text bytes,
and a per-item allowance covers fixed fields. A local ASGI/PostgreSQL experiment with
100 comments on one published 240,000-byte paragraph reduced the limit100 response from
24,040,936 to 1,923,317 bytes and traced peak from 48,970,770 to 4,622,123 bytes. Warm
medians fell from 32.27 to 13.82 ms. The fixture database was warm from setup; these are
synthetic local reads, not production or operating-system cold measurements.


## Proposals and decisions

Signed-in viewers may suggest a new page or insert or replace blocks in an accessible
revision. Admission validates the complete resulting snapshot and uploaded images.
A public proposal may reference only images already available from published pages;
this rule applies to all principals and credential types. Private operator proposals may
use private uploaded images. If the last source page is unpublished, readers lose image
access even for an earlier public proposal. Published slug aliases remain reserved at
submission time. Operators can also check current private draft slugs; public submission
does not disclose private ownership. A public suggestion may therefore collide with a
private slug, and operator acceptance rejects it without changing that draft.
A block proposal's default audience follows the page's current published pointer; an
operator's suggestion on an unpublished page stays private even when its base was
published previously. Operators can explicitly choose `?view=draft` for a private new
proposal, including a new-page proposal. Explicit views require the corresponding current
revision or an accessible parent; omitted views retain existing behavior.
Operators accept a pending suggestion
into a private draft or reject it with a nonblank reason; stale bases cannot overwrite a
newer draft. Each new decision stores the
operator's user ID, display name if available, and time. The proposal card shows
"Decided by" with that stored name, or "Unnamed" when none was stored, and never the user
ID (since #1494); the card's author and a discussion comment's author also read "Unnamed"
with no stored name, where they read "Contributor" before. Pre-existing decisions have
unknown audit fields; the migration does not invent attribution. Readers cannot see
private proposals or accepted draft revision IDs.
Proposal pages share the discussion collection's encoded-content budget and contiguous
offset pagination. Documentation collection offsets accept PostgreSQL's nonnegative
signed 64-bit range. PostgreSQL sizes stored block JSON before the API loads and decodes
the selected rows. In a local warm-fixture ASGI/PostgreSQL case with 100 historical
rejected 240,000-byte suggestions, response bytes fell from 24,065,026 to 1,925,230 and
traced peak from 72,676,573 to 6,107,203 bytes; warm medians fell from 28.79 to 6.75 ms.
Content, ordering and full totals are preserved, and later items remain available through
Load more. These synthetic local measurements are not production results.

## Authoring

The authoring commit pinned BlockNote 0.56.0, which the npm registry records on 2026-10-14,
more than 22 days before the commit was created on 2026-11-05.
The three BlockNote packages are now pinned at 0.58.0, which the registry records on 2026-12-14.

The private editor keeps recoverable drafts scoped to the current operator and page.
It serializes saves across editor remounts, verifies revision changes before presenting
conflict recovery, halts safely if a conflict check fails, and saves the chosen local
version before publication. History restore waits for a previous editor save and uses
its returned revision; a failed prior save leaves recovery intact. History paging
serializes requests. Pending creates and image uploads do not override accepted
navigation or update an abandoned editor. Operators can reopen private drafts from
the reader. Editor links retain the originating app route,
query, fragment and selected passage through a same-origin return URL. Native BlockNote
image previews share the reader’s two-slot admission and bounded failure retries; they
release pending work on removal without creating private blob URLs. Recovery remains
in memory and is not durable
across a hard reload.

## Contribution interface

Comment and suggestion forms retain newer text when an earlier request completes and
keep an unfinished comment when its passage changes. A pending submission only clears
its form if the current passage or suggestion target still matches the submitted one.
Pointer and keyboard selection use
single-block anchors; a cross-block highlight clears the previous anchor. Suggestions
are fetched and rendered only while their discussion is open. Operator feedback reports
draft-list errors instead of presenting a failed request as an empty queue. Resolved
threads do not offer a reply form; operators can reopen them. Feedback editor links
and acceptance preserve the same workspace return destination. The API still accepts
replies to resolved threads and retains their resolved state. New-page suggestion cards
show the proposed slug, parent and position before an operator accepts a draft. The
feedback queue expands one suggestion at a time and shows its diagrams as source. If a
publication changes while composing a passage comment, the composer requires a fresh
selection or an explicit clear before posting. An unfinished section suggestion retains
its starting revision and requires explicit review before using a newer revision.

## Starter guides

Operators can import the checked-in guides listed in `docs_seed.json` as
private drafts. The transaction serializes imports, preserves existing pages and
published slug aliases, and never publishes automatically. When a legacy starter
guide (`tasks-and-harnesses`, `starting-runs`, `results`, `benchmarks`, or `task-qa`)
holds target bindings that now belong to a separate starter guide (`tasks`,
`harnesses`, `runs`, `run-setup`, `review`, `campaigns`, or `benchmarks`), import retires those split target
bindings from the legacy guide's draft revision. Publishing any guide takes the keys it holds
off other pages' published revisions; drafts hold a key on one page only, so those pages have
already given it up, and only a page whose published copy holds one of those keys is rewritten.
Other existing contextual bindings remain with their owners; conflicting preset
bindings are omitted, so a key an existing guide still holds keeps working there until
`POST /docs/seed/update` moves it. One page matching multiple starter slugs causes a conflict
response before any guide is created. Its response identifies created and existing pages.

A retired page has revisions but no draft or published pointer, and a published slug stays with
its page, so import and update bring a guide with that slug back on the same page and count it
as created. A retired legacy guide has nothing to give up, so import skips it.

`POST /docs/seed/update` is the operator's way to move edited files onto existing pages: it
creates missing guides, appends a draft revision where content differs and leaves unchanged
guides alone. With `publish` it also publishes them, all or nothing in one transaction.

Both routes also read the guides in the folders the app was built with
(`create_app(guide_folders=...)`). A folder's guide replaces the checked-in guide with the same
slug and takes the help keys it names, so the import and the update see each slug and key once.

`services/api/src/ge_api/docs_public.json` separately opts 30 checked-in guides (29 non-admin core
guides plus `billing`, excluding `settings-admin` and hosted guides) into the public server-rendered
`/docs` and `/docs/<slug>` routes ([ADR-0111](../adrs/adr-0111-public-guides-from-checked-in-files.md)).
Public rendering reads those checked-in JSON files directly in the web server with no new
unauthenticated API routes and no database migration.
