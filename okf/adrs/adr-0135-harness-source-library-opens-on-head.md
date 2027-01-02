---
type: adr
title: "ADR-0135: Open GitHub harness originals on upstream HEAD"
description: "Resolve the upstream commit on demand and preserve exact-commit browsing."
tags: [adr, harnesses, github]
timestamp: "2027-01-02"
status: stable
sources:
  - "services/api/src/ge_api/routers/harnesses.py"
  - "services/api/src/ge_api/services/harness_sources.py"
  - "services/api/src/ge_api/services/harness_upstream.py"
  - "packages/ge-core/src/ge_core/harbor/source_identity.py"
related:
  - "okf/architectures/harness-library.md"
  - "okf/adrs/adr-0027-harness-catalog-through-zero.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2163"
---

# ADR-0135: Open GitHub harness originals on upstream HEAD

## Context

A GitHub browsing pin marks the revision reviewed for the catalog. As upstream
moves, users opening the source library need the current tree and a way to
return to an earlier commit.

## Decision

Resolve GitHub HEAD on each original-tree request without a `revision`, including
when `view=default` selects a browsable GitHub original. `refresh=true` is accepted
with the same revision selection. A named `revision` selects that exact commit
even when the request includes `refresh=true`. Upstream HTTP failures return the
existing retryable 502.

Reuse the [stored tree rules](../architectures/harness-library.md) for exact
commits. Storing a new HEAD tree evicts the repository's other unpinned rows
and preserves rows for catalog pins. A named commit can add a row when it
matches that harness's catalog pin.

Custom adapter run identities include `CustomAgentBinding.upstream_revision`.
That commit records the upstream basis of the shipped port and belongs in the
run source hash. The catalog pin identifies a browsable reviewed commit.

## Alternatives considered

- **Bump catalog pins on release.** A release snapshot starts aging as soon as
  the upstream default branch moves.
- **Schedule HEAD refreshes.** Periodically reading third-party refs is polling
  under [Code rule 10](../../CLAUDE.md#code). Resolve on a source request.
- **Fall back to the catalog pin when GitHub is unavailable.** An old tree in
  response to a request for current source would hide the upstream failure.

## Follow-ups

Link the reviewed commit from the source page using an explicit `revision`. Have
the CLI fetch the exact commit it checks out, including commits outside the refs
fetched by a clone. Use Git protocol v2 `ls-refs` to request HEAD without
downloading the full ref advertisement.
