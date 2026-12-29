---
type: adr
title: "ADR-0118: Bun as the JavaScript package manager"
description: "Migrate the pnpm packages to Bun in stages, starting with the polling parser. Keep Node and Vitest."
resource: ".bun-version"
tags: [adr, dependencies, bun, tooling]
timestamp: "2026-12-29T00:00:00Z"
status: stable
sources:
  - ".bun-version"
  - "images/web/fetch_bun.py"
  - "scripts/polling_guard/parser/package.json"
  - "scripts/polling_guard/parser/bun.lock"
  - "scripts/polling_guard/parser/bunfig.toml"
  - "scripts/polling_guard/parser/setup.sh"
  - "scripts/polling_parser_install.py"
  - "scripts/check_dependency_policy.py"
  - ".github/workflows/ci.yml"
related:
  - "okf/runbooks/aikido-findings.md"
  - "okf/runbooks/pre-push-reviews.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-846"
  - "https://github.com/standard-envs/standard-environments/pull/3912"
---

# ADR-0118: Bun as the JavaScript package manager

## Decision

[STA-846](https://linear.app/standard-environments/issue/STA-846) calls for Bun
to replace pnpm for installation and script execution across the repository,
CI and development lanes. Keep the Node runtime and run Vitest through
`bun run test`. This record replaces the unmerged ADR-0037 draft from
[closed PR #3912](https://github.com/standard-envs/standard-environments/pull/3912).

Keep a separate text lock and configuration in each migrated package. Use
`.bun-version` as the shared Bun pin. Set `linker = "isolated"` and
`minimumReleaseAge = 604800` under `[install]` in each `bunfig.toml`.
That expresses the seven-day release policy in seconds. Keep dependency
install scripts disabled with `"trustedDependencies": []` and
`--ignore-scripts`. Use registry access during lock migration so Bun can
include package executable names. Compare versions, integrity hashes and
installed commands before switching a package.

## First package

Bun installs the [polling parser](../../scripts/polling_guard/parser/README.md).
Node still runs the worker. The [install receipt](../architectures/live-events.md)
lets the pre-push hook and pytest reuse the same installation. It checks
required direct manifests. Damage inside a package can escape detection
when its manifest remains intact.

## Remaining work

Migrate Motion, ramp-up and landing before web, then retire the mixed
package commands in [pre-push reviews](../runbooks/pre-push-reviews.md).
Keep pnpm available for the remaining roots during the transition.
If a package needs to revert, restore its previous lock, configuration and
installer together. Keep the shared Bun policy while any Bun package uses it.

STA-846 still requires a fresh install, build and test, same-machine
timings, passing CI and a release of the Bun-built web app. Its search
criterion allows pnpm references only in the changelog. The treatment of
historical and third-party records and the package manager for
`services/zero` remain open. Verify dependency alert coverage separately.
