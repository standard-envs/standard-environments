---
type: research
title: "Aikido cross-spawn critical finding (STA-260), 2026-12-02"
description: "Transitive cross-spawn 7.0.6 copies across all six Node lockfiles moved to 7.1.2, advisories, 14-day release-age exception, and verification."
tags: [security, dependencies, aikido]
status: draft
sources:
  - id: ghsa-ghv9
    resource: "https://github.com/advisories/GHSA-ghv9-86vm-4v8m"
  - id: ghsa-w3gc
    resource: "https://github.com/moxystudio/node-cross-spawn/security/advisories/GHSA-w3gc-668g-rf8f"
  - id: release-7-1-2
    resource: "https://github.com/moxystudio/node-cross-spawn/releases/tag/v7.1.2"
  - id: npm-metadata
    resource: "https://registry.npmjs.org/cross-spawn"
  - id: motion-lock
    resource: "https://github.com/standard-envs/standard-environments/blob/21ddd3dce58bdcac4c8a9cff6aa734ce62253094/motion/pnpm-lock.yaml"
  - id: web-lock
    resource: "web/pnpm-lock.yaml"
  - id: ramp-up-lock
    resource: "https://github.com/standard-envs/standard-environments/blob/21ddd3dce58bdcac4c8a9cff6aa734ce62253094/ramp-up/pnpm-lock.yaml"
  - id: landing-lock
    resource: "landing/pnpm-lock.yaml"
  - id: zero-lock
    resource: "services/zero/package-lock.json"
  - id: parser-lock
    resource: "https://github.com/standard-envs/standard-environments/blob/21ddd3dce58bdcac4c8a9cff6aa734ce62253094/scripts/polling_guard/parser/pnpm-lock.yaml"
  - id: security-floors
    resource: "cli/tests/test_aikido_dependency_floors.py"
generated:
  by: "agy/sta-260-cross-spawn"
  at: "2026-12-02T14:25:00Z"
---

# Aikido cross-spawn critical finding (STA-260), 2026-12-02

All six Node lockfiles in the repository locked `cross-spawn@7.0.6`, flagged by Aikido (critical).
Moving every lockfile to `cross-spawn@7.1.2` clears the critical Windows batch-file command injection advisory and its two companion 7.x advisories, plus the `7.1.0` `%~dp0` regression.

## Advisories

| Advisory | Severity | Affected 7.x | First fixed | Summary |
| --- | --- | --- | --- | --- |
| `GHSA-ghv9-86vm-4v8m` / `CVE-2026-137199` | Critical (CVSS 9.2) | `>= 7.0.0, < 7.1.0` | `7.1.0` | Command injection on Windows when spawning batch files outside `node_modules/.bin`, trailing dots/spaces, and `%VAR%`/`!VAR!` expansion |
| `GHSA-m6qr-m48x-3xhh` / `CVE-2026-137198` | Medium | `< 7.1.0` | `7.1.0` | Argument injection via two or more backslashes before a double quote |
| `GHSA-w3gc-668g-rf8f` / `CVE-2026-137197` | High | `>= 7.0.0, < 7.1.1` | `7.1.1` | Command injection on Windows when command is not a plain program name or path (bypass of `7.1.0` detection) |

Release `7.1.2` fixes a `7.1.0` regression (`#203`/`#204`) where batch files resolved via `PATH` saw the current directory instead of their own directory in `%~dp0`.
Every advisory targets Windows (`cmd.exe` batch-file invocation) and `cross-spawn` appears here only under dev/CLI tooling (`eslint`, `execa`, `foreground-child`); no first-party application source imports `cross-spawn`.

## Affected lockfiles and paths

