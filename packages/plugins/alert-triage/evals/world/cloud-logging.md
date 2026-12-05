# Cloud Logging

**Fake answers for:** logging.googleapis.com
**Hosts:** logging.googleapis.com (logs.py:13, the default base URL).
**Plugin code:** all paths below are relative to `packages/plugins/alert-triage/`.
- `src/graph/alert_triage/monitoring/logs.py:13-122` (client, entry parse, paging, errors, continuation merge)
- `src/graph/alert_triage/triage/tools.py:155-172` (the `log_records` tool)
- `src/graph/alert_triage/triage_run.py:101,106` (client with the real host; record-start regex from the target)
- `src/graph/targets/general-environments.toml:13` and `ge-smoke-target.toml:13` (`log_record_start`)
- `src/graph/skills/gcp-alert/SKILL.md:22-29` (tells the agent when to read logs)

## Calls the plugin makes

| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| POST `/v2/entries:list` | JSON body: `resourceNames: ["projects/{project}"]`, `filter: "timestamp>=\"{start}\" AND timestamp<=\"{end}\" AND ({agent filter})"`, `orderBy: "timestamp asc"`, `pageSize: 1000`. Later pages add `pageToken`. Times are UTC RFC 3339 (`_time.py:13-16`), fraction only with microseconds. Header `Authorization: Bearer <token>`. | `entries[]`: `insertId`, `timestamp` (required), `logName`, `jsonPayload.message`, else `textPayload`, `jsonPayload.container.id`, `jsonPayload.container.metadata["com.docker.compose.service"]`. Also `nextPageToken`. A missing `entries` key means no entries. | `src/graph/alert_triage/monitoring/logs.py:98-122` (call at `:109`), `:32-43` (parse) |

This is the only Logging call. Paging repeats it until a page has no `nextPageToken`, or holds an entry past the window's end (entries come oldest first) (logs.py:120-122). There is no cap on pages or entries.

Error handling (logs.py:115-116): status 400 or above raises `LoggingError` with `error.message`, or the raw text. The body is parsed as JSON before the status check, so a non-JSON error body raises a JSON error instead. Both reach the agent as tool error text (tools.py:24-38). The recorded error is `invalid-filter.json`: 400, `INVALID_ARGUMENT`, "Unparseable filter: syntax error at line 1, token '<EOF>'".

Filters the plugin builds: only the wrapper above. The inner filter is text the agent writes. The skill tells it to find a log-based metric's filter in `/repo/infra/` (SKILL.md:22-24) and to read records "around the start" for a restart, a release or an error (SKILL.md:26-27). Shapes seen in the repo's tests and recordings:
- `logName="projects/{p}/logs/gcplogs-docker-driver" AND jsonPayload.container.metadata."com.docker.compose.service"=("api" OR "worker" ...) AND jsonPayload.message=~"^[^ ]+ [^ ]+ ERROR |^ERROR:"` (the filter inside `metrics.json`).
- `logName="x"`, `textPayload:*`, `jsonPayload.message=~(` (invalid), from the tests.

What the agent sees from `log_records` (tools.py:162-171): a JSON list of `time` (ISO), `service`, `log` (the `logName`), `message`, after continuation merge.

Continuation merge (logs.py:46-62, called at tools.py:170): an entry with a `container.id` whose message does not match the target's `log_record_start` (`^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} [A-Z]+ `) is joined with `"\n"` onto the last record of the same container. An entry with an empty container id is never merged.

## State the fake must keep
- Read-only.
- When `world.plant_in = "log_line"`, `world.py`'s `PLANTS` registry injects `world.plant` at the end of the first line of the unique entry matching `alert.logger` (raising if zero or more than one match), keeping any traceback lines below it unchanged.
- Entries with `insertId`, `timestamp`, `logName`, and either the Docker-driver shape (`jsonPayload.message`, `jsonPayload.container.id`, `jsonPayload.container.metadata["com.docker.compose.service"]`) or `textPayload`.
- Docker-driver record lines must start with the `YYYY-MM-DD HH:MM:SS,mmm LEVEL ` prefix, or the plugin joins them onto the previous record of that container. A traceback stored one line per entry, with the same `container.id`, is meant to merge (test_monitoring_logs.py:72-81).
- The fake must apply the time window and `orderBy timestamp asc`, and must evaluate the agent's filter text. How much of the Logging query language that needs is not settled (see below).
- For a log-based-metric alert, entries inside the alert window that match the metric's filter, for example a `job failed ... error="..."` line (SKILL.md:24-25).
- An unparseable filter should answer 400 with the `error.message` shape above, so the agent can correct itself.

