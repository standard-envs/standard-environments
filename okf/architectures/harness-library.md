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
  - "packages/ge-core/tests/test_harness_package.py"
  - "services/api/src/ge_api/routers/harnesses.py"
  - "services/api/src/ge_api/services/harness_sources.py"
  - "services/api/src/ge_api/services/harness_versions.py"
  - "services/api/src/ge_api/db/tables/harness_library.py"
  - "services/api/migrations/versions/20261014_harness_library.py"
  - "services/api/tests/test_harness_sources.py"
  - "services/api/tests/test_harness_versions_api.py"
  - "cli/src/ge_cli/_harness.py"
  - "cli/tests/test_harness_source.py"
  - "web/src/app/(app)/harnesses/**"
  - "web/src/components/source-code.tsx"
  - "web/src/components/source-code.test.tsx"
  - "web/src/data/harness-client.ts"
---

The navigation opens `/harnesses`; `/agents` redirects there. The library opens original source first, with a separate Harbor adapter view. GitHub trees resolve to an exact commit before file reads; installed GE adapters use their shipped source identity. Harbor-native implementations and adapters read the installed Harbor package and hash its actual bytes, so browsing never requires anonymous access to the private Harbor fork. Missing original source is stated explicitly, without presenting an adapter as the original implementation. Files render as syntax-highlighted text with line numbers, a folder tree, raw downloads and links to clone or fork upstream. The full-source download uses the displayed GitHub commit archive; installed Harbor and GE adapter downloads package the displayed installed files after verifying their source identity. Python and shell files have language-specific highlighting.

Refresh is user initiated and previews upstream HEAD, with a GitHub comparison link when its commit differs. It changes no saved version or run. A private upload, CLI push or connected-repository import creates a source snapshot in shared CAS and an owner-scoped `harness_versions` row. Equal bytes deduplicate only within the same owner, name and provenance; imports from different commits keep separate records. Repository imports use the existing GitHub App authorization and recheck access before returning saved file content. Removing the repository connection retains the version record but refuses its content; the UUID is retained without a cascading foreign key.

Archives allow regular files only, at most 32 MiB compressed, 128 MiB expanded and 10,000 files. Packing retains executable permission and canonicalizes timestamps and ownership. Unsafe paths, duplicate members, symlinks and credential findings are refused. File previews are UTF-8 text capped at 1 MiB, served with `nosniff`. The CLI respects `.gitignore` and excludes local environment and dependency folders.

`ge harness pull` clones public upstream repositories or downloads the exact installed Harbor source archive. `ge harness init/validate/push` supports local authoring; `[harness]` in `ge.toml` declares the name, optional Python entrypoint, exact pinned requirements and parent. The starter deliberately raises until implemented. Validation checks packaging without importing user code. Uploaded versions are not yet admitted for execution: Harbor loads Python adapter classes in its orchestration process, so arbitrary uploaded adapters need a separate isolation design before Local Docker or GCP Batch can run them. Package validation is not runtime qualification. Browser editing and tunnel synchronization are absent.

The native list comes from Harbor's factory registry, including entries without public original source. The source inventory accounts for each factory name as an upstream repository, an implementation inside Harbor, or an explicitly missing original location. A regression test compares the inventory with the installed factory, so upgrading Harbor exposes missing source decisions. Pi uses earendil-works/pi and Eve uses vercel/eve; the native row descriptions state source availability independently of execution admission. The preview uses the same Harbor 59a06495 pin adopted on main.
