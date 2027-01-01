---
type: adr
title: "ADR-0030: CLI PyPI Packaging, Starting from a Light Import Boundary"
description: "se depends on ge-cli-core without Harbor or GCP. The two distributions build together and publish to TestPyPI and then to PyPI through Trusted Publishing when a merge to main changes either package or a CLI release tag is pushed."
resource: "cli/src/ge_cli/main.py"
tags:
  - adr
  - cli
  - packaging
timestamp: "2026-12-11"
status: stable
sources:
  - "cli/src/ge_cli/main.py"
  - "cli/src/ge_cli/_registry.py"
  - "cli/src/ge_cli/_push.py"
  - "cli/src/ge_cli/_gateway_trace.py"
  - "packages/ge-cli-core/src/ge_cli_core/task_layout.py"
  - "packages/ge-cli-core/src/ge_cli_core/gate.py"
  - "packages/ge-cli-core/src/ge_cli_core/task_path.py"
  - "packages/ge-core/src/ge_core/bundle.py"
  - "packages/ge-cli-core/src/ge_cli_core/repo_manifest.py"
  - "packages/ge-cli-core/src/ge_cli_core/harness_package.py"
  - "packages/ge-cli-core/src/ge_cli_core/human_review.py"
  - "packages/ge-cli-core/src/ge_cli_core/harbor/publishable_files.py"
  - "packages/ge-cli-core/src/ge_cli_core/harbor/pin.py"
  - "services/api/src/ge_api/services/bundles.py"
  - "cli/pyproject.toml"
  - "cli/hatch_build.py"
  - "packages/ge-cli-core/pyproject.toml"
  - "packages/ge-cli-core/hatch_build.py"
  - "landing/src/pages/docs/cli.astro"
  - "landing/tests/landing-build.test.mjs"
  - "packages/ge-core/src/ge_core/harbor/source_identity.py"
  - "packages/ge-cli-core/src/ge_cli_core/scrubber.py"
  - "packages/ge-cli-core/src/ge_cli_core/secret_scan.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/model_providers.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/job_env.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/credential.py"
  - "packages/ge-cli-core/src/ge_cli_core/gateway_protocol.py"
  - "packages/ge-core/src/ge_core/harbor/langgraph_project.py"
  - "packages/ge-cli-core/src/ge_cli_core/harbor/supervisor.py"
  - "packages/ge-cli-core/src/ge_cli_core/native_projection_registry.py"
  - "packages/ge-cli-core/src/ge_cli_core/live_models.py"
  - "packages/ge-cli-core/src/ge_cli_core/claude_code_projection.py"
  - "packages/ge-cli-core/src/ge_cli_core/codex_exec_projection.py"
  - "packages/ge-cli-core/src/ge_cli_core/codex_projection.py"
  - "packages/ge-cli-core/src/ge_cli_core/goose_projection.py"
  - "packages/ge-cli-core/src/ge_cli_core/grok_build_projection.py"
  - "packages/ge-cli-core/src/ge_cli_core/harness_shapes.py"
  - "packages/ge-cli-core/src/ge_cli_core/universal_projection.py"
  - "packages/ge-core/src/ge_core/harbor_process.py"
  - "cli/src/ge_cli/_harbor.py"
  - ".github/workflows/pypi-publish.yml"
  - "images/batch-runner/build-backends/hatchling.txt"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/runbooks/cli-pypi-release.md"
links:
  - "https://linear.app/standard-environments/issue/STA-296"
  - "https://linear.app/standard-environments/issue/STA-769"
  - "https://linear.app/standard-environments/issue/STA-778"
  - "https://linear.app/standard-environments/issue/STA-786"
  - "https://linear.app/standard-environments/issue/STA-793"
  - "https://linear.app/standard-environments/issue/STA-787"
  - "https://linear.app/standard-environments/issue/STA-788"
  - "https://linear.app/standard-environments/issue/STA-784"
  - "https://linear.app/standard-environments/issue/STA-785"
  - "https://linear.app/standard-environments/issue/STA-802"
  - "https://linear.app/standard-environments/issue/STA-804"
  - "https://linear.app/standard-environments/issue/STA-789"
  - "https://linear.app/standard-environments/issue/STA-790"
  - "https://linear.app/standard-environments/issue/STA-854"
  - "https://linear.app/standard-environments/issue/STA-855"
  - "https://linear.app/standard-environments/issue/STA-1488"
