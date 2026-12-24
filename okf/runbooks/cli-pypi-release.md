---
type: runbook
title: "Release the se CLI to PyPI"
description: "Configure Trusted Publishing, check a CLI build before its tag, then push the tag, which publishes to TestPyPI and PyPI."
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
  - "https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/"
  - "https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments"
---

# Release the se CLI to PyPI

Publish the `standardenvs-core` and `standardenvs` distributions together. The workflow builds
a wheel and source distribution for each package, uploads the four files as one
artifact, and publishes those files to TestPyPI, then to PyPI. Both indexes publish core
before the CLI. **Run workflow** in GitHub Actions builds and saves the artifact
and publishes nothing. A `cli-v*` tag push publishes to both indexes with no approval
in between, and PyPI never lets a version be replaced, so every check comes before the tag.
GitHub groups runs by event and ref. A newer run can replace a queued run in
its group while the active run finishes.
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

1. In GitHub **Settings → Environments**, allow only `cli-v*` tags in each
   environment. No environment has a required reviewer. Deleting a reviewer rule
   fails every run waiting on it; re-run that run's failed jobs to publish its files.
2. In **Settings → Rules → Rulesets**, check both rules for `cli-v*`.
   Only repository admins can create tags. Nobody can update or delete them.
3. On [TestPyPI](https://test.pypi.org/manage/account/publishing/) and
   [PyPI](https://pypi.org/manage/account/publishing/), add both projects as
   pending publishers. Use owner `standard-envs`, repository
   `standard-environments`, workflow `pypi-publish.yml` and the environment
   from the table. The first upload creates each project.

## Cut and verify a release

1. Merge the version change: `cli/pyproject.toml` and `packages/ge-cli-core/pyproject.toml`
   name the same version, and the CLI pins that version of core.
   Then build `main` without publishing.

   ```bash
   RUN=$(basename "$(gh workflow run pypi-publish.yml --ref main)")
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

   Run the release's live checks with these wheels. A failed check is fixed on `main`
   and this step starts again with a new build.

2. When every check has passed, tag the commit that was built. The tag's own run builds
   that commit again. It stops if the tag and either package version differ.

   ```bash
   VERSION=0.1.0
   git fetch origin main
   git merge-base --is-ancestor "$COMMIT" origin/main &&
     git tag -a "cli-v$VERSION" "$COMMIT" -m "se $VERSION" &&
     git push origin "refs/tags/cli-v$VERSION"
   ```

3. Follow **Publish CLI distributions** for that tag until `publish-pypi` succeeds. Confirm
   the wheel and source distribution of both packages are on PyPI, then run the smoke command.

   ```bash
   uv tool run --isolated --refresh --from "standardenvs==$VERSION" se --help
   ```

4. After both distributions are on PyPI and the smoke
   command succeeds, update `landing/src/pages/docs/cli.astro` and the in-app guide
   in `services/api/src/ge_api/docs_seed/cli.json`.
   Pin both `uv tool install standardenvs==<version>` and `pip install standardenvs==<version>`
   to the verified version. Update the `uv tool install` command in the root
   `README.md` to match. Its version badge reads from PyPI automatically.
   Update `WORKFLOW_CLI_VERSION` in `web/src/components/workflow-keys.tsx` to match.
   Update the expected commands in
   `landing/tests/landing-build.test.mjs` and `services/api/tests/test_docs_seed_content.py`,
   and the expected version in `web/src/components/agent-traces.test.tsx`.

## Recover a partial upload

If an upload fails after TestPyPI or PyPI accepts files, publish both packages at a new patch version.
Uploaded filenames stay reserved. The workflow keeps `skip-existing` off so collisions fail visibly.
Bump both versions and the CLI's exact `standardenvs-core` pin, run `uv lock`, then merge to `main`.
Push the new `cli-v<version>` tag and yank the incomplete release on the affected index if needed.
