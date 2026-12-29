---
type: runbook
title: "Release the se CLI to PyPI"
description: "Configure Trusted Publishing, follow the version each merge to the CLI publishes to TestPyPI and PyPI, check a build before its merge, and recover a failed upload."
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
a wheel and source distribution for each package, installs the two wheels and runs `se --help`,
uploads the four files as one artifact, and publishes those files to TestPyPI, then to PyPI. Both indexes publish core
before the CLI. **Run workflow** in GitHub Actions builds and saves the artifact
and publishes nothing.

Merging a change to either package is the release. A push to `main` that touches the
`src/`, `pyproject.toml`, `README.md`, `LICENSE` or `hatch_build.py` of `cli/` or
`packages/ge-cli-core/` starts a run, and so does a
`cli-v*` tag push. Either one publishes to both indexes with no approval in between, and PyPI
never lets a version be replaced, so every check comes before the merge or the tag.
Whoever may merge to `main` can publish.

A run on `main` picks the version itself. It looks up both packages on PyPI and TestPyPI and the
`cli-v*` tags, and publishes the patch after the newest of them. A pre-release or a yanked version
counts. The run writes that version into both manifests and the CLI's pin on core in its own
checkout and commits nothing, so `main` keeps an older number than PyPI.

To publish a new minor or major version, raise it in both manifests and in the CLI's pin on core,
then run `uv lock`. A version on `main` newer than all of the above is published as it is, and
later merges count up from it.

A tag's run publishes only the version its commit declares, and only when that is newer than every
version on both indexes. Otherwise it builds, says why in its log, publishes nothing and ends green.

The run fails, and publishes nothing, when an index cannot be read or when a pushed tag differs
from the version either package declares.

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

1. A change that needs a live check before it is public is built from its branch first, without
   publishing. Rebase it onto `main`, because the merge publishes everything `main` holds by then.

   ```bash
   BRANCH=my-cli-change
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

2. Merge the PR. The merge's own run builds and publishes the merged commit. It makes no tag.

   To publish by hand the version `main` declares, when it is newer than both indexes, a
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
   Its build log names the version on the line that starts with `Publishing`. Confirm the wheel and
   source distribution of both packages are on PyPI, then run the smoke command.

   ```bash
   VERSION=0.1.0
   uv tool run --isolated --refresh --from "standardenvs==$VERSION" se --help
   ```

The install commands in the README, on the public CLI page, in the in-app guides and in a
workflow's setup panel name no version, so a release changes none of them. They pass `--upgrade`,
because `uv tool install` leaves an older installed `se` as it is without it.

## Recover a partial upload

Uploaded filenames stay reserved, and the workflow keeps `skip-existing` off so collisions fail
visibly. If an upload on `main` fails after TestPyPI or PyPI accepts files, re-run all of that run's
jobs, not only the failed ones: the version step sees the half-uploaded version and takes the next.
The next merge that touches either package does the same. After a tag's failed upload, push a tag for
a new patch version, or let the next merge publish it. Yank the incomplete release on the affected
index if needed.
