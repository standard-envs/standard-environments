---
type: architecture
title: "Harness source library"
description: "Original source browsing and private immutable harness uploads."
status: draft
tags: [harnesses, authoring, github]
sources:
  - resource: "services/api/src/ge_api/routers/harnesses.py"
depends_on:
  - "okf/architectures/repo-sources.md"
covers:
  - "packages/ge-core/src/ge_core/harness_package.py"
  - "packages/ge-core/src/ge_core/harbor/harness_sources.py"
  - "packages/ge-core/src/ge_core/harbor/source_identity.py"
  - "packages/ge-core/tests/test_harness_package.py"
  - "services/api/src/ge_api/routers/harnesses.py"
  - "services/api/src/ge_api/services/harness_sources.py"
  - "services/api/src/ge_api/services/harness_upstream.py"
  - "services/api/src/ge_api/services/harness_versions.py"
  - "services/api/src/ge_api/db/tables/harness_library.py"
  - "services/api/migrations/versions/20261014_harness_library.py"
  - "services/api/tests/test_harness_sources.py"
  - "services/api/tests/test_harness_public_api.py"
  - "services/api/tests/test_harness_versions_api.py"
  - "cli/src/ge_cli/_harness.py"
  - "cli/tests/test_harness_source.py"
  - "web/src/app/(app)/harnesses/**"
  - "web/src/components/source-code.tsx"
  - "web/src/components/source-code.test.tsx"
  - "web/src/data/harness-client.ts"
---

The navigation opens `/harnesses`; `/agents` redirects there. The library opens original source first, with a separate Harbor adapter view. Public GitHub HEAD resolves through Git ref advertisement; a bounded commit archive supplies tree metadata and immutable raw URLs supply file bytes, without per-file REST calls. Repositories whose archive exceeds the preview budget use one recursive GitHub tree request instead, capped at 16 MiB and 100,000 entries before constructing the path mapping; larger or truncated trees are refused with an upstream fallback message. A process-local cache holds metadata for at most 64 immutable revisions and 8 MiB of estimated path metadata; installed GE adapters use their shipped source identity and the same canonical source-path closure as the digest. Saved installed-source revisions are refused when the package changes. Harbor-native implementations and adapters read the installed Harbor package and hash its actual bytes, so browsing never requires anonymous access to the private Harbor fork. Missing original source is stated explicitly, without presenting an adapter as the original implementation. Files render as syntax-highlighted text with line numbers, a folder tree, raw downloads and links to clone or fork upstream. The API bridge passes only GET/HEAD source-archive 303 redirects to canonical HTTPS `github.com` commit archives, without following them or forwarding credentials, cookies or response bodies; other redirects remain refused. The full-source download uses the displayed GitHub commit archive; installed Harbor and GE adapter downloads package the displayed installed files after verifying their source identity. Python and shell files have language-specific highlighting. Previews render at most 2,000 lines and show a truncation notice; raw downloads retain the complete file. Browser source-tree and private-version responses are checked against runtime schemas before rendering; invalid payloads show a retryable error.

Refresh is user initiated and previews upstream HEAD, with a GitHub comparison link when its commit differs. It changes no saved version or run. A private upload, CLI push or connected-repository import creates a source snapshot in shared CAS and an owner-scoped `harness_versions` row. Equal bytes deduplicate only within the same owner, name and provenance; imports from different commits keep separate records. Repository imports use the existing GitHub App authorization, fetch one commit archive, check its paths, lengths and executable modes against the commit tree, and recheck access before returning saved file content. Version list and detail metadata require local ownership and do not call GitHub. Tree, file and archive reads recheck repository permission. Removing the repository connection retains the version record but refuses its content; the UUID is retained without a cascading foreign key.

Archives allow regular files only, at most 32 MiB compressed, 128 MiB expanded and 10,000 members, including directory headers. A bounded reader streams decompressed archive bytes, including hidden tar metadata, directly into tar parsing without temporary disk; no archive paths are extracted on the API host. Each API process admits at most two concurrent archive-materializing requests, one per principal, and returns 429 while busy; list, version metadata and public file reads do not consume those slots. Upload body ingress separately admits at most two concurrent uploads per process, one per principal, with an absolute 60-second deadline; it takes archive capacity only after receiving at most 32 MiB. Private source files are materialized within the 128 MiB bound. Archive parsing, fallback GitHub metadata decoding and path validation, manifest validation, credential scanning, packing and installed GE package hashing/reads run in worker threads; cache mutation stays on the API event loop. Packing retains executable permission and canonicalizes timestamps and ownership. Paths are limited to 255 UTF-8 bytes per component and 1,024 bytes total. Parent identifiers use catalog-slug/version-UUID form up to 80 characters; entrypoint and requirements references are bounded at 1,024 characters. Unsafe paths, duplicate members, symlinks and credential findings are refused. Upload and repository-import scans use the deployment API-key prefix and one shared inspection budget across all top-level and nested files: 128 MiB, 10,000 items and a 120-second deadline. File previews are UTF-8 text capped at 1 MiB, served with `nosniff`. The CLI respects `.gitignore` and excludes local environment and dependency folders.

`ge harness pull` clones public upstream repositories or downloads the exact installed Harbor source archive. Optional adapter downloads use the complete displayed archive, preserve executable modes and refuse an existing `.ge-adapter` destination, including symlinks from the cloned repository. Only an absent adapter suggests a starter; authentication, busy-service and upstream failures retain their retryable detail. `ge harness init/validate/push` supports local authoring; `[harness]` in `ge.toml` declares the name, optional Python entrypoint, exact pinned requirements and parent. The starter deliberately raises until implemented. Validation checks packaging without importing user code. Uploaded versions are not yet admitted for execution: Harbor loads Python adapter classes in its orchestration process, so arbitrary uploaded adapters need a separate isolation design before Local Docker or GCP Batch can run them. Package validation is not runtime qualification. Browser editing and tunnel synchronization are absent.

The native list comes from Harbor's factory registry, including entries without public original source. The source inventory accounts for each factory name as an upstream repository, an implementation inside Harbor, or an explicitly missing original location. A regression test compares the inventory with the installed factory, so upgrading Harbor exposes missing source decisions. Pi uses earendil-works/pi and Eve uses vercel/eve; the native row descriptions state source availability independently of execution admission. The preview uses the same Harbor 59a06495 pin adopted on main.

Source trees carry an explicit kind for GitHub, installed Harbor, packaged GE adapters or private versions. The CLI excludes worktree `.git` files before path validation. Manifest and browser entrypoint selection share flat, package and `src/` layout resolution; exact requirement pins may carry pip hashes and comments.

Original sources hosted outside GitHub open through an HTTPS upstream link with an explicit in-app browsing limitation; GitHub clone, fork, refresh and archive controls are omitted. This currently applies to the Hugging Face dataset sources for `pathology-json-agent` and `digital-hospital-role-agent`; their Harbor adapter views remain separate. Direct original tree, file and archive requests return 404 with the upstream location rather than a GitHub URL validation error.
