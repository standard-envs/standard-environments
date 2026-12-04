---
type: architecture
title: "Uploaded trace data"
description: "Private trace folders, inherited reader grants, agent lane trees and CAS retention."
status: draft
tags: [architecture, traces, privacy, retention]
related:
  - "okf/architectures/run-submission.md"
  - "okf/architectures/task-qa.md"
  - "okf/architectures/prepared-display-reads.md"
depends_on: []
sources:
  - resource: "services/api/src/ge_api/db/tables/traces.py"
  - resource: "services/api/src/ge_api/routers/traces.py"
  - resource: "services/api/src/ge_api/services/traces.py"
  - resource: "services/api/src/ge_api/services/transcript_projection.py"
  - resource: "services/api/src/ge_api/services/deleted_analysis_trees.py"
covers:
  - "services/api/tests/test_traces.py"
  - "services/api/tests/test_trace_display_projection.py"
  - "services/api/tests/test_trace_lane_tree.py"
---

# Uploaded trace data

`trace_folders` names an owner's collections. Each name is unique for that
owner. `trace_folder_shares` grants one account read access to a folder and the
groups and lanes it holds. `trace_groups` records the source, upload size, lane
count and conversion status (`uploaded`, `converting`, `ready` or `failed`).
The ORM loads the source and status as enums from the existing checked text columns.
`trace_lanes` holds the lead and its subagents. A parent link can reference only
a lane in the same group. At most one lead per group has no parent and depth zero.
Trace conversion (STA-283) owns cross-row ancestry and cycle validation and
derives each child's depth from its parent when writing lanes.

## Routes and access

Signed-in owners and explicit sharees can list folders, read folder details
with group summaries, read a group's nested lanes and read a lane's display.
Each read queries the folder's current owner or grant. A denied ID has the same
404 response as a missing ID. Admins and devs are refused even when they own the
folder or hold a share. Only the owner can create a folder under their account,
rename or delete it, grant or revoke a share, or delete a group. A share gives
no write access.

Creation and rename trim surrounding whitespace and reject an empty name.
Sharing returns an empty 204 for an eligible recipient or an unknown account.
An unknown account creates no grant. Sharing with the folder's owner, an admin
or a dev returns 409.

Group and folder responses omit all CAS digests. Group reads build and encode the
nested lane tree iteratively, starting at root lanes and preserving ID order.
The display route waits for a shared transcript projection slot after authorizing
the lane's folder. The slot covers the stored ATIF size check and verified read,
then parsing, masking and fragmentation. A cancelled request holds its slot until
an active storage read or projection thread finishes. The route uses the trial
display's existing limits. A lane without readable ATIF returns 404. An oversized
playback returns 413.

## Retention

The schema marks the pending upload manifest and both lane digests as live CAS
roots. Folder and group deletion record those addresses as reclaimable in the
same transaction that deletes the rows. The route locks the folder, groups and
lanes before collecting their addresses. The existing stopped-writers
content-store sweep reclaims eligible objects from the shared CAS while
preserving objects that another live record or its manifest still references.
