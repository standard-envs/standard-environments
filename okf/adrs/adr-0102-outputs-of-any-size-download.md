---
type: adr
title: "ADR-0102: Outputs of any size download"
description: "A trial's outputs, the files inside an output archive and the run folder archive download at any size, masked as they are read."
tags: [adr, trials, storage, security]
timestamp: "2026-12-26"
status: stable
related:
  - "okf/architectures/dataset-loading-pipeline.md"
  - "okf/architectures/run-submission.md"
links:
  - "https://github.com/standard-envs/standard-environments/pull/4801"
  - "https://github.com/standard-envs/standard-environments/pull/4826"
---

# ADR-0102: Outputs of any size download

## Context

Whoever can see a trial's output can download it (principal, 2026-12-26). Size limits still
refused some: a binary over 32 MiB, any file over 32 MiB inside an archive, an archive over
256 MiB, and a run folder over 1 GiB. A binary and an archive's file were held in memory to
mask saved credentials. None of these limits had a dated incident behind it.

## Decision

- **No size refuses an output's download.** A file is masked in windows as it is read, and a
  registered credential that two windows would split is held back until it is whole.
- **A mask in a binary is as long as what it covers,** one `*` for each byte, at every size. A
  marker of another length would move every later byte and break the format. Text keeps its
  `[redacted:…]` markers.
- **A file inside an archive is sent while the archive is read, once.** Damage found further on,
  a repeated file name included, ends the download with an error; before, it was a 404.
- **The run folder archive has no limit.** It sizes each file as it reaches it, not all of them
  before the first byte.

Three kinds of bound stay. The archive scan stops at 1 GiB unpacked, 10,000 entries and 16 MiB
of entry headers, because each page open scans the archive in the API that everyone shares. A
trace stops at 512 MiB, because its readers hold JSON values, and so does a run folder file,
because trial records and plugin runs read through the same opener. A preview stops at 32 MiB,
because it masks the file whole.
[Dataset loading](../architectures/dataset-loading-pipeline.md) has the rules.

## Consequences

Opening a trial with an archive over 256 MiB now reads that archive, up to 1 GiB unpacked, to
list its files. A download can fail after it started: the page shows `failed` and saves no file.
For that, the browser holds a download whole before it saves it, so its memory still bounds one:
Chromium saved 1.2 GB on 2026-12-26, and nothing larger was tried.
A small binary's mask, which was a marker, is now `*` too.
