---
type: architecture
title: "Harbor candidate acceptance"
description: "Harbor candidate acceptance delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/engine.py"
verified:
  by: "codex/skill2env"
  at: "2026-10-03T03:42:26Z"
  method: "Read against this component in the restacked local implementation; hosted acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/src/ge_core/plugins/skill2env/engine.py"
  - "packages/ge-core/tests/plugins/skill2env/test_buildaudit.py"
  - "packages/ge-core/tests/plugins/skill2env/test_engine.py"
---

The creator emits bounded task variants. Trusted validation checks the exact candidate bytes, approves immutable base images, and runs Harbor Oracle and NOP. An accepted runtime receipt does not approve publication or establish verifier tamper resistance.
