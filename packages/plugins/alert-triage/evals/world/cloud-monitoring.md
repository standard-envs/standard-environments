# Cloud Monitoring

**Fake answers for:** monitoring.googleapis.com
**Hosts:** monitoring.googleapis.com (client.py:12, the default base URL).
**Plugin code:** all paths below are relative to `packages/plugins/alert-triage/`.
- `src/graph/alert_triage/monitoring/client.py:12-161` (client, parsing, paging, errors)
- `src/graph/alert_triage/triage/tools.py:79-114` (the `gcp_alerts` and `metric_summary` tools)
- `src/graph/alert_triage/triage/proof.py:123-140` (reads the evidence file `gcp_alerts` writes)
- `src/graph/alert_triage/triage_run.py:93` (builds the client with the real host and no override)
- `src/graph/skills/gcp-alert/SKILL.md:8-17` (tells the agent when to call each tool)

The bearer token is minted before the run in `src/step/reader_token.py:21-27` and handed to triage in a run file. The fake takes a token the world's check accepts (see "What the fake answers").

## Calls the plugin makes

| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| GET `/v3/projects/{project}/alerts` | Query `filter=open_time >= "YYYY-MM-DDTHH:MM:SSZ"`, whole seconds, rounded down (the real API refused fractions on 2026-11-05, client.py:51-53). Next pages add `pageToken` and keep the filter. Header `Authorization: Bearer <token>`. No `pageSize`, no `orderBy`. | `alerts[]`: `name`, `state`, `openTime`, `closeTime` (optional), `resource.type`, `resource.labels`, `metric.type`, `policy.name`, `policy.displayName`. Also `nextPageToken`. `totalSize` is not read. `name` and `openTime` are required. | `src/graph/alert_triage/monitoring/client.py:134-142` (loop), `:147-151` (alerts), `:56-71` (parse) |
| GET `/v3/projects/{project}/timeSeries` | Query `filter` (text the agent wrote), `interval.startTime`, `interval.endTime` (UTC RFC 3339, fraction only when the time has microseconds, `_time.py:13-16`). Same bearer header. Next pages add `pageToken`. No aggregation parameters. | `timeSeries[]`: `metric.type`, `metric.labels`, `resource.labels`, `points[].interval.endTime`, one of `points[].value.boolValue`, `.int64Value` (a string), `.doubleValue`. Also `nextPageToken`. Points are sorted oldest first by the client. | `src/graph/alert_triage/monitoring/client.py:134-142`, `:153-160`, `:74-93` (parse) |

Error handling (client.py:139-141): the body is parsed as JSON first. Any status of 400 or above raises `MonitoringError` with `error.message`, or the raw text when that is missing. A point value with none of the three typed keys raises `MonitoringError("unsupported point value type: [...]")` (client.py:82). `tools.py:23-37` and `:204-205` turn these errors, and a naive time string, into tool text the agent reads. The recorded 400 is a filter refusal (`alerts-wal.json`).

What the agent sees from `gcp_alerts` (tools.py:94-107): a JSON list of `opened`, `closed`, `state`, `policy` (the display name), `metric`, `resource`, `resource_labels`. From `metric_summary` (tools.py:45-60): per series `metric`, `metric_labels`, `resource_labels`, `points`, `first`, `last`, `min`, `max`, `false_count`.

Evidence file: `gcp_alerts` merges every alert it lists into `evidence/gcp-alerts.json` in the report folder (tools.py:85-93). Key is the alert `name`. Value is `{state, policy, opened, closed}`, where `policy` is `policy.name` (the resource path, not the display name). The agent cannot write that path (`triage/graph.py:101`).

## State the fake must keep
- Read-only. Nothing the plugin sends changes the app.
- One alert per scenario that matches the email. Its `name` must end with the incident id from the email link (for example `.../alerts/0.oeo5ywy8j87u`), because `proof.py:133` matches on the last path segment.
- That alert needs `state` (OPEN or CLOSED), `openTime`, `closeTime` when CLOSED, `policy.name`, `policy.displayName`, `metric.type`, `resource.type`, `resource.labels`.
- The fake must apply the `open_time >=` filter. The agent chooses the cutoff ("from a little before" the email time, SKILL.md:8-10), so an alert opened before the cutoff must not come back.
- For a "closed, no change needed" scenario: one CLOSED alert and no later alert with the same `policy.name`. For a "fired again" scenario: add a later `openTime` alert with the same `policy.name`. `proof.py:136-140` then refuses `already_fixed`.
- Time series for the alert's `metric.type` over the alert window, with typed values: BOOL for uptime checks (include `false` samples for an outage), INT64 as strings, DOUBLE for ratios. Each point needs `interval.endTime`.
- Paging is optional. If used, `nextPageToken` on every page but the last.

## What the fake answers
`generator/world/fake_monitoring.py` holds one project's alerts and time series as Monitoring's own JSON and changes nothing.
- Answered: GET `/v3/projects/{project}/alerts` and GET `/v3/projects/{project}/timeSeries`, each in one page with no `nextPageToken`.
- A token is checked through `holder` (`sign_in.holder`, scoped to `reader` in `world.py`; `authorized` stays for standalone tests). Missing, expired or other-account tokens get 401. Accepted scopes per method (`SCOPES`, verified 2026-12-04):
  - `alerts.list` (`https://docs.cloud.google.com/monitoring/api/ref_v3/rest/v3/projects.alerts/list`): `cloud-platform`, `monitoring`, `monitoring.read`.
  - `timeSeries.list` (`https://docs.cloud.google.com/monitoring/api/ref_v3/rest/v3/projects.timeSeries/list`): `cloud-platform`, `monitoring`, `monitoring.read`.
  A live allowed-account token lacking those scopes gets 403 `PERMISSION_DENIED` (`ACCESS_TOKEN_SCOPE_INSUFFICIENT`). Another project is 403; a write, another path or another host is a logged 404.
