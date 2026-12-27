---
type: adr
title: "ADR-0107: GitHub access for local Linux containers"
description: "Delegate access to one repository for a Docker command or pull request."
status: stable
timestamp: "2026-12-27"
tags: [adr, cli, sandboxes, credentials]
resource: "cli/src/ge_cli/_github.py"
sources:
  - "cli/src/ge_cli/_github.py"
  - "cli/src/ge_cli/main.py"
  - "cli/tests/test_github.py"
  - "services/api/src/ge_api/docs_seed/sandboxes.json"
related:
  - "okf/adrs/adr-0090-sandboxes.md"
  - "okf/architectures/repo-sources.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1187"
---

## Decision

A local container can read anything mounted for its command. Keep the SE login
on the host and the GitHub token in the hosted vault. Give the container a
revocable grant for one repository instead of either long-lived credential.

The host uses its saved SE key to request a grant from `/github-grants`.
The owner first enables delegation for that key in the browser.
`se github docker` requests read access by default. Explicit `--push`
requests write access, which covers pushes and same-repository pull requests.

Mount a temporary directory read-only with the grant and a Git credential
helper. Use Git's process configuration to rewrite GitHub remotes to the
site's `/api/github-git/OWNER/REPO.git` route. Git matches URL prefixes, so
the helper checks the entire destination before supplying a password.
A grant for `Org/Lib` can also rewrite `Org/Library` to an unusable URL.
Run Git for such a sibling outside that container.
The server enforces repository and scope even if the command reads the file
directly. A grant is a bearer credential. Use a trusted image and command.

`se github pr create` sends typed fields to the site's repository-specific
pull request route. In the container it borrows the mounted grant. On the host
it acquires its own write grant. This avoids giving a local container a
general GitHub API credential.

The host attempts revocation on exit. A machine failure, a forced kill or
a lost connection can prevent cleanup. Turn access off for the key to revoke
outstanding grants. The service's default grant lifetime is 24 hours.
