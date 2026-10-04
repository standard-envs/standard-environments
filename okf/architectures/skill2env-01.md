---
type: architecture
title: "NVIDIA Skill2Env package"
description: "NVIDIA Skill2Env package delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/plugins/__init__.py"
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/contracts.py"
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/UPSTREAM.md"
verified:
  by: "codex/skill2env"
  at: "2026-10-04T05:01:27Z"
  method: "Read against the upstream feedback fixes; local regression suite and fake-login image sandbox probe passed. Hosted acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/tests/plugins/skill2env/test_contracts.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_boundaries.py"
  - "packages/ge-core/tests/plugins/skill2env/test_generator_image_integrity.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_audit.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_lifecycle.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_source_boundary.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator-package.json"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator-package-lock.json"
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "packages/ge-core/tests/plugins/skill2env/test_generator_policy.py"
  - "packages/ge-core/src/ge_core/plugins/__init__.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/__init__.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/LICENSE"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/THIRD_PARTY_NOTICES.md"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/UPSTREAM.md"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/__init__.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/__main__.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/axes.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/batch.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/buildaudit.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/bundle.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/cli.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator.Dockerfile"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/models.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/output.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/pipeline.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/prompts.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/submit.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/task_config.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/tracker.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/validation.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/contracts.py"
  - "pyproject.toml"
---

Vendored Skill2Env preserves NVIDIA Research attribution, Apache-2.0 licensing and retained third-party notices. The package contains the upstream generator Dockerfile and bounded GE request contracts; it includes no skill corpus or collection license archive.

The pinned NVIDIA snapshot retains its Apache-2.0 license and upstream revision in `_upstream/UPSTREAM.md`; it includes no SkillHub corpus. GE changes bound bundle line reads, pin registry digests, align creator prompts with Harbor contracts, and enforce native-login isolation in the generator. Vendored source stays outside GE lint and type scopes. Shared CLI state lives beside the job-owned credential and has no blanket shell approval rules.

The image auditor pins continued FROM instructions with the parser used to inventory bases; heredoc bodies remain unchanged. Successful registry responses with different manifest bytes are refused immediately. Creator retries use native CLI error events and stderr, excluding agent messages. Boundary tests cover regular-tree limits, partial revalidation authority and model-default parity.

The contracts define the passing validation summary once; the trusted writer and importer use that same immutable mapping.

Retained resume markers now require task structure and accepted digests. Staging rechecks admitted source bytes, source reads reject special files, and authoritative task writes refuse linked or special trees. CLI exits release private state, and cancellation prevents publication even during the task copy.

Audit acceptance rejects Harbor terminal reward sidecars, nonfinite or out-of-range dimensions, and any NOP dimension above its configured ceiling. Base pinning hashes a complete manifest or index so Docker retains the requested platform. The default creator image uses an official immutable Node index, a signed Debian snapshot and an npm integrity lock; prepared execution uses its inspected local image ID. Operator-provided images remain a trust input, with hosted signing deferred. The local arm64 build and fake-login sandbox probe passed without cloud resources.
