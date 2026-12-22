---
type: runbook
title: "Release the se CLI to PyPI"
description: "Configure Trusted Publishing and approve a tagged CLI release after checking its TestPyPI install."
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
  - "https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers"
---

# Release the se CLI to PyPI

Publish the `standardenvs-core` and `standardenvs` distributions together. The workflow builds
a wheel and source distribution for each package, uploads the four files as one
artifact, and publishes those files to TestPyPI. Both indexes publish core
before the CLI. PyPI uses the same files after approval. **Run workflow** in GitHub Actions builds and saves the artifact
for inspection. A `cli-v*` tag push starts publication.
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
   environment. Both production environments require review by `davidbzyk`.
2. In **Settings → Rules → Rulesets**, check both rules for `cli-v*`.
   Only repository admins can create tags. Nobody can update or delete them.
3. On [TestPyPI](https://test.pypi.org/manage/account/publishing/) and
   [PyPI](https://pypi.org/manage/account/publishing/), add both projects as
   pending publishers. Use owner `standard-envs`, repository
   `standard-environments`, workflow `pypi-publish.yml` and the environment
   from the table. The first upload creates each project.

## Cut and verify a release

1. In a checkout of `main`, choose the merged release commit with the publish
   workflow and set `TAG` to its intended `cli-v<version>` release tag.
   Confirm `cli/pyproject.toml` and `packages/ge-cli-core/pyproject.toml` both
   match the tag's `VERSION` and that the CLI pins that version of core.
   After the environment and publisher setup, tag and push the selected commit.
   This example tags the fetched tip of `origin/main`.

   ```bash
   TAG=cli-v0.1.0
   VERSION=${TAG#cli-v}
   git fetch origin main
   git tag -a "$TAG" origin/main -m "se $VERSION"
   git push origin "refs/tags/$TAG"
   ```

2. Open **Publish CLI distributions** in GitHub Actions for that tag and copy
   the run's commit SHA. Before installing either wheel, fetch `origin/main`
   and use the copied SHA in `git merge-base --is-ancestor <run-commit-sha> origin/main`.
   Continue when it exits 0. After `publish-testpypi` succeeds, confirm both
   wheels and source distributions are present on TestPyPI at the tagged version.
   Copy each wheel's download URL from its release page. Install the two wheels
   directly so uv uses PyPI for dependencies. Replace the placeholders with the
   copied URLs.

   ```bash
   uv tool run --isolated --default-index https://pypi.org/simple/ \
     --from '<standardenvs wheel URL>' --with '<standardenvs_core wheel URL>' se --help
   ```

3. After the TestPyPI installation succeeds, select **Review deployments** on
   the same Actions run and approve `pypi`. GitHub offers the `pypi-cli` approval
   after `publish-pypi-core` succeeds. Confirm the wheel and source distribution
   for `standardenvs-core` at `$VERSION` appear on PyPI, then approve
   `pypi-cli`. Once both files for `standardenvs`
   appear on PyPI, run the smoke command with `VERSION` from step 1.

   ```bash
   uv tool run --isolated --from "standardenvs==$VERSION" se --help
   ```

4. After both distributions from the approved release are on PyPI and the smoke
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
