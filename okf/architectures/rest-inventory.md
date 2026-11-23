---
type: architecture
title: "REST inventory"
description: "A generated list of every API operation, its kind, and the web data files that call it."
resource: "web/scripts/rest-inventory.mjs"
tags:
  - architecture
  - tooling
timestamp: "2026-11-23T14:35:00Z"
status: draft
sources:
  - resource: "web/scripts/rest-inventory.mjs"
  - resource: "web/scripts/rest-inventory.marks.json"
  - resource: "services/api/openapi.json"
  - resource: "services/api/scripts/export_openapi.py"
covers:
  - "web/scripts/rest-inventory.mjs"
  - "web/scripts/rest-inventory.marks.json"
  - "web/scripts/rest-inventory.test.mjs"
  - "web/rest-inventory.json"
---

`web/rest-inventory.json` holds one row per operation in `services/api/openapi.json`: method, path, tag, summary, kind, and the `web/src/data` files that call it. `pnpm --dir web rest-inventory` rewrites it. `pnpm --dir web rest-inventory:check` writes nothing and exits 1 when the committed file differs from a fresh run. The file carries no commit or time, so a rerun writes the same bytes.

## Kinds

The first rule that fits gives the kind.

1. A `routes` mark in `web/scripts/rest-inventory.marks.json` (key `METHOD /path`, value `[kind, why]`) gives its kind. A `tags` mark does the same for every operation with that tag; `blog` and `health` are `external`, routes outside the web's data layer. A mark's kind is `read`, `write`, `file-or-stream` or `external`.
2. An operation with no 2xx response is `unreviewed`.
3. A GET or HEAD whose 2xx response, other than 204, describes no body, a non-JSON body or an empty JSON schema is `file-or-stream`.
4. Any other GET or HEAD, and a POST whose path ends in `/preview`, is a read: `page-read` when a data file calls it, else `api-read`.
5. Any other POST, PUT, PATCH or DELETE is `write`. Any other method is `unreviewed`.

A POST that only reads and does not end in `/preview` is labelled `write` until someone adds a `routes` mark. A mark that names a route no longer in the document is listed under `unusedMarks` and fails nothing.

## Call sites

The scan parses each non-test `.ts` and `.tsx` file under `web/src/data` (not `__fixtures__`, `*.test.*` or `*.test-support.*`) and takes every string or template literal that starts with `/`. `${x}` reads as `{}`, a leading base such as `${API_BASE_URL}` is dropped, and everything from `?` on is ignored. The literal reaches an operation when its path equals the operation's with each `{name}` read as `{}`.

When the call passes an object with a string `method:`, only operations with that method are reached. With none, every operation at the path is reached, so a file that only reads can appear on a PUT row. A row's `files` says a data file names the route; it does not say which page loads that file.

`unresolved` lists the calls the scan cannot settle: a literal ending in a glued `${...}` (`/api-keys${path}`, which is also matched as the path without it), and a literal whose first segment is an API segment but whose path matches no operation. The routes behind them can be called without a `files` entry. It fails nothing.

## Drift

`--check` fails only when the committed file differs from a fresh run. A new route fails nothing by itself. Regenerating writes its row, `unreviewed` when no rule covers it.

`web/scripts/rest-inventory.test.mjs` runs the check on the repo and names `services/api/openapi.json`, so the pre-push hook selects it when that file changes (`web_readers` in `scripts/run_touched_tests.py`). `make contracts-openapi` fails a push that changes `services/api/` or `packages/` without regenerating the document (`contract_targets` in the same script). Both run only in the pre-push gate, so a `--no-verify` push skips them. A change to `web/src/data` alone selects no inventory check, so its `files` rows catch up the next time the document changes or the command runs.

No lint rule reads the inventory yet.
