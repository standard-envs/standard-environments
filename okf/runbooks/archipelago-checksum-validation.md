---
type: runbook
title: "Runbook: Archipelago Skills Checksum Validation"
description: "What .notes/runbooks/archipelago-skills.sha256 pins (six archipelago-to-harbor plugin skills by absolute path) and how to verify it."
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
  by: "claude/okf-sweep"
  at: "2026-10-03T04:53:58Z"
  details: "OKF sweep (2026-10-02): rewrote the manifest format, validation procedure and remediation sections to match the real manifest; sample lines are copied from it. Claim-by-claim read (2026-10-03): the validation step says to run from the repo root, since only the skill paths in the manifest are absolute. Review fix (2026-10-03, round 4): the note says where .notes lives and that a clone or worktree without it has no manifest."
  method: "OKF sweep (2026-10-02): read .notes/runbooks/archipelago-skills.sha256 and ran shasum -a 256 -c against it. Claim-by-claim read (2026-10-03): read the manifest and ran shasum -a 256 -c on it: comment lines are skipped, one OK or FAILED line per skill, exit 1 on a mismatch. Review fix (2026-10-03, round 4): checked that .notes is absent from this worktree and present at the main checkout root. Earlier: automated-schema-check"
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

# Runbook: Archipelago Skills Checksum Validation

## Purpose and Scope

The archipelago-to-harbor plugin skills drive benchmark conversion on this machine. The manifest `.notes/runbooks/archipelago-skills.sha256` pins each skill file by SHA-256, so a changed skill is noticed before a conversion relies on it.

## Checksum Manifest Format

The manifest lives in the principal's notebook: `.notes/` is a separate repository checked out at the root of the main checkout and ignored by this one, so a fresh clone or a git worktree has no manifest. It starts with two comment lines, then has one `sha256sum` line per skill. Each line names the file by absolute path under the plugin checkout at `/Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor`, which is not in this repo:

```text
# Local execution dependency: /Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor
# Verify with: shasum -a 256 -c .notes/runbooks/archipelago-skills.sha256
284f8d5fddbe8c56410570ba4b0a9db4eaa1b0f46da78839291022ecb975d073  /Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor/skills/build-mcp-image/SKILL.md
2f41fb9a1de8d552d2dfedaa57a018d9ea31c3ffcbb4889f3e5e733ea91152be  /Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor/skills/convert-benchmark/SKILL.md
```

It pins six skills: `build-mcp-image`, `convert-benchmark`, `debug-trial`, `design-verifier`, `generate-dataset` and `subscription-auth`.

## Validation Procedure

```bash
shasum -a 256 -c .notes/runbooks/archipelago-skills.sha256
```

Run it from the root of the main checkout, where `.notes/` exists: the skill paths inside the manifest are absolute, but the manifest path is relative. Anywhere else `shasum` fails with a missing-file error before it checks a skill. `shasum` skips the two comment lines. It prints one `<path>: OK` or `<path>: FAILED` line per skill and exits 1 if any file fails or is missing.

## Remediation on Checksum Mismatch

If a checksum mismatch is detected:
1. **Halt Automated Pipelines**: Pause any dataset conversion or image build that uses the failed skill.
2. **Inspect the Skill**: Review what changed in the failed `SKILL.md` and whether the change was authorized.
3. **Re-Audit and Update**: If the change is approved, compute new hashes with `shasum -a 256 <path>` for the failed files and replace their lines in the manifest, keeping the two comment lines.
