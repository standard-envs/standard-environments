---
type: architecture
title: "In-app documentation persistence"
description: "Schema and live-event foundation for later documentation APIs and readers."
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
  - "services/api/tests/test_docs_foundation.py"
---

# In-app documentation persistence

This foundation adds documentation tables and live subjects. It adds no documentation
API, reader, editor, seed import or published guides.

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

The creation migration is `acc71bf3f720` → `09c37f5a812d`, matching the runtime schema
revision. It creates the final stored audiences and constraints directly; no released
documentation schema or legacy discussion data needs conversion. Downgrading to the
former main head removes the documentation tables and all three trigger functions.

Focused database tests cover this round trip, model/schema parity, immutable records,
page and contribution revision ownership, publication autoflush, nested threads,
proposal base kinds, accepted result/status coupling, rejection reasons and notification
audiences. Decision tests reject invalid inserts and updates after valid outcome controls.
SQLAlchemy 2.0.52 recognizes a phantom `spac` token in the rejection regex during text
construction, but PostgreSQL compilation has no bound parameters and fresh migrations
execute the unchanged POSIX expression successfully.
Delete regressions also verify rollback silence, row removal and preservation of other data.
Comment inserts and updates retain their stored audience; unpublishing a page wakes readers.
Documentation API authorization and browser behavior belong to later rollout steps.

## Content contracts

Document and proposal inputs share a bounded BlockNote subset. Blocks have unique IDs,
links use web, mail, fragment or application-relative destinations, and images reference
uploaded documentation assets. Snapshots reject dangling contextual targets and reserve
the creation route slug. Snapshot size is measured in UTF-8 bytes, including its JSON
envelope. Page titles must contain non-whitespace text and each source reference is at
most 1,000 characters. Backslashes and protocol-relative links are rejected. Comment
selections require a quote with paired, ordered offsets; page, block and inherited reply
anchors remain valid.
Selections name a nonempty block and quote; replies supply only their parent anchor.
Offsets fit the database integer columns; block proposals cannot set page positions, and
new-page proposals cannot set a target block. Shared block properties are admitted only
for types in the configured editor schema. Image and divider blocks cannot hide inline
text; table header counts fit the rectangular grid, and merged cells neither overlap
nor extend beyond its final row. A row may have no new cells only when earlier rowspans
cover its full width. The block-depth guard runs before serialized-size measurement.
All input strings, including nested snapshot strings, reject NUL and invalid Unicode before
PostgreSQL checks; contributions require nonblank text.
Malformed link arrays and block type values produce validation errors rather than uncaught
type errors. This layer defines contracts only; it adds no routes.