| Lockfile | Parents pinning `^7.0.3` / `^7.0.6` | Before | After |
| --- | --- | --- | --- |
| `motion/pnpm-lock.yaml` | `execa@5.1.1` (`^7.0.3`) | `7.0.6` | `7.1.2` |
| `web/pnpm-lock.yaml` | `eslint@9.39.5` (`^7.0.6`), `execa@5.1.1` (`^7.0.3`), `foreground-child@3.3.1` (`^7.0.6`) | `7.0.6` | `7.1.2` |
| `ramp-up/pnpm-lock.yaml` | `execa@8.0.1` (`^7.0.3`) | `7.0.6` | `7.1.2` |
| `landing/pnpm-lock.yaml` | `execa@5.1.1` (`^7.0.3`), `foreground-child@3.3.1` (`^7.0.6`) | `7.0.6` | `7.1.2` |
| `services/zero/package-lock.json` | `execa@5.1.1` (`^7.0.3`), `foreground-child@3.3.1` (`^7.0.6`) | `7.0.6` | `7.1.2` |
| `scripts/polling_guard/parser/pnpm-lock.yaml` | `eslint@9.39.5` (`^7.0.6`) | `7.0.6` | `7.1.2` |

Because every parent range already accepts `7.1.2`, no `package.json` override is required; `cross-spawn@7.1.2` resolves `which@^2.0.1`, `path-key@^3.1.0`, and `shebang-command@^2.0.0`, adding no new transitive packages.
Each lockfile diff updates only `cross-spawn` from `7.0.6` to `7.1.2`.

## Release-age exception (Dependencies rule 2)

| Version | npm publish timestamp | Age on 2026-12-02 |
| --- | --- | --- |
| `7.1.0` | `2026-11-28T18:48:48.179Z` | ~3.5 days |
| `7.1.1` | `2026-11-28T23:09:49.985Z` | ~3.3 days |
| `7.1.2` | `2026-11-29T03:57:00.653Z` | ~3.1 days |

All three releases are under the 14-day cooldown (14-day mark for `7.1.2` is `2026-12-13T03:57:00Z`).
Dave requested this Aikido fix on 2026-12-02 (his approval for the Dependencies rule 2 exception).
Each of the five pnpm `pnpm-workspace.yaml` files keeps `minimumReleaseAge: 20160` and excludes `cross-spawn@7.1.2` under `minimumReleaseAgeExclude` with a comment naming `STA-260`, the three GHSA ids, and Dave's approval.
In `services/zero/package-lock.json`, only `node_modules/cross-spawn` (`7.0.6` -> `7.1.2`) changed; no other package was added or updated.

## Runtime and deployment boundary

`.nvmrc` (`24.22.1`) and Dockerfiles need no change.
Merging this PR updates future image builds and package installs only; it does not change running containers or existing `landing` and `ramp-up` deployments, and an image rebuild, deploy, and Aikido rescan each require separate verification.

## Verification

- Added six `cross-spawn` `7.1.2` (`pinned=False`) rows to `test_node_security_floor` in `cli/tests/test_aikido_dependency_floors.py`; confirmed all six fail (`['7.0.6']`, 6 failed, 71 passed in 6.43s) before regenerating lockfiles.
- Regenerated the five pnpm lockfiles (`pnpm update cross-spawn --ignore-scripts`; `web` via temporary override + `pnpm install --ignore-scripts` then removed override so `rolldown`/`postcss` stayed untouched) and `services/zero/package-lock.json` (`npx --yes npm@11.21.1 update cross-spawn --ignore-scripts`).
- Frozen installs with `--ignore-scripts` under Node `24.22.1` passed across all six roots and read back `cross-spawn` `7.1.2` (`services/zero` via `npx --yes npm@10.9.9 ci --ignore-scripts`).
- `uv run --frozen pytest cli/tests/test_aikido_dependency_floors.py cli/tests/test_dependency_policy.py -q`: 110 passed in 19.67s; `uv run --frozen python scripts/check_dependency_policy.py`: passed.
- Consumer checks under Node `24.22.1`: `motion` (`tsc --noEmit` + 4 tests passed), `landing` (`astro check` 0 errors/0 warnings, 14 existing hints; 512 tests passed), `web` (`tsc --noEmit` + `eslint` 0 errors/2 existing warnings), `ramp-up` (`next build`, 14 static pages), `scripts/polling_guard/parser` (`setup.sh` + `cli/tests/test_polling_policy.py` 26 passed), `services/zero` (`tsc --noEmit` + 36 non-database unit tests passed).
- Not run: full `web` Vitest suite, `services/zero` database-backed tests (barred by Tests rule 5 / principal rule), container image builds, deployments, and Aikido rescan.
