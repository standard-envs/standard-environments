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

Publish the `ge-cli-core` and `ge-cli` distributions together. The workflow builds
a wheel and source distribution for each package, uploads the four files as one
artifact, and publishes those files to TestPyPI. After approval, PyPI gets the
same artifact. **Run workflow** in GitHub Actions builds and saves the artifact
for inspection. A `cli-v*` tag push starts publication.
GitHub groups runs by event and ref. A newer run can replace a queued run in
its group while the active run finishes.
Each build uses a fresh uv cache on the runner and requires hashes for its
build dependencies from `images/batch-runner/build-backends/hatchling.txt`.
Both distributions link to the signed-out CLI reference at
`https://standardenvs.com/docs/cli` and the public contact page for support.

## One-time setup

1. The repository `standard-envs/standard-environments` is public, so its plan
   supports **Required reviewers**. In GitHub **Settings → Environments**,
   confirm `pypi` has **Required reviewers** with the release approver selected
   and `testpypi` and `pypi` each have a `cli-v*` tag deployment rule. Checked
   on 2026-12-15: `pypi` (environment `30554127246`) names reviewer `davidbzyk`
   and tag policy `71011155`, and `testpypi` (environment `30554126679`) has
   tag policy `70696640`.
   [GitHub environment protection rules](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers)
2. Under **Settings → Rules → Rulesets**, confirm an active tag ruleset for
   `cli-v*` enables **Restrict creations**, **Restrict updates** and
   **Restrict deletions**, and grants bypass only to release maintainers.
   Create that ruleset when none exists.
   [GitHub ruleset setup](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/creating-rulesets-for-a-repository#creating-a-branch-or-tag-ruleset)
3. Open `testpypi` and `pypi`, creating either one that is missing. Under
   **Deployment branches and tags**, select **Selected branches and tags** and
   confirm each environment has a tag rule for `cli-v*`. Confirm **Required
   reviewers** is enabled on `pypi` with the release approver selected.
4. On [TestPyPI](https://test.pypi.org/manage/account/publishing/) and
   [PyPI](https://pypi.org/manage/account/publishing/), create a pending publisher
   for each of `ge-cli-core` and `ge-cli`. For each record, enter owner
   `standard-envs`, repository `standard-environments`, and workflow filename
   `pypi-publish.yml`. Enter environment `testpypi` on TestPyPI or `pypi` on
   PyPI. First upload creates each project and binds its existing publisher.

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
     --from '<ge_cli wheel URL>' --with '<ge_cli_core wheel URL>' se --help
   ```

3. After the TestPyPI installation succeeds, select **Review deployments** on
   the same Actions run and approve `pypi`. Confirm both packages appear on
   PyPI at the tagged version after `publish-pypi` succeeds. Use the same
   `VERSION` from step 1 for the smoke command.

   ```bash
   uv tool run --isolated --from "ge-cli==$VERSION" se --help
   ```

4. After both distributions from the approved release are on PyPI and the smoke
   command succeeds, update the public CLI reference in `landing/src/pages/docs/cli.astro`.
   For the first release, replace the pending-release text with
   `uv tool install ge-cli==<version>` and `pip install ge-cli==<version>`,
   substituting the verified `VERSION`. For a later release, update both existing
   pins to that version. Update `landing/tests/landing-build.test.mjs` to expect
   the same version in either case.

Use the repository checkout instructions in the CLI guide until the first
release is available on PyPI.

## Recover a partial upload

If an upload fails after TestPyPI or PyPI accepts files, publish both packages at a new patch version.
Uploaded filenames stay reserved. The workflow keeps `skip-existing` off so collisions fail visibly.
Bump both versions and the CLI's exact `ge-cli-core` pin, run `uv lock`, then merge to `main`.
Push the new `cli-v<version>` tag and yank the incomplete release on the affected index if needed.