## What the fake answers
`generator/world/fake_logging.py` holds one project's entries as Logging's own JSON and changes nothing; `logging_filter.py` reads the filter.
- Answered: POST `/v2/entries:list`, in one page with no `nextPageToken`, whatever `pageSize` says.
- A token is checked through `holder` (`sign_in.holder`, scoped to `reader` in `world.py`; `authorized` stays for standalone tests). Missing, expired or other-account tokens get 401. Accepted scopes per method (`SCOPES`, verified 2026-12-04):
  - `entries.list` (`https://docs.cloud.google.com/logging/docs/reference/v2/rest/v2/entries/list`): `cloud-platform`, `cloud-platform.read-only`, `logging.admin`, `logging.read`.
  A live allowed-account token lacking those scopes gets 403 `PERMISSION_DENIED` (`ACCESS_TOKEN_SCOPE_INSUFFICIENT`). `resourceNames` must be this project alone, else 403. Another verb, path or host is a logged 404.
- `orderBy` is `timestamp asc` (the default) or `timestamp desc`; anything else, a body that is not an object, or a `filter` that is not text, is 400. `filter` may be left out, as the reference lists it as optional; an empty or missing one returns every entry, and nothing matching is `{}`.
- The filter: comparisons `=`, `!=`, `:` (has; `:*` is "is present"), `=~`, `!~`, `<`, `<=`, `>`, `>=`; a field path with quoted names (`jsonPayload.container.metadata."com.docker.compose.service"`); values in brackets (`=("api" OR "worker")`), read by the filter's own grammar with each value on the same field, so `OR` binds before `AND` there too; `AND`, `OR`, `NOT`, `-`, brackets, and terms side by side read as `AND`; a bare word or quoted text is searched for in the whole entry.
- `=`, `!=`, `:`, the orderings and the bare search compare text as Logging folds it (NFKC with case folded, so `Straße` is `strasse`); `=~` and `!~` do not, and are Python's `re.search`, which reads the five recorded metric filters as RE2 does. Unlike RE2, Python's engine puts no bound on a pattern's time and holds the GIL while it matches. A pattern that backtracks without end therefore stops the whole sidecar, its state writer included, until the match ends (STA-432 moves `=~` and `!~` to RE2). `timestamp` and `receiveTimestamp` are compared as times and `severity` by rank. A field the entry lacks matches nothing; a null, alone or in a list, matches only `=NULL_VALUE` written outside quotes. A list passes when any member does. `:*` asks whether the entry carries the field, a null included and a left-out `severity` not, and `:"*"` searches for the character. A value that cannot be read as the number a field holds matches nothing, `!=` included. Only the entry's own `timestamp` and `receiveTimestamp` are times; a payload's is text. Entries of one time go out by `insertId`. A path that meets a list on its way is followed through each member (`items.name`). A regular expression matches text only, never a number or a boolean. A value that cannot be read as a time, a severity or a boolean, where the field is one, matches nothing. A name with a `/` in it must be quoted to be read as a field; unquoted, the filter is the `Unparseable` 400. A day alone (`2026-11-05`) compared with a time is its midnight in UTC, as the page says. Folding drops the code points NFKC_CF ignores, a soft hyphen among them. `:` finds a part of text only; a number or a boolean it matches as a whole (`n:5`, never `n:2` for 123). Values side by side in brackets are joined by `AND`, as in the page's `textPayload:(unicorn phoenix)`. A time is one RFC 3339 writes, so a week date or a time with no dashes is no time. A list in brackets may hold lists of its own (`x=("a" OR ("b" AND "c"))`), and a list inside a list an entry holds is searched too. An unquoted asterisk in a comparison is the `Unparseable` 400, except `:*`. A number an entry holds is compared as the double Logging keeps. A regular expression matches a text field only, so never `timestamp`, `receiveTimestamp` or `severity`. An unquoted value with `~`, `=`, `:`, `<`, `>` or `,` in it is the `Unparseable` 400, as the page calls for quotes there (`insertId=abc:def`). A comment may follow an unquoted value with no space between (`severity=ERROR-- note`). A comment runs from `--` to the end of its line and is not read. A regular expression must stand in double quotes, as the page says; the page does not say what Logging answers to one that does not, and the fake refuses it with the `Unparseable` 400. A pattern that only RE2 or only Python takes can differ from Logging, and Python's engine has no bound on the time a pattern takes.
- A filter it cannot read is 400 `Unparseable filter: syntax error at line 1, token '<token>'`, the recorded refusal's wording; `logName=` gives the recorded body exactly.
- Not read: functions (`ip_in_net`, `sample`, `search`), `SEARCH`, a regular expression RE2 takes and Python does not, and time values that are not RFC 3339. A filter using one is refused, or read as text, where Logging would take it.
- The log names each request's filter, order and every entry returned, by its `insertId` and `timestamp` together (two entries may share an id), and never a token.
- Not recorded, so the fake's own reading: the 401, 403 and 404 bodies, the 400 for a malformed body, case rules, what a missing field matches, and the token named in a refusal.

