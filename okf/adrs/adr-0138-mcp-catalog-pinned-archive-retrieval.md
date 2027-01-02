---
type: adr
title: "ADR-0138: Pin MCP catalogue archive pulls to a digest"
description: "Archive reads accept a held revision, and se mcp pull checks the bytes before writing."
tags: [adr, mcp, catalog, cas]
timestamp: "2027-01-02"
status: stable
sources:
  - "services/api/src/ge_api/routers/mcp_catalog.py"
  - "cli/src/ge_cli/_mcp.py"
  - "packages/ge-cli-core/src/ge_cli_core/harness_package.py"
related:
  - "okf/architectures/mcp-catalog.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2172"
  - "https://linear.app/standard-environments/issue/STA-1031"
---

# ADR-0138: Pin MCP catalogue archive pulls to a digest

## Context

The [catalogue](../architectures/mcp-catalog.md) keeps every digest a server
has held, but its archive routes served only the current one, and
`se mcp pull` wrote any valid archive that arrived. A task that depends on one server build
could neither fetch it again after a later push nor tell that it had changed.

## Decision

`GET` and `HEAD /mcp-catalog/{slug}/archive` take an optional `revision`
digest and resolve it against the server's held versions, as the file route
does. Without it they serve the current archive, so existing links keep working.

`se mcp pull` always names a digest: the caller's `--digest`, else the one in
the server's metadata. It hashes the received archive and writes the
destination only on a match.

## Consequences

A default pull makes two requests, and a push between them does not change
what arrives. A CLI that names a digest against an API without `revision`
receives the current archive, and refuses it when the digest differs. The
catalogue still lists no revisions: a caller keeps the digest that
`se mcp push` printed.