---

# ADR-0030: CLI PyPI Packaging, Starting from a Light Import Boundary

## Release update, 2026-12-15

The PyPI distributions are `standardenvs` and `standardenvs-core`. The first
installs `se` and its `ge` alias. PyPI already lists unrelated projects under
`se` and `se-cli`. The original decision below uses the workspace names
`ge-cli` and `ge-cli-core`. The Python imports remain `ge_cli` and `ge_cli_core`.

Both installed commands now enter `ge_cli._entry:main`. It starts the detached
uploader for `workflow hook`, with or without a CLI name (and optional `--wait`),
before importing the full CLI; other commands load the existing `ge_cli.main` app.

PyPI rejected two pending projects with identical publisher settings.
Each package now uses its own environment on each index and uploads only
its directory from the shared artifact. Both TestPyPI jobs must finish
before PyPI gets the files. The [release runbook](../runbooks/cli-pypi-release.md)
lists the four environments for
[STA-790](https://linear.app/standard-environments/issue/STA-790).

On 2026-12-22 both distributions were set to version 0.2.0 in source, and `cli/pyproject.toml`
pins `standardenvs-core==0.2.0`. The public and in-app install commands named 0.2.0 from 2026-12-23, once it was on PyPI
and the smoke check had passed.
On 2026-12-23 both distributions were set to 0.2.1 in source, `cli/pyproject.toml` pins `standardenvs-core==0.2.1`,
and the public and in-app install commands name 0.2.1 now that it is on PyPI and the smoke check has passed.
On 2026-12-23 both distributions were set to 0.2.2 in source, `cli/pyproject.toml` pins `standardenvs-core==0.2.2`,
and the install commands stay on 0.2.1 until 0.2.2 is on PyPI and the smoke check passes.
`cli/pyproject.toml` also pins `websockets==15.0.1` for the sandbox SSH relay (`se sandbox ssh-connect`).
On 2026-12-24 both distributions were set to 0.2.3 in source, and `cli/pyproject.toml` pins `standardenvs-core==0.2.3`.
The same day 0.2.3 followed 0.2.1 on PyPI (0.2.2, tagged `cli-v0.2.2`, reached TestPyPI only). Its four files match
the ones release run 51559372775 built, the smoke check passed, and the public and in-app install commands name 0.2.3.
On 2026-12-24 both distributions were set to 0.2.4 in source, for `se workflow connect` by name and Grok's model and tokens.
On 2026-12-25 0.2.4 followed 0.2.3 on PyPI. Its four files match the ones release run 51797470808 built, the smoke check
passed in a lane container, and the public and in-app install commands name 0.2.4.
The same day both distributions were set to 0.2.5 in source, for the run-ended event that `se workflow done` sends
([ADR-0093](adr-0093-workflow-run-ended-event.md)): 0.2.4 was built from a commit before it.
On 2026-12-26 UTC 0.2.5 followed 0.2.4 on PyPI, from run 51889249451 of `cli-v0.2.5`, and the smoke check passed from a folder outside the repo.
From 0.2.6 the number is chosen when a merge publishes (STA-1488, below), so this list ends here and PyPI is the record.

## Status

The import boundary was agreed on
[STA-296](https://linear.app/standard-environments/issue/STA-296) (the 2026-12-04 plan) and built
in [STA-778](https://linear.app/standard-environments/issue/STA-778). The first `ge-cli-core`
slice is built in [STA-786](https://linear.app/standard-environments/issue/STA-786), the second
in [STA-793](https://linear.app/standard-environments/issue/STA-793), and the third in
[STA-787](https://linear.app/standard-environments/issue/STA-787). The provider registry
moved in [STA-788](https://linear.app/standard-environments/issue/STA-788), and the CLI's cutover
to `ge-cli-core` alone is [STA-802](https://linear.app/standard-environments/issue/STA-802). These moves
implement D1. [STA-784](https://linear.app/standard-environments/issue/STA-784)
adds `se trace` as a base group under that boundary. STA-789 prepares the distribution metadata
and STA-790 adds the publishing workflow. STA-855 provides the public documentation URL
from QA finding F1. Publisher setup and the first release are tracked on STA-296.

## Context

`se` is meant to install from PyPI. Before this change, `se --help` imported Harbor, Google
Cloud, gRPC, `pydantic_settings` and `ge_okf` before it printed anything, and a fresh install
without the monorepo failed on the first of them. There were four ways in:

- `ge_cli._push` read five constants and `is_skill_folder` from `ge_core.bundle`, which imports
  Harbor through `ge_core.harbor.image_sources`;
- `ge_core.repo_manifest` read `REQUIRED_TASK_FILES` from the same module;
- `main.py` imported the gateway smoke, `Settings` and the harness registry for `se registry`;
- `main.py` imported `ge_okf.cli` for `se okf`.

A warm `se --help` took 1.02 to 1.09 s on the lane VM (STA-769).

## Decision

- **Bundle constants.** `MAX_BUNDLE_DECOMPRESSED_BYTES`, `REQUIRED_TASK_FILES`,
  `SKILL_FILE`, `MAX_SKILL_OVERLAY_BYTES` and `is_skill_folder` live in `ge_cli_core.task_layout`.
  It imports only the standard library. `ge_core.bundle` re-exports them as `X as X`, so its
  importers are unchanged. `_push` and `repo_manifest` import them from `task_layout`.
- **Registry commands.** `se registry refresh-harnesses` and `smoke-gateway` live in
  `ge_cli/_registry.py`. That module imports `Settings`, `refresh_harness_registry` and
  `run_gateway_smoke` inside the command bodies, so loading it takes about 7 ms.
- **Groups beyond the base CLI.** They are rows of one table, `_EXTRA_GROUPS` in
  `ge_cli/main.py`: name, module, attribute, required package and help.
  - `registry` requires `ge_cloud_run_identity`.
  - `okf` requires `ge_okf`.
  - `main.py` adds a group only when `importlib.util.find_spec` finds its package. `find_spec`
    locates the package without importing it.
  - A monorepo checkout lists both, after `models`.
  - An install with neither package lists neither group. Since STA-802 that is every install
    of the `ge-cli` wheel outside the monorepo, because it no longer requires `ge-core`.
  - The next such group is a new row, not another special case.
- **The test that holds the boundary.** `cli/tests/test_import_boundary.py` runs `se --help` in
  a fresh interpreter that marks those packages and `ge_core` unimportable, as they are where `se`
  is installed alone. It imports every `ge_cli` module but `_registry` and `_gateway_smoke`, and
  checks that help still runs, that none of them loads, and that neither group is listed.
- **Download errors (STA-958).** The standalone task, harness and MCP archive clients share
  HTTP 402 handling inside `ge_cli`. They direct the caller to an organization owner to add credit.
- **`ge-cli-core`, first slice (STA-786).** A workspace package, `packages/ge-cli-core`, for
  Python 3.12 and up, with no dependency beyond the standard library.
  - It holds `credential_channel`, `task_layout`, `trace_layout`, `harbor/scoring` and
    `harbor/pin`, moved by `git mv`. The old `ge_core` paths are gone and every importer imports
    from `ge_cli_core`. `ge_core.harbor` still re-exports `main_score`.
  - `ge-core` depends on it, and `ge-cli` depends on it instead of `ge-core` (STA-802).
  - `pin.py` still reads the Harbor pin from `ge-core`'s installed metadata.
  - `packages/ge-cli-core/tests/test_boundary.py` imports every module in a fresh interpreter
    with `ge_core`, `harbor`, `google` and `ge_api` unimportable. It fails on any module outside
    the standard library and the package's declared dependencies, and on a module added or lost
    from its list.
  - A custom agent's source closure keeps package-relative paths. `source_identity` reads each
    under `ge_core` first, then `ge_cli_core`, so a moved file keeps its path in the hash.
  - `source_identity.package_roots()` names those two roots, and every reader of our files by path
    takes them from it: the source hash, the adapter source viewer, and the Harbor plugin root,
    which links both packages into Harbor's isolated interpreter.
  - The verifier image copies and installs `packages/ge-cli-core` with `ge-core`, `--no-deps`.
    The Temporal sandbox passes `ge_cli_core` through, as it does `ge_core`. Images built from
    `uv export` get it as a `ge-core` dependency.
- **`ge-cli-core`, seat scores (STA-1952).** `harbor/seat_scores` holds the rule for the seat scores a team
  grader declares ([ADR-0111](adr-0111-team-agent-analytics.md)), so the CLI and the platform share it. `se run` and
  the local gate load a reward file through `read_reward` in `ge_cli/_harbor.py`, which returns the team's rewards alone.
- **`ge-cli-core`, second slice (STA-793).** Two leaves, with five modules that need them.
  - `ge_cli_core.task_path` holds `TaskPath` and `FileTooLarge`, the error `safe_read` raises
    for a file over its cap, and `ge_core.task_tree` re-exports both.
    `task_tree` stays in `ge-core`, because `ManifestPath` uses Python 3.13's `PurePath.full_match`.
  - `ge_cli_core.gate` holds the gate vocabulary, moved unchanged from `ge_core.models.task`:
    `GateRung`, `GateCredentialPolicy`, `RUNG_TARGETS`, `GateError`, `GateOutcome`,
    `GATE_OUTCOME_PRECEDENCE`, `gate_exceptions_clear`, `gate_passed` and `gate_outcome`.
    `models.task` re-exports each as `X as X`, and `ValidityGateResult` stays there.
  - `harbor/safe_read`, `reward_errors`, `task_instruction`, `scaffold` and `errors` moved by
    `git mv` to `ge_cli_core.harbor`. Every importer now imports from `ge_cli_core`.
  - `test_boundary.py` lists all 13 modules. The OpenAPI schema and every custom-agent source
    hash are unchanged, because no hashed closure path moved.
- **`ge-cli-core`, third slice (STA-787).** The credential scrubber and secret scan.
  - `bounded_tar`, `linear_shapes`, `scrubber`, `scrub_cuts`, `file_scrub` and `secret_scan`, with
    `sensitive-key-policy.json` and `secret-filename-policy.json`, moved by `git mv` to the package
    root. The modules read both policies from `files("ge_cli_core")`, and every importer imports
    from `ge_cli_core`.
  - The web app's `credential-patterns.mjs`, the web image and the verifier image's self-check
    read the policies at their new path.
  - `langgraph_project.stage_project` copies `linear_shapes.py` and the key policy into the
    staged graph's `ge_cli_core/` folder, and the alert-triage graph imports them from there.
  - The boundary test reads both policies from `ge_cli_core`'s own files.
- **`ge-cli-core`, provider registry (STA-788).** The model provider registry, job
  environment, model names, upstream routes, and Antigravity aliases move by `git mv`.
  Credential provider and kind enums, credential environment name sets, and wire
  protocol values live in shared leaves. The platform re-exports those same objects
  at their existing credential and gateway route paths. The API schema carries the
  shared enum descriptions. The shared credential kinds include `api_proxy`
  (STA-852). The CLI registry includes it in `cli_kinds`. Only `api_key`
  belongs to `GATEWAY_KINDS`. The boundary test imports
  the registry without Harbor or the platform. This slice declares the
  pinned Pydantic dependency for the remaining shared models.
- **Live gateway tracing.** `se trace` is a base group, registered in `main.py` on every
  install. Each command imports `ge_cli._gateway_trace` in its body. That module imports
  `httpx` and `ge_cli._push` only, so `se --help` still loads neither Harbor nor GCP.
  [STA-785](https://linear.app/standard-environments/issue/STA-785) adds `se trace env`,
  `exec` and `trial` to that module. `env` and `exec` read the caller's saved key from
  `GET /settings/credentials` and keep the platform's `<your SE key>` placeholder, or the
  stored key in the child's environment only. `trial` follows `GET /trials/{id}/stream`
  and resumes with `Last-Event-ID`. They copy three values the module cannot import: the
  reasoning levels, the model-segment pattern and the key placeholder. A test pins each
  to its owner (`ge-core`, the gateway runtime and the API), so a change there fails it.
- **Native cursor model (STA-2039).** `ge_cli_core.live_models.LiveTailCursor` defaults
  the local log generation to zero and omits zero from serialized cursors. See the
  [worker loop](../runbooks/worker-loop.md#implemented-path-source-checked-2026-09-25).
- **`ge-cli-core`, CLI cutover (STA-802).** `human_review`, `harness_package` and `repo_manifest`
  moved by `git mv` to the package root, and every importer imports from `ge_cli_core`.
  - `ge-cli-core` declares `packaging==26.4`, `pathspec==1.1.1`, `pydantic==2.14.4` and
    `regex==2026.12.19`, the versions `uv.lock` holds. `regex` is for the forced cut in
    `scrub_cuts`, which `se traces push` reaches on a line over 16 MiB with no newline.
  - `ge-cli` declares `typer`, `httpx==0.29.0` and `ge-cli-core`, and no longer `ge-core`. The two
    wheels install with no `ge-core` and no Harbor.
  - `_push.client()` reads `[::1]`, `[::1]:8000` and `::1/128` in `NO_PROXY`, which
    `httpx==0.29.0` cannot parse, by rewriting that version's private proxy patterns. A range
    still matches only its first address. A new httpx pin needs `test_client_reads_ipv6_no_proxy`.
  - `ge_cli_core.harbor.publishable_files.collect_publishable_files` selects files as the pinned
    Harbor's (`1bf9a50b`) `Packager.collect_files` does, without importing Harbor:
    - `task.toml`, `instruction.md`, `README.md` and `trajectory.json` at the root;
    - then `environment/`, `tests/`, `solution/` and `steps/`, applying inherited `.harborignore`
      rules in the test and solution folders (to a link's in-task target too);
    - keeping a link as an entry and never descending through it;
    - then filtering by `.gitignore` or Harbor's default ignores, sorted by path.
    Ordinary `se push` uses it and adds `.gitignore`. For a committed launcher
    collection (ADR-0073), Git supplies the files and `ge_cli_core.repo_manifest`
    maps them into the archive without a Harbor dependency. `packages/ge-cli-core/tests/test_publishable_files.py`
    compares it with Harbor's own selector on every kind of entry. The API takes the root
    files and the `.harborignore` rules from the same module to hash a stored version as its owner's
    folder ([ADR-0076](adr-0076-private-job-history.md), STA-1589).
  - The API's digest collector, `bundles.collect_hashed_files`, is left as it is. It already
    differs from Harbor's selector in four ways:
    - it skips a root `trajectory.json`;
    - it reads no `.harborignore`;
    - it keeps a link only when it resolves to a file, leaving out a broken link and a linked
      folder, which Harbor keeps as entries;
    - it takes a root file only when it is a regular file.
    Moving it to the shared selector would change the stored digest of every task with one of
    those entries, so it stays as the record of digest identity.
  - Without `ge-core` metadata, `harbor_pin()` raises `PinNotDeclared`, a `PinUnreadable`.
    `se doctor` then reports both the `harbor` on PATH and the Harbor in `se`'s own Python
    environment against `HARBOR_PINNED_VERSION`, the release the scaffold stamp assumes, and
    always fails its Harbor check. The fork prints upstream's version, so only the declared
    fork commit, which a checkout still checks, can tell them apart.
  - `se task init` without Harbor in its own Python environment says to install that release.
- **`ge-cli-core`, gate supervisor (STA-804).** The credential-pipe supervisor moved to
  `ge_cli_core.harbor.supervisor`, because `ge_core.harbor_process` imported PyYAML and
  four `ge_core` modules (one lazily) that a standalone install lacks.
  - The moved part parses the argv, injects the role channels, serves the config pipe link,
    forwards signals, kills the process group and writes the exit receipt. It imports the
    stdlib and `ge_cli_core` only.
  - Its `main(platform)` takes the worker's hooks as a `Platform`. `ge_core.harbor_process`
    passes its `_Worker`, which adds the YAML job files, the durable launch record and the
    Harbor-checks tail. The worker still launches `python -m ge_core.harbor_process`, with the
    same flags and files.
  - With no platform the job is JSON in and out. Harbor picks its config parser by the file
    suffix, so `se` names its link `.runtime-job.json`. `ge-cli-core` gains no dependency.
  - Copying a trimmed supervisor into `ge-cli-core` was not chosen, because that would keep
    two copies of the signal and kill loop. Exiting with a message when `ge-core` is absent
    was not chosen either, because standalone `--judge` would still not work.
- **Distribution preparation (STA-789).** Both packages declare Apache-2.0 using an SPDX
  expression, include the license, readme, and `hatch_build.py` in their source distributions,
  and omit tests and examples. Because Hatchling 1.33.0's `SdistBuilder` unconditionally
  force-includes `.gitignore` located up to `.git`, each package registers a custom sdist hook
  (`hatch_build.py`) to drop `.gitignore` entries from `build_data["force_include"]` while
  keeping the unpacked sdist rebuildable. `ge-cli` pins the matching `ge-cli-core` release and
  its third-party dependencies.
  D3 selects Apache-2.0. D5 uses metadata invariant tests and the publishing action's
  built-in metadata validation. D2 keeps Harbor separate from the base installation.
  The optional extra is deferred until upstream Harbor 0.28.0 reaches the dependency age
  floor on 2026-12-17.
- **Public package links (STA-855).** Both distributions point Documentation at
  `https://standardenvs.com/docs/cli`, served as a static landing page without a sign-in,
  and Support at the public contact page. The CLI reference links to the public setup guide
  at `https://dev.standardenvs.com/docs/quickstart`. The public and in-app guides give versioned
  install commands after the first verified PyPI release, 0.1.0. The release runbook
  covers how to update both guides. The landing build test checks the public
  install commands and the link from `llms.txt`. Both manifests publish Repository at
  `https://github.com/standard-envs/standard-environments` and Issues at
  `https://github.com/standard-envs/standard-environments/issues`, added once
  the repository became public. D4 removes internal references from the
  published distributions before the first release. STA-855 cleans up the package
  manifests, and STA-854 tracks the source and README scrub.
- **Trusted Publishing (STA-790).** A `cli-v<version>` tag must match both
  package versions. The workflow uses `uv build --no-sources` to build both
  packages once with a fresh uv cache. Both builds require hashes for Hatchling
  and its build dependencies from `images/batch-runner/build-backends/hatchling.txt`.
  GitHub serializes runs by event, so manual builds queue separately
  from tag and `main` pushes. TestPyPI receives the artifact first.
  The original workflow used a single `pypi` approval. Since 2026-12-15,
  `pypi` publishes `standardenvs-core` and `pypi-cli` publishes `standardenvs`.
  Core publishes first, then the CLI once its dependency is available.
  Manual dispatch builds only.
  Since 2026-12-24 neither production environment has a required reviewer, so
  releases no longer wait for a person: a `cli-v*` tag publishes all the way to PyPI.
  The live check moved before the release and runs on a manual dispatch's wheels,
  because PyPI never lets a published version be replaced. A bad release that gets
  past it needs a new version. Repository admins alone can create the tags. The
  [release runbook](../runbooks/cli-pypi-release.md) covers environment setup,
  registration and the check.
- **A merge that changes either package publishes the next version
  ([STA-1488](https://linear.app/standard-environments/issue/STA-1488), agreed 2026-12-28).**
  It replaces the rule of 2026-12-25, under which only a merge that raised the version published:
  0.2.5 stayed the newest for three days while 19 merges changed the packages.
  A push to `main` that touches a file either package is built from starts the run: `src/`,
  `pyproject.toml`, `README.md`, `LICENSE` or `hatch_build.py`. The run
  takes the newest version among both packages on PyPI and TestPyPI and the `cli-v*` tags, and
  publishes the patch after it. A version declared on `main` that is newer than all of those is
  published as it is, which is how a minor or major version is made.
  The run writes the version into its own checkout: both manifests and the CLI's pin on core. `main`
  keeps the version it declares, so a build from a checkout shows an older number than PyPI.
  An index that cannot be read fails the run, and so does a built `se` that cannot start: the run
  installs both wheels and runs `se --help` before any upload. It checks nothing else, so the
  packages' own tests are the PR's. A tag's run still publishes only the version its
  commit declares. The install commands on the site, in the guides and in the README name no version.
  The four environments allow `main` beside `cli-v*`, so whoever may merge to `main` can publish.
  Three other designs were left out:
  - *The merge makes the tag, and the tag publishes.* A tag pushed with the workflow's own
    token starts no run, and only repository admins may create `cli-v*` tags. The tag stays
    the way to publish by hand.
  - *The run commits the new version to `main`.* Each publish would add a commit that `main`'s own
    image build and hourly release then pick up, and the number is already on PyPI.
  - *Publish after a deploy.* It would hold a command back until the API it calls is live. A deploy
    also runs for changes that touch neither package, so each would need its own check for one.
    A new command can therefore reach PyPI up to an hour before the API it calls.

## Step projectors, STA-1137

The `se` uploader turns Claude Code logs into steps on the user's machine,
so the step projectors, their harness shape rows and the live step models are `ge_cli_core`
modules, and `ge_core` imports them from there. `ge_core.live_trajectory` imports `fcntl`,
which Windows lacks, so only its models moved. The Grok projector carries copies of Harbor's
`GrokUsage` and tick constant, which a `ge_core` test holds to the installed Harbor. `se` gets
these modules with a new `standardenvs-core` version, pinned in `cli/pyproject.toml`.

## Release setup

The 2026-12-15 update to D6 requires registering `standardenvs-core` and
`standardenvs` on both indexes. Confirm the branch and tag rules on all four
environments before a release.
See the [publisher table](../runbooks/cli-pypi-release.md#one-time-setup).

## Alternatives considered

- **Keep `se okf` and `se registry` imported at module level:** an install without their packages cannot start.
- **A special case per group** (`try: import ge_okf`): two copies of one rule, and importing
  the package to test for it pays the cost the boundary removes.
- **Lazy-load `okf` in the monorepo too:** Typer needs the group object to list the group in
  help, so the monorepo keeps paying for it: 37 to 43 ms on the lane VM, beyond what `se`
  already imports.

## Consequences

- With the packages `ge-cli-core` alone lacks marked unimportable, `se --help` imports none of
  them and lists neither group.
- On the lane VM, a warm `se --help` now takes 0.41 to 0.45 s in the monorepo, down from 1.02 to
  1.09 s. With those packages unimportable it takes 0.36 to 0.38 s.
- `se okf` and `se registry` behave as before in a monorepo checkout.
- A test that patches the gateway smoke patches `ge_cli._gateway_smoke.run_gateway_smoke`.
- Every custom agent's source hash moved once with STA-786, because `harbor/source_identity.py`
  is itself hashed. The closure's 38 paths and the other 37 files' digests did not change. The
  registry key includes those hashes, so a new image's first read builds a new registry row.
- They moved once more with STA-787: `scrubber.py` and `benchmark_agents/artifacts.py` now import
  `ge_cli_core`. The other 36 closure files and every closure path did not change.
- `secret_scan.scan_rules` hashes the module's own code, so it changed with STA-787 too. Each
  stored upload's scan verdict is keyed by it, so each stored digest is scanned again once.
- `se trace` is listed on every install. Its commands load `_gateway_trace` only when run.
- Every custom agent's source hash moved once more with STA-802, because `harbor/pin.py` is in
  every closure and gained `PinNotDeclared`. The closure's paths and its other files did not change.
- STA-854 removes internal references from `harbor/pin.py` and `scrubber.py`; both are in
  every custom agent source closure, so their hashes move once and the registry rebuilds stale rows.
- A `--judge` selector or `--judge-env-file` on `se task validate` and `se push --trust` now
  works without `ge-core`, as it did in a monorepo checkout. Those flags launch
  `python -m ge_cli_core.harbor.supervisor` (STA-804). Before, they launched
  `ge_core.harbor_process` and failed with `No module named ge_core`.