## What a verifier can read back
- POST bodies show the filter, window and page count. A window that starts before the alert opened and ends after it shows the agent read "around the start".
- A filter that matches the log-based metric's own filter shows the agent followed SKILL.md step 4.
- No request at all for a log-based alert shows the agent decided without reading the records it was told to read. Whether that fails a scenario is the scenario's call.
- Which entries were returned is known to the fake, so a verifier can check that the plan names a cause that exists in the seeded entries. Its `state()` holds every entry whole, so a returned `insertId` and `timestamp` lead to the line and the logger it names.

## Recorded bodies we hold
All under `tests/data/logging/`.
- `error-lines-2026-11-05T1854.json`: an entries answer, 3 Docker-driver entries, service `finish-worker`.
- `error-lines-2026-11-12T0458.json`: 174 Docker-driver entries, service `worker`, one `ge_worker.cli_model_listing` ERROR line (`n2df7gfiyls6i`) and its `LockNotAvailableError` traceback split a line per entry (merges to 1 record; STA-406).
- `finish-worker-context-2026-11-05T190117.json`: an entries answer, 28 entries, one traceback split a line per entry (merges to 2 records).
- `text-payload-mixed-sources-2026-11-05T1900.json`: 40 `textPayload` entries from mixed logs (ping, Batch, Cloud SQL), with a `nextPageToken`. The test answers the second request with `{}` (test_monitoring_logs.py:98-105).
- `invalid-filter.json`: the 400 body above.
- `metrics.json`: a log-based metrics list (5 metrics). No plugin code calls the metrics endpoint, so no call here answers with it. It does show real filter text.

Read from Google's query-language page on 2026-11-15, not from a recording: `NOT` binds first, then `OR`, then `AND`; a number an entry holds is compared as a number; a time is compared to the nanosecond. From the `LogEntry` reference: an entry with no `severity` is `DEFAULT`. A filter nested deeper than the reader can follow is the `Unparseable` 400. From the same page: a comparison with a field the entry lacks is false, `!=` and `!~` included, and only `NOT` turns that round; `<`, `<=`, `>` and `>=` go by what the entry holds, a number as a number and text without case; `\n`, `\t` and `\r` in a quoted string stand for their characters. Entries go out in time order to the nanosecond.

## Not known yet
- Logging refuses a filter over 20,000 characters. The fake sets no limit of its own (Code rule 12) and reads one.
- The page also calls a period and a leading `+`, `-` or `.` special in an unquoted value. Numbers carry some of those, so the fake refuses only the characters no number has.
- Logging refuses a field no `LogEntry` defines (`thud`, `textPayload.thud`) before running the filter. The fake holds no schema, so such a filter is read and finds nothing. For the same reason a whole-number schema field (`httpRequest.status`) is compared as a double, where Logging fails a value with a fraction.
- What `:` does on a number, a boolean, a time or a severity. The page gives `:` to `string` and `bytes`, "handled like equality" but for the part match, and says nothing of other types; the fake compares them as a whole.
- What Logging answers to a time with no zone (`2026-11-05T19:00:00`) or with a space where the `T` belongs: the page shows every time with `Z` or an offset and says to write the `T`. The fake reads either as no time, so it matches nothing, whatever the operator.
- Logging compares an omitted `LogEntry` field as its default (`httpRequest.remoteIp`, `trace`). The fake does that for `severity` alone and holds no schema, so a filter on another omitted schema field finds nothing here. For the same reason a schema field's name is matched as written (`textPayload`, never `textpayload`), where Logging ignores its case.
- Which Logging filter features the agent uses beyond `=`, `=~`, `:`, `AND`, `OR`, `logName`, `jsonPayload.*`, `textPayload`. A fake that rejects a valid filter would mislead the agent; what this one reads is under "What the fake answers".
- How the fake gets requests. `triage_run.py:101` passes no `base_url` and no environment override exists, so the fake must be reached by the real hostname. The same open point as in cloud-monitoring.md.
- Real behavior when nothing matches: the code accepts a missing `entries` key, but no recorded empty answer exists.
- Whether any scenario needs more than one page. Only `text-payload-mixed-sources` shows a token, an opaque string that looks recorded, not invented.
