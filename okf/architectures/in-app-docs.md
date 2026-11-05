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
  - "services/api/migrations/versions/20261105_doc_comment_visibility.py"
  - "services/api/tests/test_docs_foundation.py"
---

# In-app documentation persistence

This foundation adds documentation tables and live subjects. It adds no documentation
API, reader, editor, seed import or published guides.

## Stored documents

`doc_pages` keeps separate draft and published revision pointers. Composite foreign keys
require each pointer to name a revision of that same page. `doc_revisions` stores complete
snapshots, including blocks, navigation metadata, search text and source references.
Database triggers refuse updates and deletes of revisions and publication records.
`doc_publications` records who published a revision and when, separately from its content.
The published pointer also requires that record at commit. Its foreign key is deferred
so a publishing transaction can flush the pointer before inserting the publication.

Comments retain their revision, block and selection anchors. A composite foreign key
requires the anchored revision to belong to the comment's page. Their `public` audience
defaults to false, and a trigger refuses any later audience change. The visibility
migration backfills a root as public only if its revision was published by the comment's
creation time; a recursive backfill gives every descendant its root's audience. A parent
foreign key requires replies to share their parent's page, revision and audience.
Publishing later therefore keeps a draft-created thread private. Other comment fields
may still change within those constraints.

Proposals store their base revision, suggested content, audience and pending, accepted or
rejected status. Replacement and insertion proposals require a page and base revision
that belong together; new-page proposals require both unset. An accepted revision must
belong to the named proposal page. New-page acceptance may name a revision while keeping
the original page/base pair unset. Image rows store CAS metadata; this change writes no
image bytes.

## Live subjects

Page, comment and proposal inserts and updates notify `docs_drafts` on the existing
`ge_live_changes` channel. A changed published pointer, a public comment or a public
proposal also notifies `docs`. Proposal updates notify `docs` when either the old or new
audience is public, including withdrawal from public view. Postgres delivers notifications
at commit and discards them on rollback. Admin and Dev may subscribe to `docs_drafts`;
signed-in viewers may subscribe to `docs`. These subjects expose change names only.

## Migration and verification boundary

The chain is `738f52e4241a` → `8a63de71c502` → `09c37f5a812d`, with the runtime schema
revision set to the last migration. Downgrading to the former main head removes the
documentation tables and their functions. Downgrading only the visibility migration
removes the audience column and guard, retaining comments and restoring the earlier
revision-based comment notification rule and parent page/revision constraint. Proposal
withdrawals retain public notifications at both migration revisions.

Focused database tests cover this round trip, model/schema parity, immutable records,
page and contribution revision ownership, publication autoflush, nested legacy backfill,
proposal base kinds, accepted results and notification audiences across migration states.
Documentation API authorization and browser behavior belong to later rollout steps.
