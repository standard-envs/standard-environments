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
  - "https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/"
  - "https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers"
---

# Release the se CLI to PyPI

Publish the `ge-cli-core` and `ge-cli` distributions together. The workflow builds
a wheel and source distribution for each package, uploads the four files as one
artifact, and publishes those files to TestPyPI. After approval, PyPI gets the
same artifact. **Run workflow** in GitHub Actions builds and saves the artifact
for inspection. A `cli-v*` tag push starts publication.
GitHub keeps the active run for a ref and can replace a queued run for that ref.
Each build uses a fresh uv cache on the runner and requires hashes for its
build dependencies from `images/batch-runner/build-backends/hatchling.txt`.

## One-time setup

1. In GitHub **Settings → Environments**, confirm the repository's plan supports
   **Required reviewers** for `pypi`. GitHub Free, Pro and Team offer this rule
   only for public repositories. The repository owner must confirm support,
   make the repo public, or use GitHub Enterprise before registering the PyPI
   publishers or pushing the first CLI tag.
   [GitHub environment protection rules](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers)
2. Create `testpypi` and `pypi`. Under **Deployment branches and tags**, select
   **Selected branches and tags**, then add a tag rule for `cli-v*` in each.
   Enable **Required reviewers** on `pypi` and select the release approver.
3. On [TestPyPI](https://test.pypi.org/manage/account/publishing/) and
   [PyPI](https://pypi.org/manage/account/publishing/), create a pending publisher
   for each of `ge-cli-core` and `ge-cli`. For each record, enter owner
   `davidbzyk`, repository `general-environments`, and workflow filename
   `pypi-publish.yml`. Enter environment `testpypi` on TestPyPI or `pypi` on
   PyPI. First upload creates each project and binds its existing publisher.

## Cut and verify a release

1. In a checkout of `main`, choose the merged release commit with the publish
   workflow. Confirm `cli/pyproject.toml` and
   `packages/ge-cli-core/pyproject.toml` have the same intended version and that
   the CLI pins that version of core. After the environment and publisher setup,
   tag and push the selected commit. This example releases `0.1.0` at the tip of
   `origin/main` after fetching it.

   ```bash
   git fetch origin main
   git tag -a cli-v0.1.0 origin/main -m "se 0.1.0"
   git push origin refs/tags/cli-v0.1.0
   ```

2. Open **Publish CLI distributions** in GitHub Actions for that tag. After
   `publish-testpypi` succeeds, confirm both wheels and source distributions
   are present on TestPyPI at the tagged version. Copy each wheel's download
   URL from its release page. Install the two wheels directly so uv uses PyPI
   for dependencies. Replace the placeholders with the copied URLs.

   ```bash
   uv tool run --isolated --default-index https://pypi.org/simple/ \
     --from '<ge_cli wheel URL>' --with '<ge_cli_core wheel URL>' se --help
   ```

3. After the TestPyPI installation succeeds, select **Review deployments** on
   the same Actions run and approve `pypi`. Confirm both packages appear on
   PyPI at the tagged version after `publish-pypi` succeeds.

   ```bash
   uv tool run --isolated --from ge-cli==0.1.0 se --help
   ```

Use the repository checkout instructions in the CLI guide until the first
release is available on PyPI.
