---
type: adr
title: "ADR-0069: Download reviewed benchmark examples in the browser"
description: "The benchmark drawer reads graded trials through the existing API and verifies the preview again before saving chat JSONL."
resource: "web/src/components/training-export/drawer.tsx"
tags: [adr, benchmarks, training, atif]
status: stable
timestamp: "2026-12-19"
sources:
  - "web/src/components/training-export/drawer.tsx"
  - "web/src/components/training-export/records.ts"
  - "web/src/components/training-export/reviewed.json"
  - "web/src/components/training-export/source.ts"
related:
  - "okf/datasets/custom-benchmarks.md"
  - "okf/datasets/benchmark-suites.md"
---

# ADR-0069: Download reviewed benchmark examples in the browser

[STA-1093](https://linear.app/standard-environments/issue/STA-1093) calls for inspecting the exact records before download. A browser session holds the preview and creates the files locally. The existing member, campaign, run group, trial and scrubbed file readers enforce access. No dataset service, provider credentials or training job is involved.

## Which evidence qualifies

A readable file alone establishes no right to train on it. The submitter confirms reuse rights and excludes held-out tasks. The catalog has no machine-readable training split or reuse grant. The drawer restricts input to the benign task digests and tool names in `reviewed.json`. A fork must match the reviewed digest. The registry also supplies the family for validation. Other versions, including offensive and cryptanalytic tasks, stay outside the export.

The reader checks task and job identity, submitter, analysis access, completion, per-trial reward and judge. It counts each attempt as it finishes reading it, including excluded attempts. It drops failed, refused, missing and inconsistent attempts. A model or harness filter cannot hide conflicting grades for the same conversation and judge. The converter takes visible text and matched tool calls and observations from consecutive ATIF v1 steps. It masks recognized secrets and discards extra fields. A person must still check embedded private data and verify that the destination accepts the tool format. No original tool schemas or exact tokenizer measurements are available.

## Files and reproducibility

SFT keeps solved conversations. DPO compares a solved example with a distinct lower-scoring answer under the same task version, prompt, harness, judge and reward dimension. Each record contains the prefix once and both continuations. The reviewer decides whether the score difference reflects a preference.

The optional split assigns whole families in sorted order. The manifest lists the resulting split, line and trial provenance separately. Before saving, the drawer rereads membership and the included evidence. A last batch read checks whether any included task has stale or updating grades. If so, or if a record changes or access fails, the user must preview again. Later attempts cannot enter an existing preview.

This design uses browser memory proportional to the selected traces and reads included files twice. It makes no claim about acceptance by a particular trainer.
