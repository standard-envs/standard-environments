# Cloud Resource Manager

**Fake answers for:** cloudresourcemanager.googleapis.com
**Hosts:** cloudresourcemanager.googleapis.com (iam.py:8, the default base URL).
**Plugin code:** all paths below are relative to `packages/plugins/alert-triage/`.
- `src/graph/alert_triage/monitoring/iam.py:8-45` (the client and its one call)
- `src/graph/alert_triage/triage/tools.py:134-139` (the `iam_policy` tool)
- `src/graph/alert_triage/triage_run.py:95` (client built with the real host and no override)
- `src/graph/skills/gcp-alert/SKILL.md:28-29` (tells the agent to compare live grants with `/repo/infra/`)

## Calls the plugin makes

| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| POST `/v3/projects/{project}:getIamPolicy` | JSON body `{"options": {"requestedPolicyVersion": 3}}`. Header `Authorization: Bearer <token>`. `{project}` is the project id string the run carries (the same id used for Monitoring and Logging). | `bindings[]`, each passed through whole: `role`, `members[]`, and `condition` (`expression`, `title`) when present. Nothing else is read: `etag` and `version` are ignored. A missing `bindings` key reads as an empty list. | `src/graph/alert_triage/monitoring/iam.py:37-45` |

One call per `iam_policy` tool call. The tool then filters in the plugin (tools.py:139): it keeps each binding where the `member` argument is a substring of any entry in `members`. An empty `member` keeps every binding. A binding with no `members` key counts as no match.

Error handling (iam.py:42-44): the body is parsed as JSON first. Status 400 or above raises `IamError` with `error.message`, or the raw text. The agent reads that as tool error text (tools.py:23-37). The test inlines a 403: `{"error": {"code": 403, "message": "The caller does not have permission", "status": "PERMISSION_DENIED"}}` (test_iam.py:44-56).

What the agent sees from `iam_policy` (tools.py:139): a JSON list of the matching bindings, unchanged.

No evidence file is written for this call.

## State the fake must keep
- Read-only. The plugin never calls `setIamPolicy`.
- One policy for the project: `version` 3, an `etag`, and `bindings`.
- Each binding: `role` (a `roles/...` or `projects/{p}/roles/...` string), `members` (strings such as `serviceAccount:name@{project}.iam.gserviceaccount.com`), and optionally `condition` with `expression` and `title`.
- For a scenario about access or grants, the live policy must differ from, or match, what `/repo/infra/` declares, whichever the scenario means. The agent compares the two (SKILL.md:28-29).
- The recorded policy has a binding for `alert-triage-reader@` with `roles/monitoring.viewer` and another with `roles/logging.viewer`. The existing test depends on those two (test_triage_tools.py:226-235), so a seed that reuses its shape should keep them.

## What the fake answers
`generator/world/fake_resource_manager.py` holds one project's IAM policy as Resource Manager's own JSON and changes nothing.
- Answered: POST `/v3/projects/{project}:getIamPolicy`. `requestedPolicyVersion` 3 returns the policy whole. 0, 1 or none returns `version` 1 and every binding without its `condition`. Any other version, or a body that is not an object, is 400.
- A token is checked by a function the world passes in. Without one the call is 401. Another project is the 403 the plugin's own test holds. Another verb, `setIamPolicy`, another API version or another host is a logged 404.
- A policy seeded with no `bindings` answers without the key at every version, which the plugin reads as an empty list. A version written as a whole-number float (`3.0`) is that version.
- The log names the version asked, or `invalid` for one the fake refuses, and never a token or a member.
- Not recorded, so the fake's own reading: the 400, 401 and 404 bodies, and what IAM returns below version 3.

## What a verifier can read back
- A `getIamPolicy` request with `requestedPolicyVersion: 3` shows the agent read the live policy before deciding on an access or grant alert. The member substring the agent filtered by is not in the request, only in the tool call, so the fake cannot see it.
- No request on a grants alert shows the agent compared nothing live. The plugin does not enforce the comparison. Only the skill text asks for it.

## Recorded bodies we hold
- `tests/data/iam/project-policy.json`: the answer to `getIamPolicy` for the project. Keys `bindings`, `etag`, `version` (3). 36 bindings, 4 with a `condition`. Member types: 66 `serviceAccount:` entries and 3 `user:` entries. The `user:` entries are all the placeholder `user:principal@example.com`, so the file holds no personal address.
- A 403 refusal body is inline in `tests/test_iam.py`, not in a file.

## Not known yet
- Whether the reader's token may read the policy at all. The plugin sends the token `reader_token.py` mints, whose scopes are `monitoring.read` and `logging.read` only, and no recording shows Resource Manager taking a token without `cloud-platform` or `cloud-platform.read-only`. The fake leaves the check to the world, so the server decides; until it is tried against Google, a scenario that depends on `iam_policy` is unproven.
- How the fake gets requests. `triage_run.py:95` passes no `base_url` and no environment override exists, so the fake must be reached by the real hostname. Same open point as in cloud-monitoring.md.
- Whether the real API accepts a project id or only a number on the `v3` path. The code sends the id string and the recording was made that way (test_iam.py:12 cites `#1706`), but no request path was recorded.
- Which `member` strings the agent will pass beyond the two examples in the tool's own docstring (`alert-triage-reader@`, `serviceAccount:ge-batch-worker@`).