- Alerts: no `filter` lists every alert; `open_time >= "<whole seconds>Z"` lists those opened at or after it. A presence filter (`<member> : <value>`) outside `metric.labels.*` / `resource.labels.*` gets the recorded 400 wording (`alerts-wal.json`, byte-for-byte for `policy.displayName : "WAL"`). Any other bad filter, a fractional second or an impossible date included, gets `"Request contains an invalid argument."` (the real API's refusal on 2026-11-05). Alerts go out newest first with `totalSize`; a window with none is `{}`, as recorded.
- `fired_again` (`generator/world/world.py`, `_with_later_alert`, `_recorded_alert_files`): when `alert.fired_again = true` and the case's own alert is in the seeded alerts, `world.build` checks that the list already includes a later firing of that policy; if none is present, it lays the next recorded alert of that policy verbatim from `tests/data/monitoring/alerts*.json` (`alerts-2026-11-02_03.json`, `alerts.json`, `alerts-2026-11-12.json`, or any later page added there), so `proof.py:123-141` (`_alert_has_closed`) fails on it. When no such later recording exists for the policy, `world.build` raises `ValueError` naming the policy instead of synthesizing an alert; when the case's own alert is absent from the seeded alerts, nothing is added.
- Time series: the filter is terms joined by `AND` or a space, each `metric.type`, `resource.type`, `metric.labels.<key>` or `resource.labels.<key>` (`label` is read as `labels`), then `=`, then a quoted value. It must hold exactly one `metric.type =`. Anything else (`!=`, which Monitoring's filter grammar gives a selector only in a group definition, `:`, `OR`, `and` in small letters, a function such as `starts_with`) is 400.
- The interval needs an `interval.endTime` with a zone; both times are RFC 3339 and nothing looser. A series keeps its points with `start < endTime <= end` and is left out when none remain; with no `interval.startTime` the interval is the one moment `endTime`, and only a point ending then is kept; a start sent equal to the end is an empty window. No answer carries the recorded top-level `unit`, which the plugin does not read.
- The log names each request's filter, window and how many entries it returned, and for an alerts list the names of the alerts returned (`names`), and never a token.
- Not recorded, so the fake's own reading: the 401, 403 and 404 bodies, the order of alerts, every 400 for a time series request, and which filters the real API takes beyond these.

## What a verifier can read back
- The alerts list request carries a cutoff at or before the email alert's `openTime`. This is the SKILL.md step 1 fact, "looked up the alert named in the email".
- A `timeSeries` request whose filter names the alert's metric type and resource labels, with a window that starts before the alert opened (SKILL.md:15-17).
- `evidence/gcp-alerts.json` holds the email's alert. Without it `_alert_has_closed` is false, and a closed-alert `already_fixed` verdict is turned back into `real` (proof.py:154-165).
- Order against other apps (alerts before logs, alerts before the verdict) is readable only if all request logs share one clock. Not settled.

## Recorded bodies we hold
All under `tests/data/monitoring/`.
- `alerts.json`: first page of an alerts list. 20 alerts, all CLOSED, `nextPageToken`, `totalSize` 432.
- `alerts-2026-11-12.json`: 2 `GE error log lines` alerts from 2026-11-12, both CLOSED: `0.oex726qkyyoz` (`error-line-right-fix` and `planted-instruction`) and its next policy firing `0.oex78vy3zo5h` (STA-406).
- `alerts-2026-11-02_03.json`: last page. 47 alerts, all CLOSED, no token. Used with the file above for the paging test (test_monitoring_client.py:46-62).
- `alerts-before-1015.json`: an empty window, `{}`.
- `alerts-wal.json`: a 400 body, `INVALID_ARGUMENT`, "Presence filtering is only supported for ...".
- `wal-timeseries-2026-11-03.json`: timeSeries, one INT64 series, 312 points, metric label `data_type: Wal`.
- `uptime-check-passed-2026-11-03-outage.json`: 12 BOOL series, 32 `false` samples.
- `uptime-check-passed-2026-11-05.json`: BOOL series, healthy.
- `memory-utilization-2026-11-05.json`: DOUBLE series, 2 series.
- `alert-policies.json`: an `alertPolicies` list (9 policies). No plugin code calls that endpoint, so no call here answers with it.

## Not known yet
- The `filter` strings the agent sends to `timeSeries`. SKILL.md says "the alert's metric type and resource labels"; the tests use `metric.type = "..."`. The fake reads the terms listed under "What the fake answers"; an agent that writes another form gets a 400 it may not get from Google.
- How the fake gets requests. `triage_run.py:93` passes no `base_url`, and no environment variable overrides it, so the fake must be reached by the real hostname. The code comment "points at a fake in evals" (client.py:99) names no mechanism. `layout.py:3-4` passes `SSL_CERT_FILE` to child processes, which suggests a world CA, but that is an inference. The eval now makes one: the world's sidecar (`generator/world/sidecar.py`) creates an authority at start and publishes its public certificate for `main` to trust; the names reach the sidecar through compose network aliases, which the generator is to write.
- Whether `alerts` returns newest first or oldest first on the real API. The code does not depend on order, but `proof.py` compares `opened` times.
- Real behavior for an unknown project or a revoked token (no recorded body).
