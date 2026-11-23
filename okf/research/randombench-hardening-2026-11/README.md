---
type: research
title: "RandomBench hardening (November 2026)"
description: "Working record for making RandomBench harder: the hardest task by leaderboard score for each November benchmark it lacks, the decision log, the tasks being added, and our own scores for its 59 SWE tasks."
tags: [randombench, custom-benchmarks, leaderboards, task-selection, evidence]
status: draft
sources:
  - id: page
    resource: "okf/research/randombench-hardening-2026-11/randombench-hardening.html"
  - id: scores
    resource: "okf/research/randombench-hardening-2026-11/source/scores.json"
  - id: decisions
    resource: "okf/research/randombench-hardening-2026-11/source/decisions.json"
  - id: picks
    resource: "okf/research/randombench-hardening-2026-11/source/picks.json"
  - id: excluded
    resource: "okf/research/randombench-hardening-2026-11/source/excluded.json"
  - id: custom-benchmarks
    resource: "okf/datasets/custom-benchmarks.md"
generated:
  by: "claude/randombench-hard-additions"
  at: "2026-11-21T21:45:00Z"
---

# RandomBench hardening (November 2026)

RandomBench is the public custom benchmark `5253b9ff-890b-4784-934c-c3a4437184ce`, with 362 tasks since 2026-11-23 (330 when this work began). This folder keeps the working page for making it harder, saved as it was published on 2026-11-21, and the source files below, which are updated as the work goes on.

## What is here

- [randombench-hardening.html](randombench-hardening.html) is the page itself, self-contained. Open it from disk in any browser.
- [source/scores.json](source/scores.json) holds one entry per November benchmark: the hardest task by score, the score, who it covers and the links that show it.
- [source/decisions.json](source/decisions.json) is the decision log, one dated line per decision. The saved page shows only the 2026-11-21 entries; later ones are in this file alone.
- [source/picks.json](source/picks.json) holds the hardest-task picks from public sources for the benchmarks RandomBench lacked, and the random picks for those with no public per-task score. 20 were added on 2026-11-23; the file names the two that were not and why.
- [source/excluded.json](source/excluded.json) lists what is kept out of RandomBench and why: the 12 too-easy tasks removed on 2026-11-21, the 6 aider tasks and 7 easy tasks replaced by same-domain picks on 2026-11-23, plus aider polyglot and CyberGym. Every removed fork's runs went back to its original benchmark.

<!-- Review note (PR 2588): this folder holds docs and research data with no code, so Git rule 10 skips the pre-push review.
     The PR body names that skip. -->

## Rules the page follows

- Hardest means the lowest score on a public leaderboard or the benchmark's published per-task run files. Difficulty labels and papers do not count.
- When tasks tie at the bottom, the pick is one some model or the reference has solved, and lower unsolved tasks are named in the row.
- Every score links to the page or file that shows it.
- When a benchmark publishes per-task results, its row uses them or says why not.

## Decisions so far (2026-11-21)

- Scope is the 37 benchmarks added in November with no task in RandomBench.
- AgentDojo stays in. It covers a different domain, even though its only public runs are from deprecated models (newest Claude 3.7 Sonnet).
- A swap of easy SWE tasks for harder ones was proposed and dropped. If you count every run, and a run that ended without a score counts as a fail, no SWE task in RandomBench scores 1.0 for every model. Only when those runs are dropped (153 from GPT-6.1 Terra, 27 from Grok 4.7) do 12 reach 1.0.
- Add them all: the 9 tasks with a task-level score go in and nothing is removed. RandomBench goes from 330 to 339 tasks, and software and computing goes from 59 (18%) to 65 (19%).
- CAD Silent Failure Bench is one of the 9. It has no leaderboard, but its published run file scores every task, and `t2-lbracket` is lowest (7 of 36 attempts pass, older models only). StrongREJECT also publishes per-response labels, but they cover only four 2023-24 models and could not be matched to our task ids, so it has no task-level score and its row says why.

## How the SWE table was counted

Each model's score on a task is its mean reward over that task's runs in the live database. Rows exclude the `nop` and `oracle` agents, runs with no reward row, and runs that produced 0 output tokens. A full pass is a mean of at least 0.999. Joins: `custom_benchmark_tasks` to `tasks` on task id and digest, the domain from `task_taxonomy_assignments` (axis `domain`, primary), and `trials` to `trial_rewards` on dimension `reward`.
