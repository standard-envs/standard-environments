---
type: runbook
title: "Runbook: Aikido Findings"
description: "Fix an Aikido dependency finding the way #622, #884, #1124, #1165 and #1439 did: every locked copy, exact versions per major line, regenerated lockfiles, a floor test, a research note and an attestation."
resource: "cli/tests/test_aikido_dependency_floors.py"
tags:
  - runbook
  - security
  - dependencies
  - aikido
timestamp: "2026-12-18T19:53:56Z"
status: draft
sources:
  - "cli/tests/test_aikido_dependency_floors.py"
  - "scripts/check_dependency_policy.py"
  - "pyproject.toml"
  - "infra/litellm/pyproject.toml"
  - "web/pnpm-workspace.yaml"
  - "ramp-up/pnpm-workspace.yaml"
  - "landing/pnpm-workspace.yaml"
  - ".nvmrc"
related:
  - "okf/research/aikido-2026-10-05.md"
  - "okf/research/aikido-2026-10-20.md"
  - "okf/research/aikido-2026-10-23.md"
  - "okf/research/aikido-2026-10-25.md"
  - "okf/research/aikido-undici-2026-11-03.md"
  - "okf/research/aikido-grpcio-2026-12-06.md"
  - "okf/research/dependabot-2026-12-22.md"
  - "okf/runbooks/pre-push-reviews.md"
depends_on: []
implements: []
supersedes: []
---

# Runbook: Aikido Findings

Every Aikido dependency fix in this repository has followed the same steps, and this note writes them down.
They come from #622 (pyjwt), #884 (LiteLLM), #1124 (Next.js, sharp, tinypool and seroval), #1165 (certifi, Pillow, DOMPurify and Node.js) and #1439 (Undici), and from their notes under `okf/research/aikido-*.md`.
Human sessions and the alert-triage bot follow them alike.

## 1. Read the finding

- The Aikido email names the package and the severity, but no CVE and no version.
  The issue page on `app.aikido.dev` lists the advisories Aikido groups under the issue and the version it recommends.
  On the current Free plan the Aikido REST API refuses every read with HTTP 402, so the page is the source.
- Take the advisory detail from the maintainer's advisories, GitHub advisories or OSV, and read each advisory's affected ranges per major line.
  Always read the package's own repository advisories (`gh api --paginate 'repos/grpc/grpc/security-advisories?state=published'` for grpcio), because OSV and GitHub's global advisory API can both lack one: on 2026-12-08 neither had grpcio's GHSA-2xm2-c8xx-p9vh, which grpc/grpc lists.
  Aikido's recommended version names one line. The fix covers every affected line (#1439: 7.30.1 for 7.x and 8.12.2 for 8.x).
- The email text only points to the issue; the facts come from the issue page and the advisories.

## 2. Find every locked copy

Search every lockfile, not just the one the finding names:

| Ecosystem | Lockfiles |
| --- | --- |
| Python (uv) | `uv.lock`, `infra/litellm/uv.lock` |
| pnpm | `web/pnpm-lock.yaml`, `landing/pnpm-lock.yaml`, `ramp-up/pnpm-lock.yaml`, `motion/pnpm-lock.yaml` |
| Bun | `scripts/polling_guard/parser/bun.lock` |
| npm | `services/zero/package-lock.json` |

