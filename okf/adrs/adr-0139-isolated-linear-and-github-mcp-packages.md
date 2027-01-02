---
type: adr
title: "ADR-0139: Keep isolated Linear and GitHub MCP packages as stdio adapters"
description: "Package small local adapters for shared isolated services, and document the services beside them."
tags: [adr, mcp, catalog, evals]
timestamp: "2027-01-02"
status: stable
sources:
  - "packages/mcp-servers/pome-linear/server.py"
  - "packages/mcp-servers/pome-linear/component.toml"
  - "packages/mcp-servers/pome-linear/backing-service/seed_reset.py"
related:
  - "okf/adrs/adr-0050-retire-draft-app-catalog-selector.md"
  - "okf/architectures/mcp-catalog.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1031"
  - "https://linear.app/standard-environments/issue/STA-2173"
---

# ADR-0139: Keep isolated Linear and GitHub MCP packages as stdio adapters

## Context

Evals need Linear and GitHub services that several agents share and that
cannot reach production. Pome Linear 0.3.3 serves MCP over HTTP only, and its
`list_issues` refuses a `project` input. Trace to Skill's picker takes stdio
servers only. The catalogue reads tool names from source code, and Pome
registers its tools at run time, so its own package lists none.

## Decision

Keep each package's source in `packages/mcp-servers/<name>/` and publish it with
`se mcp push`. This is input to the catalogue, not the selector
[ADR-0050](adr-0050-retire-draft-app-catalog-selector.md) retired.

Each package is a Python standard-library stdio adapter. One process serves one
identity and forwards to one shared local service. It:

- names every tool in its source and lists them with no settings and no network;
- takes the service URL and the identity's token from the environment, and names
  a missing setting without printing any value;
- refuses the production host, does not follow redirects and ignores proxy settings;
- returns the service's own results, and adds only what the service lacks.

Pin the service to an exact version and document its start, seed and reset
beside the adapter. Do not copy the service's source into the archive. Keep
tickets, paths, rosters, boards and real tokens out of the package.

The Pome Linear package is the first. The GitHub package follows the same rules.

## Consequences

The adapter's tool list is a copy, so a new Pome version needs a new comparison
with the service's own list. Filtering by project reads the board in pages
of 250 issues until it finds one match more than it returns, or the board ends.
The cursor it returns keeps that place, so the next call goes on from there.

The host check covers only the adapter and its seed helper. Each trial still
needs a network policy for its agents and services. npm marks Pome's package deprecated, so a later
version may not appear under that name.
