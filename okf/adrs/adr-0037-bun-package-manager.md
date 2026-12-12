---
type: adr
title: "ADR-0037: Bun Replaces pnpm as the JavaScript Package Manager"
description: "Bun at one repository pin installs and runs the five pnpm roots, in grouped cutovers, while Node stays the runtime and Vitest the test runner."
resource: ".bun-version"
tags: [adr, dependencies, bun, pnpm, tooling]
timestamp: "2026-12-12"
status: stable
sources:
  - ".bun-version"
  - "images/web/fetch_bun.py"
  - "scripts/polling_guard/parser/bunfig.toml"
  - "scripts/polling_guard/parser/setup.sh"
  - "scripts/polling_parser_install.py"
  - "scripts/check_dependency_policy.py"
related:
  - "okf/runbooks/aikido-findings.md"
  - "okf/runbooks/pre-push-reviews.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-846"
---

# ADR-0037: Bun Replaces pnpm as the JavaScript Package Manager

## Status

Decided by the principal in [STA-846](https://linear.app/standard-environments/issue/STA-846)
(2026-12-12): Bun becomes the one package manager and script runner for the web app, CI, the
Makefile and the lanes, pnpm leaves the repository, and Vitest stays the test runner through
`bun run test`. The approach and phases below are the Performance team's proposal for carrying
it out; each part is in force only once the PR that makes it merges.

## Context

Five first-party roots install with pnpm 10.32.1: `web/`, `landing/`, `motion/`, `ramp-up/` and
`scripts/polling_guard/parser/`. Each is its own package with its own lock, overrides and
release-age exceptions, and `services/zero/` installs with npm. pnpm also chose Node for
`web/` and `motion/` (`use-node-version`), which Bun does not do.

## Approach (proposed)

- **One version authority.** The root `.bun-version` names the Bun release, and every consumer
  reads it: images through `images/web/fetch_bun.py` and its checksum rows, CI, and each root's
  setup. No root carries a `packageManager` pin for Bun.
- **Roots stay separate.** Each keeps its own `package.json`, a text `bun.lock` and a
  `bunfig.toml` with `linker = "isolated"`, `minimumReleaseAge = 1209600` (14 days, in seconds)
  and its existing exact exceptions under `minimumReleaseAgeExcludes`, plus
  `"trustedDependencies": []` so no dependency's install script runs. Installs are frozen.
- **Node stays the runtime.** `bun run` starts scripts and `#!/usr/bin/env node` bins with the
  first `node` on PATH, and with Bun itself when PATH has none, so a caller that runs a root's
  scripts puts `.nvmrc`'s Node first on PATH. The parser's setup checks that Node before it
  installs.
- **Script runner.** Scripts run as `bun run <script>`; `bunx` is not used, since it fetches a
  package that is not installed.

## Phases

1. Provision the pin (#3911, merged): `.bun-version`, the installer and the plugin-run image.
2. The polling parser (this ADR's PR): its root, setup, the receipt
   `node_modules/.bun-install-receipt.json` in the format lane readiness reads, the package
   policy for a Bun root, selectors and the CI tools job.
3. motion and ramp-up together.
4. web and landing together, with the Makefile, the CI web steps, the images and the gate; the
   choice for Zero is pending (below). pnpm stays installed until the last pnpm root moves.

In parallel, the lane image's readiness check for Bun tools (`rex-agent-teams` PR 24) merged on
2026-12-12; a fresh lane readies a Bun root once its lane image carries that check.

Rollback is per phase: reverting a phase's PR restores its roots' pnpm locks, settings and
setup, while the other phases stay as they are.

## Not decided here

Whether `services/zero/` moves to Bun, which records the "no pnpm left" search may keep, how
web deploys from a Bun build, and what dependency-graph coverage GitHub gives `bun.lock`.

## Consequences

- Every developer and machine that runs a root's setup needs Bun at `.bun-version` on PATH, as
  well as `.nvmrc`'s Node.
- GitHub's Dependabot table lists Bun text locks for version updates and marks security updates
  unsupported, and its dependency-graph table omits Bun; what this repository actually gets for
  a migrated root is unverified.
- The alert-triage plugin reads `pnpm-lock.yaml` and npm locks, not `bun.lock`, so it does not
  see a migrated root's locked versions.
- Bun's plain frozen install left a replaced package manifest in place, so the parser's setup adds
  `--force` when an installed direct package is missing or off its pin; with an intact cache the
  forced install restored the manifest (probed 2026-12-12). Setup checks direct package manifests,
  not individual payload files. After an in-place edit that also changed the hardlinked cache copy,
  offline and online forced installs both left the damaged version installed, and setup withholds
  the receipt.
