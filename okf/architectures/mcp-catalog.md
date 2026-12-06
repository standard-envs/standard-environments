---
type: architecture
title: "MCP server catalogue"
description: "The MCP servers extracted from benchmark images: their index rows, source archives in CAS, the read API and the admin push."
status: draft
tags: [mcp, catalog, harnesses, cas]
sources:
  - resource: "services/api/src/ge_api/services/mcp_catalog.py"
depends_on:
  - "okf/architectures/harness-library.md"
  - "okf/architectures/content-addressed-storage.md"
covers:
  - "services/api/src/ge_api/services/mcp_catalog.py"
  - "services/api/src/ge_api/routers/mcp_catalog.py"
  - "services/api/src/ge_api/db/tables/mcp_catalog.py"
  - "services/api/migrations/versions/20261205_mcp_catalog.py"
  - "services/api/tests/test_mcp_catalog.py"
  - "services/api/tests/test_mcp_catalog_api.py"
---

The catalogue lists the MCP servers extracted from benchmark images and bundles, one row each in `mcp_catalog_servers`, keyed by slug. A server's source is one gzip tar in shared CAS, packed and credential-scanned by the same `ge_core.harness_package` functions the [harness library](harness-library.md) uses (`pack`, `scan_source`), so a catalogue archive and a private harness version have one format. The row holds the index columns (`name`, `group_name`, `language`, `transport`, `upstream`, `version_or_pin`, `tool_count`, `needs_credentials`), what the source says about itself (`description`, `license`, `tool_names`), the current archive's `digest` and `size_bytes`, and `updated_at`. `mcp_catalog_versions` records every digest a server has held, keyed by slug and digest, so a file link that names an older revision still opens the bytes it named. Migration `3d4d76e7d34b` creates both tables empty, after `b5d7e328da7d`.

The slug is `<group>-<name>` lowercased, with each run of characters other than letters and digits made one `-` (`bundles/enterprise-bench-l1-l2-v2` and `foo_bar` give `bundles-enterprise-bench-l1-l2-v2-foo-bar`). Two groups ship servers named `calendar` and two ship `filesystem`; the group prefix keeps them apart, and a later server reusing a name cannot take an existing slug.

`ge-ingest mcp-catalog-sync [--root PATH]` reads `index.tsv` under the root, which defaults to `GE_API_MCP_CATALOG_INDEX_ROOT` (unset by default; neither given exits 2). The older `GE_API_MCP_CATALOG_ROOT` is a different setting: the reviewed MCP components image composition reads. A row whose `path` is relative resolves against the root. `SKIP_RULES` in `services/mcp_catalog.py` drops rows that are not catalogue servers: group `arco` (its world tools), group `bundles/mcp-repairbench` (the repair benchmark's deliberately broken copies), and any row whose notes match `not (an )?MCP\b`. On the 2026-12-05 extract that leaves 93 of 154 rows. Each kept server is collected with `local_files` (the CLI's collector, which skips `.gitignore`d files, dependency folders, live dotenv files and links) and stored in its own transaction. The command prints `stored=`, `unchanged=`, `refused=` and `failed=` counts.

A server the credential scan flags is refused: it is not stored, its slug and the scan's reason print as `refused <slug>: <reason>`, and the command still exits 0, because the scan is the rule working (`CredentialsFound`). Any other failure prints `failed <slug>: <reason>` to stderr and makes the command exit 1. On the 2026-12-05 extract the scan refuses four servers, so the catalogue lists 89: `enterpriseops-calendar`, `enterpriseops-drive` and `enterpriseops-teams` (credentials in their sample data) and `feedfeed-aws-mcp-server` (in its README). No allowlist exempts them.

`ingest_server` is the one write path, used by the sync and the push. It scans, packs and hashes the files, derives the description, and compares the result with the stored row. When the row already holds the same digest and metadata it writes nothing, so rerunning the sync over an unchanged extract stores nothing and moves no `updated_at`. Otherwise it writes the archive to CAS only when the server has never held that digest, upserts the row, records the version, and commits.

`describe` reads only the server's own files. Description and licence come from the shallowest manifest that declares them, skipping test folders and `node_modules`: `package.json` (`description`, string `license`), `pyproject.toml` (`[project]` `description` and `license`, string or `{text}`), then `METADATA`/`PKG-INFO` (`Summary`, `License-Expression` or `License`). With no manifest description, the shallowest README's first prose paragraph is used, skipping headings, badges, HTML, tables, lists and fences, with its whitespace joined. With no manifest licence, the first line of the shallowest `LICENSE`, `LICENCE` or `COPYING` is used. Tool names are the static registrations in `.py`, `.ts`, `.js` and `.mjs` files outside tests and `node_modules`: `@mcp.tool("name")` or `@server.tool()` above a function, `Tool(name="name")`, and `.tool("name")` or `.registerTool("name")`. A server that builds its tools dynamically lists none. On the 2026-12-05 extract this finds a description for 54 of 93 servers, a licence for 47 and tool names for 44 (30 of them match the index's `tool_count`).

Every route needs a signed-in caller (`CurrentUser`) and answers `Cache-Control: private, no-store`, like the harness pages. `GET /mcp-catalog` returns a bare list of `McpServerRead` ordered by slug, and `GET /mcp-catalog/{slug}` returns one; the response field is `group`, read from the `group_name` column. `GET /mcp-catalog/{slug}/tree` returns a `SourceTree` with `kind="mcp"`, `view="original"`, the slug as `repository`, the digest as `revision`, and the shallowest README as the only entrypoint. `GET /mcp-catalog/{slug}/file?path=&revision=&raw=` previews or downloads one file through the same `file_response` the private harness versions use; a `revision` other than the current digest must be in `mcp_catalog_versions`, else 404. `GET` and `HEAD /mcp-catalog/{slug}/archive` return the current archive. Tree, file and archive reads take the shared source admission slots in `routers/source_admission.py`, so they count against the same two archive slots per process as harness archive work.

`POST /mcp-catalog/servers` is admin only (`Admin`). It takes a gzip tar body and the index columns as query parameters: `name`, `group`, `language` and `transport` are required, and `upstream`, `version_or_pin`, `tool_count` and `needs_credentials` are optional. It receives the body through `uploaded_archive`, the harness upload's own admission (two uploads per process, one per principal, 32 MiB, a 60-second body deadline), unpacks it and calls `ingest_server`. A credential finding or an unsafe archive answers 422 with the reason, and a name and group with no letter or digit (an empty slug) answer 422. The web bridge streams it as an upload route (`UPLOAD_ROUTES` and `uploadBodyLimit` in `web/src/lib/api-transport.ts`, and the `web/src/proxy.ts` matcher), so an API key can push up to 32 MiB through the site.

No page shows the catalogue yet; the MCP page (STA-312 M3) and an automatic sync workflow and `se mcp push` (M2) build on this API.