For each copy, record the lockfile, the locked version, its major line and the dependency path that pulls it in (#1439's note tables these).
Count nested copies too, such as a copy inside another package's own `node_modules`.
Then search the whole repository for the package name outside the lockfiles: images and scripts pin some packages directly (`images/verifier/Dockerfile` pins `pypdf` and `pillow` beside `uv.lock`, and `test_verifier_image_uses_the_document_parser_pin` keeps the two together), and every shipped copy moves.

## 3. Choose the fixed version for each major line

- The floor for each line is the lowest release with no affected release above it: above the last `fixed` event of every range on that line, not the first, so a range that opens again after a fix puts the floor past its later fix.
  Keep the major line the copy already uses.
  The pin may be a newer release on that line that the repository already locks: #1439's floor for 8.x is 8.12.2, but it pinned landing's 8.x copy to 8.12.3, the version web already locked.
  A floor set that way makes step 5's `version >= floor` hold every affected interval; a range with no later fix leaves the line without a fixed release (next bullet).
- When the copy's major line has no fixed release, move to the lowest fixed release on the next major and run the tests for the code that calls the package (oauthlib moved from 3.3.1 to 4.0.0 on 2026-10-05, and its note records the OAuth URI construction and token-response parsing checks run on 4.0.0).
- Read its publish date from the registry (`npm view <package> time`, or the PyPI release page).
  Dependencies rule 2 requires every new or updated package to be at least 7 days old when resolved; the Harbor fork's commit pin is outside this age rule, as recorded beside the pin in `packages/ge-core/pyproject.toml`.
- A security fix newer than 7 days does not wait for approval (principal, 2026-12-28) when three things hold: the project's own release pipeline published it (PyPI or npm provenance names its repository), Aikido has not flagged it, and the tests and image builds that use it pass. Record the advisories beside the exception:
  - uv: a cutoff under `[tool.uv.exclude-newer-package]` in `pyproject.toml` (and `infra/litellm/pyproject.toml` when it locks the package), with a comment naming the advisory and the date it was added.
    Both files keep `exclude-newer = "1 week"`.
  - pnpm: an exact `<package>@<version>` entry under `minimumReleaseAgeExclude` in that root's `pnpm-workspace.yaml`, with the same comment.
    Exclude every package the fixed release needs that is also younger than 7 days, not just the advisory's package (#1124 excluded `next`, `@next/env`, the `@next/swc-*` builds, `@next/eslint-plugin-next` and `eslint-config-next` at 16.4.1).
    `minimumReleaseAge` stays `10080`.
  - For Bun, keep `minimumReleaseAge = 604800` in `bunfig.toml` and document any exact
    `minimumReleaseAgeExcludes` entry with the same advisory and date.
  - npm (`services/zero`): nothing enforces the cooldown, so diff each changed npm lock and check the publish date of every package it adds or updates, not only the advisory's, and record them in the research note.
  - Node.js itself is pinned by version and digest, not resolved, so it needs no exception.
- When the finding is in Node.js, first raise `NODE_FLOOR` in the floor test to the fixed release, so the old runtime fails `test_nvmrc_is_at_the_node_floor`.
  Then move `.nvmrc` and every image and task pin with it (Dependencies rule 4); `test_every_node_pin_follows_nvmrc` fails when a pin differs from `.nvmrc`.
  Set `use-node-version` in `web/.npmrc`, and add the release's row to `images/web/node-releases.json` with the SHA256 of its `x64`, `arm64` and `x64-musl` tarballs from the release's `SHASUMS256.txt` on nodejs.org.
  `fetch_node.py` refuses a release with no row, so the web and Zero image builds fail without it; `test_every_node_pin_names_the_nvmrc_release_with_every_checksum` in `packages/ge-core/tests/test_build_hosted_image_script.py` checks the three agree.

## 4. Pin it

- A direct dependency gets an exact pin: `==` in `pyproject.toml`, an exact version in `package.json`.
  `scripts/check_dependency_policy.py` refuses anything looser.
- A transitive Python copy gets no pin: step 6 moves its lockfile entry to the chosen release, and the floor row from step 5 keeps it there.
  When the fix is newer than 7 days, its `[tool.uv.exclude-newer-package]` cutoff sits just after the chosen release, so the lock takes that release and nothing newer (#1165's certifi cutoff takes 2026.10.19, not 2026.10.23).
  An older cutoff already listed for the package blocks even a fix past 7 days, so it moves to just after the chosen release too (grpcio's 2026-08-30 quarantine cutoff moved for 1.83.2 on 2026-12-06).
- For a transitive Node copy, first check its parent: when a newer release of the parent accepts the fixed version, upgrade the parent (#1124 moved `solid-js` to 1.9.16, whose `~1.6.8` range takes the fixed seroval; 1.9.15 allowed only `~1.5.4`).
- An exact override in the root's `package.json` is for a parent that still pins the vulnerable release:
  - pnpm roots (`web`, `landing`, `ramp-up` and `motion`) keep overrides under `pnpm.overrides`.
  - The polling parser (Bun) and `services/zero` (npm) use top-level `overrides`.
- When one root locks the package on several major lines, write one override per major, keyed by its range (`"undici@^7": "7.30.1"`, `"undici@^8": "8.12.3"`), so an override never moves a copy to another major.
- The research note names the parent that pins the vulnerable release. An override stays after that parent moves, because a `pinned` floor row requires it (#1124's `sharp` override is the example).

## 5. Raise the floor test

Before touching the lockfiles, add or raise the package's rows in `cli/tests/test_aikido_dependency_floors.py`, so a later lockfile cannot bring the vulnerable release back:

- Python copies: a `(lockfile, package, floor)` row in `test_aikido_security_floor`.
- Node copies: a `(lockfile, package, floor, pinned)` row in `test_node_security_floor`; `pinned` says whether the manifest must carry a pin or override.
  `_node_manifest_pins` reads `dependencies`, `devDependencies` and both override sections; no tracked `package.json` declares `optionalDependencies`.
  It matches only the bare package key and reads the `package.json` beside the lock, so a package with major-scoped overrides (`pkg@^7`) gets no row here.
- A package locked on several major lines gets a floor per major, so an affected copy on one line cannot pass on another line's minimum. Add its floors to `MAJOR_FLOORS`, the majors each lock holds to `LOCK_MAJORS` and its overrides to `OVERRIDE_MAJORS`; `test_node_major_security_floor` and `test_node_major_scoped_overrides` read those tables, and `test_undici_floor_checks_nested_copies` covers nested copies.

Run the test now, against the old lockfiles, and keep the failure (Tests rule 2).
Run it as `uv run --frozen pytest cli/tests/test_aikido_dependency_floors.py`: after step 4 changes a pin, a plain `uv run` re-locks first, and the red run would read the new lock.

## 6. Regenerate the lockfiles

Regenerate each lockfile with its own package manager, never by hand: `uv lock`, `pnpm install --ignore-scripts` in each pnpm root, `bun install --ignore-scripts` in each Bun root, `npx --yes npm@11.21.1 install --ignore-scripts` in `services/zero`.
Zero's lock is written by npm 11 because npm 10 drops each Linux binding's `libc`, and the musl image's `npm ci` then installs the glibc binding as well (PR 1582); `test_npm_locks_keep_the_libc_of_each_linux_binding` fails on such a lock.
The frozen check still runs the image's npm, `npx --yes npm@10.9.9 ci --ignore-scripts`, which honours the lock's `libc` field; `packageManager` pins npm 11.19.1, the release Node 24.22.1 bundles, so Dependabot's lock rewrites use an npm that keeps it.
A transitive Python copy moves with `uv lock --upgrade-package '<package>==<version>'` (and `--project infra/litellm` for that lock); a bare `--upgrade-package <package>` takes the newest release the cutoff allows instead, so name the version and read the lock entry back.
Then check a frozen install of each changed root (`uv sync --locked`, `pnpm install --frozen-lockfile --ignore-scripts`, `bun install --frozen-lockfile --ignore-scripts`, `npm ci --ignore-scripts`) and read the installed versions back.
Lifecycle scripts stay off because a new release is publisher code nobody has reviewed; #1439's frozen installs ran with them disabled.
For the same reason, pass `--no-build` to every `uv lock`, so no build backend runs while resolving; it works on both projects because the `harbor` git dependencies' metadata comes from the lock.
`uv sync` cannot take `--no-build`, since `harbor` has no wheel, so pass it `--no-build-package` for every package the lock diff adds or updates, not only the fixed one; no registry package in either `uv.lock` is sdist-only today.
Run the floor test again; it passes against the new lockfiles.
Then run the build or tests of every app whose dependency or parent changed, whether or not its major moved: #1439 ran Zero's web tests, landing's Astro diagnostics and its build tests.
The pre-push hook's Node table (`NODE_PACKAGES` in `scripts/run_touched_tests.py`) covers `landing`, `services/zero` and `motion`, so `ramp-up` needs its checks run by hand.
These checks run in the session's own checkout, as #1439's did, with no sandbox: the 7-day cooldown and the disabled install and build hooks above guard against a compromised release.
A review on 2026-11-05 asked for a credential-free sandbox; it was declined under the principal's direction to default to the less strict design.

## 7. Write the research note

Add `okf/research/aikido-<package or date>-<date>.md` with:

- the Aikido issue id and link, and every advisory with its CVE and GHSA ids;
- each affected path with its version before and after;
- the publish dates against the 7-day rule, and any exception with its advisory;
- whether the runtime (`.nvmrc`, Dockerfiles) needs a change;
- the deployment boundary: a merged fix changes future installs and builds, not running containers or an existing landing deployment;
- what was verified, and what was not run.

Then record the stamps in the PR's own attestation file: one for the new note, and one for every note that `uv run ge-okf impact okf/ --policy okf/coverage-policy.json --base origin/main` names.
Re-read a named note against the change, or stamp it `--dependency-only` saying what was searched (#1439 stamped `main-vm.md`, `zero-display-sync.md` and `task-qa.md` that way):

```bash
uv run ge-okf attest okf/research/aikido-<...>.md --by "<agent>/<branch>" --method "<what was read and run, and what was not>"
```

## 8. Open the PR

- Work on a branch named for the issue (`fix/aikido-<issue id>`), in a worktree (Git rule 1).
- The branch changes more than Markdown, so its first push needs the headless review receipt (Git rule 6) and goes through the pre-push hook (Git rule 11).
- The PR body names the issue, the advisories, every lockfile changed and the floor rows added.
- The principal merges.

## After the merge

- An image rebuild, a deployment and an Aikido rescan each need their own evidence; the merge alone proves none of them.
- None of the five fixes marked the issue solved or ignored in Aikido.
