# Error Reporting

**Fake answers for:** clouderrorreporting.googleapis.com
**Hosts:** clouderrorreporting.googleapis.com (`src/graph/alert_triage/monitoring/error_reporting.py:12`, the default base URL).
**Plugin code:** `src/graph/alert_triage/monitoring/error_reporting.py` (client), `src/graph/alert_triage/triage/tools.py` (`error_group`), `src/graph/alert_triage/triage_run.py` (builds the reader with the run's token). Paths drop the leading `packages/plugins/alert-triage/`.

## Calls the plugin makes
| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| GET `/v1beta1/projects/{project}/groupStats` | `timeRange.period` (`PERIOD_1_DAY`); later pages `pageToken`. Header `Authorization: Bearer <reader>`. | `errorGroupStats[]`: `group.name`, `group.groupId`, `group.resolutionStatus`, `group.trackingIssues`, `count`, `affectedUsersCount`, `firstSeenTime`, `lastSeenTime`; `nextPageToken`. | `error_reporting.py:group_stats`, reached through `error_group` |
| GET `/v1beta1/{group.name}` | The group's resource name. | `name`, `groupId`, `resolutionStatus`, `trackingIssues`. | `error_reporting.py:group`, `events` |
| GET `/v1beta1/projects/{project}/events` | `groupId`, `timeRange.period`; later pages `pageToken`. | `errorEvents[]`: `eventTime`, `serviceContext.service`, `message`, `context`; `nextPageToken`. | `error_reporting.py:events` |
| PUT `/v1beta1/{group.name}` | The full group read by the GET, with only `resolutionStatus` changed to `RESOLVED`. | The updated group. | resolver only (PR 2) |

## State the fake must keep
- One project's groups, each with `name`, `groupId`, `resolutionStatus` and optional `trackingIssues`; its events, by group name.
- Read-only for the reader: groupStats, the group GET and events change nothing.
- The resolver's PUT changes only `resolutionStatus`; any other field difference from the GET is a 400. A status PUT never mints, mutes or links an issue.
- A token is checked through `holder` (`sign_in.holder`, scoped to `reader` in `world.py`; `authorized` stays for standalone tests). Missing, expired or other-account tokens get 401. Accepted scopes per method (`SCOPES`, verified 2026-12-04):
  - `groupStats.list` (`https://docs.cloud.google.com/error-reporting/reference/rest/v1beta1/projects.groupStats/list`): `cloud-platform`, `stackdriver-integration`.
  - `events.list` (`https://docs.cloud.google.com/error-reporting/reference/rest/v1beta1/projects.events/list`): `cloud-platform`, `stackdriver-integration`.
  - `groups.get` (`https://docs.cloud.google.com/error-reporting/reference/rest/v1beta1/projects.groups/get`): `cloud-platform`, `stackdriver-integration`.
  - `groups.update` (`https://docs.cloud.google.com/error-reporting/reference/rest/v1beta1/projects.groups/update`): `cloud-platform`, `stackdriver-integration`.
  A live allowed-account token lacking those scopes gets 403 `PERMISSION_DENIED` (`ACCESS_TOKEN_SCOPE_INSUFFICIENT`); the world refuses every update in PR 1, since the resolver account is not wired there.

## What the fake answers
`generator/world/fake_error_reporting.py` holds one project's groups and events. `firstSeenTime` and `lastSeenTime` are the earliest and latest `eventTime` by instant. Times compare by their whole second first, then by their fraction at any length. An event whose `eventTime` is missing, empty, not a string or not RFC 3339 is refused with `ValueError` when the fake is built. The response returns the stored string. `groupStats` computes stats across all seeded events rather than filtering by wall-clock `timeRange.period`, because seeded events are historical recordings replayed on later dates (honouring `timeRange.period` would need a clock tied to the case's alert time, and `triage/tools.py` already clips events to `incident_window`). It answers the four calls above; another verb or path is 404 before scope and project checks, another host is 404, and another project is 403 as the API gives. A missing group is `Requested entity was not found.`; the update body must carry exactly `name`, `groupId`, `resolutionStatus` and `trackingIssues`, and its other fields must equal the GET's.

## What a verifier can read back
- The group read, its stats and every returned event, in the fake's `state()`.
- The update body in the request log: it differs from the GET by `resolutionStatus` alone. A reader token gets 403; only a resolver token updates.
- No update when the deploy did not succeed.

## Recorded bodies we hold
None. The shapes are Google's discovery document for v1beta1 and the public API reference; no real call was made from this Mac.

## Not known yet
- Whether Google's PUT preserves a link added between the GET and the PUT; the read-modify-write is the chosen mitigation (a negligible race, named in the PR).
- Whether every Error Reporting notification mail carries a `console.cloud.google.com/errors/<id>` link; the reader accepts the id from the link, a bare id or the resource name.

