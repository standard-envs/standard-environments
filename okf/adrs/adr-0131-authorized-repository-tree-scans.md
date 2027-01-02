---
type: adr
title: "ADR-0131: Scan a public or connected GitHub repository at its branch tip"
description: "Share one GitHub archive scanner for hosted EDD and Eval Planner."
resource: "services/api/src/ge_api/services/repo_tree_scan.py"
tags: [adr, github, repo-sources, evals]
timestamp: "2027-01-01"
status: stable
sources:
  - "services/api/src/ge_api/services/repo_tree_scan.py"
  - "services/api/src/ge_api/services/public_repo_scan.py"
  - "services/api/tests/test_repo_tree_scan.py"
related:
  - "okf/architectures/repo-sources.md"
  - "okf/adrs/adr-0121-committed-eval-reads.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2185"
  - "https://linear.app/standard-environments/issue/STA-2056"
  - "https://linear.app/standard-environments/issue/STA-2089"
---

# ADR-0131: Scan a public or connected GitHub repository at its branch tip

Hosted EDD and Eval Planner need a file map for their detectors. The app owns each
GitHub connection and checks whether its owner still has access.

## Decision

Use one [repository scanner](../architectures/repo-sources.md#repository-scans-for-edd-and-eval-planner) for both products.
Each selection names either a connection owned by the caller or a public GitHub
repository. The public reader checks the repository name, numeric ID and public
visibility with GitHub, then reads without an installation token. A failed
connection check ends the request, even if the repository is public.

The scanner resolves a branch in the repository and downloads one archive of the
resolved commit. Resolving a branch by name keeps arbitrary commit IDs from reaching
GitHub's archive endpoint. GitHub can serve commits from elsewhere in a repository's
fork network, as described in [ADR-0121](adr-0121-committed-eval-reads.md).

The scanner validates and filters the tar stream before returning file text to the
caller. Scoped scans retain the path prefix required by the GitHub Actions detector.
Files with detected credentials are left out so returned text comes from the
pinned commit. The scanner runs without a checkout and leaves no files on disk.
EDD and Eval Planner supply the configured API key prefix for checks on paths and file contents.
Standalone callers that omit the prefix use the platform default.
The scanner uses the shared archive expansion and tree-entry limits. If either limit
is exceeded, the scan fails. Each successful scan returns `truncated: false`.

Callers can also supply a remaining file or character budget. The scanner
decodes selected files in chunks and discards text that would exceed the budget.
It still checks whether to omit the file. The first eligible file that would
exceed the budget stops the scan before the scanner adds it to the tree.

Each `repo_scans` context shares one source archive expansion allowance across
its sequential reads. This includes tar metadata, padding and skipped files.
A single scan gets the same allowance as before. Tree-entry limits apply per archive.
The scanner rejects duplicate branch and folder pairs before looking up the
repository. Empty and omitted folders select the same root. Under one authorization
it resolves each branch name once, including the current default, and downloads
one archive per distinct commit. It decodes each eligible member once and counts
the path and text separately for each selection that includes it, even when two
branches point to the same commit. Results follow the requested selection order.

To bound simultaneous readers and retained
trees, each API process admits one scan request per owner and two in total. Both
`scan_repo_tree` and the multi-repository `repo_scans` context reserve capacity
before looking up a connection. They raise `RepoScanBusy` without queuing and
release the slot on exit, including cancellation.
