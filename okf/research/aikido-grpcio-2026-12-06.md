---
type: research
title: "Aikido grpcio finding 67190000, 2026-12-06"
description: "grpcio 1.83.1 bundled roots that trust the compromised eMudhra intermediates; the fix moves the one transitive copy to 1.83.2."
tags: [security, dependencies, aikido]
# draft like every okf/research/aikido-* note; the attestation records the reread, not this status.
status: draft
sources:
  - id: aikido-issue
    resource: "https://app.aikido.dev/issues/67190000/detail?groupId=143358"
  - id: roots-advisory
    resource: "https://github.com/grpc/grpc/security/advisories/GHSA-2xm2-c8xx-p9vh"
  - id: leak-advisory
    resource: "https://github.com/advisories/GHSA-7jmm-cgrp-9cvh"
  - id: pypi
    resource: "https://pypi.org/project/grpcio/1.83.2/"
  - id: root-lock
    resource: "uv.lock"
  - id: security-floors
    resource: "cli/tests/test_aikido_dependency_floors.py"
related:
  - "okf/research/aikido-2026-10-23.md"
  - "okf/runbooks/aikido-findings.md"
generated:
  by: "claude/fix-aikido-67190000"
  at: "2026-12-06T23:28:00Z"
---

# Aikido grpcio finding 67190000, 2026-12-06

Aikido mailed a critical grpcio finding for this repository on 2026-12-06 (issue 67190000, group 143358).
The mail came from `hello@aikido.dev` with DKIM (`d=aikido.dev`), SPF and DMARC passing.
The issue page needs a login, so the advisories below come from GitHub's advisory database.
OSV's API has neither of the two pip advisories (404 on both ids), so a check that reads OSV alone reports grpcio 1.83.1 as clean.

| Advisory | Severity | Affected on the 1.83 line | Fixed in |
| --- | --- | --- | --- |
| GHSA-2xm2-c8xx-p9vh: grpcio's bundled `roots.pem` trusts eight eMudhra intermediates whose keys are compromised, through `emSign ECC Root CA - G3` | Critical | `>=1.83.0, <1.83.2` | 1.83.2 |
| GHSA-7jmm-cgrp-9cvh: memory leak in AsyncIO client-streaming calls with interceptors | Medium | `>=1.83.0, <1.83.2` | 1.83.2 |

Two gRPC core advisories of the same weeks do not reach this repository: GHSA-v2cv-hgj4-927q needs an xDS-enabled C-core server with host-based RBAC, and GHSA-mp3j-8555-cjpj needs a C++ server with Channelz v2 turned on.
Nothing here starts a gRPC server or uses xDS or Channelz; the repository's gRPC use is client calls from the Google Cloud libraries.

## Affected copies

| Lockfile | Dependency path | Before | After |
| --- | --- | --- | --- |
| `uv.lock` | transitive, through google-cloud-batch, google-cloud-pubsub, google-cloud-secret-manager, google-cloud-compute, cloud-sql-python-connector, grpc-google-iam-v1 and google-api-core[grpc] | 1.83.1 | 1.83.2 |

`infra/litellm/uv.lock`, the pnpm and npm locks, the Dockerfiles and the requirements files hold no grpcio.
grpcio-status stays at 1.83.1: it carries no advisory and requires only `grpcio>=1.83.1`.
The clients reach the bundled roots, since nothing sets `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH`; `ge_core/gcp_batch/client.py`, both `runner_build_events.py` and `ge_api/db/cloud_sql.py` call those libraries.
The 1.83.1 wheel's `roots.pem` holds 115 certificates including `emSign ECC Root CA - G3`; the installed 1.83.2 holds 99 and no G3.

## Release age

grpcio 1.83.2 was uploaded on 2026-11-03T05:24Z, 33 days before this fix, so it passes Dependencies rule 2 without an exception.
The `[tool.uv.exclude-newer-package]` cutoff for grpcio, set to 2026-08-30 by the dependency quarantine (71fc69ce92), blocked it; the cutoff moves to 2026-11-03T05:30Z, just after 1.83.2, so the lock takes that release and nothing newer.

## Earlier eMudhra work

The 2026-10-23 note's eMudhra follow-through (#1165, #1210, #1216, #1222) moved certifi, cloudflared, uv, Node and the image CA stores off G3.
It did not cover grpcio, which bundles its own roots apart from certifi and the system store; grpc published its advisory on 2026-10-27, the day after that sweep.

## Deployment boundary

The merged fix changes future installs and image builds; running containers keep 1.83.1 until their images are rebuilt and deployed.
No `.nvmrc` or Dockerfile change is needed.

## Verification

- `uv run --frozen pytest cli/tests/test_aikido_dependency_floors.py`: the new `("uv.lock", "grpcio", "1.83.2")` row failed against the old lock and all 91 tests pass after `uv lock --no-build --upgrade-package 'grpcio==1.83.2'`.
- The lock diff moves only grpcio, 1.83.1 to 1.83.2.
- `uv sync --locked --no-build-package grpcio` installed 1.83.2, and `grpc.__version__` reads 1.83.2.
- The pre-push hook's selected tests for the changed files are the test record; no Google Cloud call was made against the new release.
