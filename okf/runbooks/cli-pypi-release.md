---
type: runbook
title: "Release the se CLI to PyPI"
description: "Configure Trusted Publishing, check a CLI build before its version bump merges, then merge it, which publishes to TestPyPI and PyPI."
resource: ".github/workflows/pypi-publish.yml"
status: stable
tags: [runbook, cli, packaging, release]
sources:
  - ".github/workflows/pypi-publish.yml"
  - "cli/pyproject.toml"
  - "packages/ge-cli-core/pyproject.toml"
  - "images/batch-runner/build-backends/hatchling.txt"
related:
  - "okf/adrs/adr-0030-cli-pypi-packaging.md"
links:
  - "https://linear.app/standard-environments/issue/STA-790"
  - "https://linear.app/standard-environments/issue/STA-855"
  - "https://linear.app/standard-environments/issue/STA-1488"
  - "https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/"
  - "https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments"
---

# Release the se CLI to PyPI

Publish the `standardenvs-core` and `standardenvs` distributions together. The workflow builds
a wheel and source distribution for each package, uploads the four files as one
artifact, and publishes those files to TestPyPI, then to PyPI. Both indexes publish core
before the CLI. **Run workflow** in GitHub Actions builds and saves the artifact
and publishes nothing.

Merging a version bump to `main` is the release. A push to `main` that changes
`cli/pyproject.toml` or `packages/ge-cli-core/pyproject.toml` starts a run, and so does a
`cli-v*` tag push. Either one publishes to both indexes with no approval in between, and PyPI
never lets a version be replaced, so every check comes before the merge or the tag.
Whoever may merge a version bump to `main` can publish.

The run publishes when all of these hold. When one does not, it builds, says why in its log,
publishes nothing and ends green.

- Both packages declare the same version.
- That version is newer than every version of both packages on PyPI, compared with
  `packaging.version`. A pre-release or a yanked version on PyPI counts as published.
- On `main`, no `cli-v<version>` tag exists. Only the tag's own run publishes a tagged version.

The run fails, and publishes nothing, when PyPI cannot be read or when a pushed tag differs
from the version either package declares.

The run does not ask which line of the file changed. An edit of a dependency pin also
publishes the version `main` declares when the rules above hold.

Tag and `main` runs share one queue, go one at a time, and do not replace each other.
Each build uses a fresh uv cache on the runner and requires hashes for its
build dependencies from `images/batch-runner/build-backends/hatchling.txt`.
Both distributions link to the signed-out CLI reference at
`https://standardenvs.com/docs/cli` and the public contact page for support.

## One-time setup

Each index needs a distinct GitHub environment per package. On 2026-12-15
PyPI rejected the second pending project with the same owner, repository,
workflow and environment.

| Project | TestPyPI environment | PyPI environment |
| --- | --- | --- |
| `standardenvs-core` | `testpypi` | `pypi` |
| `standardenvs` | `testpypi-cli` | `pypi-cli` |

1. In GitHub **Settings → Environments**, allow the `main` branch and `cli-v*` tags in
   each environment, and nothing else. No environment has a required reviewer. Deleting a
   reviewer rule fails every run waiting on it; re-run that run's failed jobs to publish its files.
2. In **Settings → Rules → Rulesets**, check both rules for `cli-v*`.
   Only repository admins can create tags. Nobody can update or delete them.
3. On [TestPyPI](https://test.pypi.org/manage/account/publishing/) and
   [PyPI](https://pypi.org/manage/account/publishing/), add both projects as
   pending publishers. Use owner `standard-envs`, repository
   `standard-environments`, workflow `pypi-publish.yml` and the environment
   from the table. The first upload creates each project.

## Cut and verify a release

1. Open the PR that raises the version: `cli/pyproject.toml` and
   `packages/ge-cli-core/pyproject.toml` name the same version, and the CLI pins that version
   of core. Rebase it onto `main`, because the merge publishes everything `main` holds by then.
   Push it, and build its branch without publishing.

   ```bash
   BRANCH=my-version-bump
   RUN=$(basename "$(gh workflow run pypi-publish.yml --ref "$BRANCH")")
   gh run view "$RUN" --web
   ```

   The run's page shows when it finishes. If it succeeded, install the two wheels it built.
   uv takes their dependencies from PyPI.

   ```bash
   COMMIT=$(gh run view "$RUN" --json headSha --jq .headSha)
   gh run download "$RUN" --name cli-distributions --dir "cli-$RUN"
   uv tool run --isolated --default-index https://pypi.org/simple/ \
     --from "$(ls cli-$RUN/standardenvs/*.whl)" \
     --with "$(ls cli-$RUN/standardenvs-core/*.whl)" se --help
   ```

   Run the release's live checks with these wheels. A failed check is fixed on the branch
   and this step starts again with a new build.

2. When every check has passed, merge the PR. The merge's own run builds and publishes the
   merged commit. It makes no tag.

   To publish a version that is already on `main` without another edit to either file, a
   repository admin pushes its tag instead. Do step 1's build and checks with `BRANCH=main`,
   then tag the commit that was built. The tag's own run builds that commit again.

   ```bash
   VERSION=0.1.0
   git fetch origin main
   git merge-base --is-ancestor "$COMMIT" origin/main &&
     git tag -a "cli-v$VERSION" "$COMMIT" -m "se $VERSION" &&
     git push origin "refs/tags/cli-v$VERSION"
   ```

3. Follow **Publish CLI distributions** for that merge or tag until `publish-pypi` succeeds.
   Confirm the wheel and source distribution of both packages are on PyPI, then run the smoke
   command.

   ```bash
   VERSION=0.1.0
   uv tool run --isolated --refresh --from "standardenvs==$VERSION" se --help
   ```

4. After both distributions are on PyPI and the smoke
   command succeeds, update `landing/src/pages/docs/cli.astro` and the in-app guides
   in `services/api/src/ge_api/docs_seed/cli.json` and
   `services/api/src/ge_api/docs_seed/quickstart.json`.
   Pin both `uv tool install standardenvs==<version>` and `pip install standardenvs==<version>`
   in the CLI guide, and the `uv tool install standardenvs==<version>` command in the
   quickstart, to the verified version. Update the `uv tool install` command in the root
   `README.md` to match. Its version badge reads from PyPI automatically.
   Update `WORKFLOW_CLI_VERSION` in `web/src/components/workflow-keys.tsx` to match.
   Update the expected commands in
   `landing/tests/landing-build.test.mjs`, the CLI guide and quickstart pins in
   `services/api/tests/test_docs_seed_content.py`, and the expected version in
   `web/src/components/agent-traces.test.tsx`.

## Recover a partial upload

If an upload fails after TestPyPI or PyPI accepts files, publish both packages at a new patch version.
Uploaded filenames stay reserved. The workflow keeps `skip-existing` off so collisions fail visibly.
Bump both versions and the CLI's exact `standardenvs-core` pin, run `uv lock`, then merge to `main`,
which publishes them. Yank the incomplete release on the affected index if needed.
Re-running all jobs does not finish it: once PyPI has one of the packages, the run publishes
nothing and ends green.
