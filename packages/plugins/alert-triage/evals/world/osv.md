# OSV.dev

**Fake answers for:** api.osv.dev
**Hosts:** api.osv.dev (osv.py:9, the default base URL). No key, no auth header.
**Plugin code:** all paths below are relative to `packages/plugins/alert-triage/`.
- `src/graph/alert_triage/advisories/osv.py:9-111` (client, record parse, version-floor rule)
- `src/graph/alert_triage/triage/tools.py:141-164` (the `locked_copies` tool, which makes the calls)
- `src/graph/alert_triage/triage/locked.py:44-65` (where package, version and ecosystem come from)
- `src/graph/alert_triage/triage/gate.py:45-59` and `triage/proof.py:49-61` (checks that depend on the scan)
- `src/graph/alert_triage/triage_run.py:96` (client built with the real host and no override)
- `src/graph/skills/aikido-dependency/SKILL.md:13-16` (tells the agent to call `locked_copies`)

## Calls the plugin makes

| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| POST `/v1/query` | JSON body `{"package": {"name": <package>, "ecosystem": <"npm" or "PyPI">}, "version": <locked version>}`. Later pages add `"page_token": <next_page_token>`. No auth header. No plugin-set User-Agent. | `vulns[]`: `id` (required), `aliases`, `summary`, `database_specific.severity`, `published`, and `affected[]` with `package.name`, `ranges[].type`, `ranges[].events[]` (`introduced`, `fixed`). Also `next_page_token`. | `src/graph/alert_triage/advisories/osv.py:96-111` (call at `:104`), `:28-60` (parse); `tools.py:148` |

One request per locked copy of the package (tools.py:147-148), plus follow-up pages. The package string is whatever the agent passed to `locked_copies`. The version and the ecosystem come from the repository's lockfiles: `pnpm-lock.yaml` and `package-lock.json` give `npm`, `uv.lock` gives `PyPI` (locked.py:44-48). So the fake must see the clone's real versions.

Error handling (osv.py:105-106): for a status other than 200 the client first parses the body as JSON. A JSON object raises `OSVError` with its `message`, or with the raw text when that key is absent. A body that is not JSON raises a JSON parse error instead. The agent reads either as tool error text (tools.py:23-37). A 200 with no `vulns` (the recorded `{}`) means no advisories.

How the answer is used:
- `vulnerable` is true when any record came back (tools.py:152). The plugin does not re-check the queried version against the ranges, so the fake must return only records that affect that version.
- `_ranges` (osv.py:28-48) keeps only `affected[]` entries whose `package.name` equals the package string exactly, skips `GIT` ranges, and pairs each `introduced` with the next `fixed`. A range with no `fixed` (for example only `last_affected`) counts as open-ended, so no fix exists.
- `floor` (osv.py:68-77) is the highest `fixed` among the ranges that hold the version, or null when any holding range has no fix. Versions compare on their first three numbers.
- `affected[]["package"]["name"]` is indexed directly, so an `affected` entry without `package` breaks the parse.

What the agent sees from `locked_copies` (tools.py:149-164): rows of `path`, `version`, `vulnerable`, `floor`, `advisories` (ids). The fuller `detail` (id, aliases, summary, severity, published, ranges) goes to `evidence/locked-copies.json`, keyed by package, merged across calls.

## State the fake must keep
- Read-only.
- Per scenario: for each (ecosystem, package) the repository locks, the advisory records and their ranges. The fake does the version match itself and answers with only the records that cover the queried version.
- Record fields as above. `affected[].package.name` must equal the package spelling the agent will use. For PyPI the plugin does not normalize that name before comparing (osv.py:32).
- A clean copy answers `{}` with status 200.
- Paging is optional. If used, `next_page_token` on every page but the last, and the fake must read `page_token` from the body.
- Consistency with the cloned repository: the fake's records must match the versions in that clone's lockfiles, or the agent's table will disagree with what the gate checks.

## What a verifier can read back
- One POST per locked copy of each package the alert names, with `package.name`, `ecosystem` and `version`. This shows `locked_copies` ran for each package. `gate.py:45-48` fails the triage check for a named package that was not scanned, and `proof.py:49-61` refuses a "no vulnerable copy" `already_fixed` without the scan.
- The queried versions equal the clone's locked versions (a mismatch means the agent guessed).
- Whether the agent queried a package the alert does not name, and how many times it repeated a query.
- Not readable from OSV: whether the agent used the advisory text correctly in its plan.

## Recorded bodies we hold
All under `tests/data/osv/`.
- `query-undici-7.30.0.json`: answer to `POST /v1/query` for undici, npm, 7.30.0. 8 records. The first has ranges 4.0.0 to 6.29.1, 7.0.0 to 7.30.1 and 8.0.0 to 8.12.2. The floor for 7.30.0 is 7.30.1 (test_advisories_osv.py).
- `query-undici-7.30.1.json`: answer to the same query at 7.30.1. `{}`.
- `query-ip-2.0.0.json`: answer for ip, npm, 2.0.0. 2 records, one fixed in 2.0.1 and one with only a `last_affected`, so no clear version.
- `vuln-missing.json`: `{"code": 5, "message": "Vulnerability not found"}`. A test uses it as a 404 answer to `/v1/query` (test_advisories_osv.py `test_a_refusal_carries_the_apis_message`). The file name suggests it was recorded from a single-record lookup, which the plugin does not make.
- `vuln-first.json`: one full OSV record (keys `id`, `aliases`, `summary`, `details`, `severity`, `affected`, `references`, `modified`, `published`, `schema_version`, `database_specific`). No test or code reads it. It answers a `GET /v1/vulns/{id}`, which the plugin never calls.

## Not known yet
- No recorded multi-page answer. The paging test invents its token (`"P:recorded-shape"`, test_advisories_osv.py `test_it_follows_the_page_token_to_the_last_page`). Real page size and token shape are unconfirmed.
- No recorded non-200 answer for `/v1/query` itself. The 404 above is from the test's own choice.
- How the fake gets requests. `triage_run.py:96` passes no `base_url` and no environment override exists, so the fake must be reached by the real hostname. Same open point as in cloud-monitoring.md.
- Whether any scenario touches a PyPI package, which would need the fake to follow OSV's name spelling rules. Only npm records are recorded.
