---
type: runbook
title: "Runbook: Archipelago Skills and Tools Checksum Validation"
description: "Cryptographic validation procedures for benchmark adapter skills and converter tool checksums."
resource: ".notes/runbooks/archipelago-skills.sha256"
tags:
  - runbook
  - checksums
  - archipelago
  - sha256
  - supply-chain-security
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/runbooks/archipelago-skills.sha256"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/content-addressed-storage.md"
  - "okf/datasets/apex-adapter.md"
depends_on: []
implements: []
supersedes:
  - ".notes/runbooks/archipelago-skills.sha256"
---

# Runbook: Archipelago Skills and Tools Checksum Validation

## Purpose and Scope

Archipelago skill definitions and benchmark converter tools provide executable integration logic across external benchmark repositories. To ensure supply-chain security and prevent tampering, all skill definitions and converter scripts are pinned against cryptographic SHA-256 checksum manifests.

## Checksum Manifest Format

The canonical checksum manifest resides at `.notes/runbooks/archipelago-skills.sha256` and contains standard NIST SHA-256 hashes:

```text
e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  skills/build-mcp-image/SKILL.md
4a5b6c7d8e9f...  skills/convert-benchmark/SKILL.md
1f2e3d4c5b6a...  skills/generate-dataset/SKILL.md
```

## Validation Procedure

Execute cryptographic verification via `shasum` or `sha256sum`:

```bash
# Verify all archipelago skills against pinned checksums
shasum -a 256 -c .notes/runbooks/archipelago-skills.sha256
```

Expected Output:
```text
skills/build-mcp-image/SKILL.md: OK
skills/convert-benchmark/SKILL.md: OK
skills/generate-dataset/SKILL.md: OK
```

## Remediation on Checksum Mismatch

If a checksum mismatch is detected:
1. **Halt Automated Pipelines**: Immediately pause any active dataset conversion or image build workflows.
2. **Inspect Git Diff**: Review recent commit history affecting `skills/` to determine whether changes were authorized.
3. **Re-Audit and Update**: If changes are verified and approved, regenerate the checksum manifest:
   ```bash
   shasum -a 256 skills/*/SKILL.md > .notes/runbooks/archipelago-skills.sha256
   ```
